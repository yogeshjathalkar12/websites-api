"""
template_media.py — the picture, video or document at the top of an approved template.

Meta wants that file again with EVERY message. The person's file waits in a private bucket (db/migrations/2027-01-02_b_whatsapp_template_media.sql,
which also makes sure nobody can name somebody else's file); here it is checked, handed to Meta once and then sent by Meta's own id. Meta keeps an
uploaded file for 30 days; we ask for a new id after one day.

A file that cannot be used raises MediaProblem BEFORE any message is sent: a template with a file is never sent without it. `again` says whether
waiting could help (a network problem) or not (the file is gone, Meta refuses it).
"""
import re
import threading
import time

import httpx

BUCKET = 'whatsapp-template-media'
KEEP_SECONDS = 24 * 3600
# mime -> (kind, Meta's own limit in bytes, what the file must start with)
TYPES = {
    'image/jpeg': ('image', 5 * 1024 * 1024, lambda b: b[:3] == b'\xff\xd8\xff'),
    'image/png': ('image', 5 * 1024 * 1024, lambda b: b[:8] == b'\x89PNG\r\n\x1a\n'),
    'video/mp4': ('video', 16 * 1024 * 1024, lambda b: b[4:8] == b'ftyp'),
    'application/pdf': ('document', 16 * 1024 * 1024, lambda b: b'%PDF-' in b[:1024]),
}
WORDS = {'image': 'picture', 'video': 'video', 'document': 'document'}
_PATH = re.compile(r'^[0-9a-f-]{36}/[0-9a-f-]{36}/[^/]{1,120}$')
_ids: dict = {}                 # (phone number id, path) -> (Meta's id, when we got it)
_lock = threading.Lock()


class MediaProblem(Exception):
    def __init__(self, text: str, again: bool = False):
        super().__init__(text)
        self.again = again


def checked(media, folder: str = None) -> dict:
    """The file note as we use it, or MediaProblem. folder: the person whose own file it has to be (when the note came straight from a request)."""
    note = media if isinstance(media, dict) else {}
    mime, path, name = str(note.get('mime') or ''), str(note.get('path') or ''), str(note.get('name') or '').strip()[:120]
    if mime not in TYPES or TYPES[mime][0] != note.get('kind') or not _PATH.match(path) or '..' in path:
        raise MediaProblem("That file cannot be sent with a WhatsApp template.")
    if folder is not None and path.split('/', 1)[0] != folder:
        raise MediaProblem("Only a file you added yourself can be used.")
    return {'kind': note['kind'], 'path': path, 'name': name or path.rsplit('/', 1)[-1], 'mime': mime}


def _read(db, media: dict) -> bytes:
    try:
        body = db.storage.from_(BUCKET).download(media['path'])
    except Exception as err:
        gone = str(getattr(err, 'status', '')) in ('400', '404') or 'not found' in str(err).lower()
        if gone:
            raise MediaProblem(f"The {WORDS[media['kind']]} of this template is no longer there. Add it again.")
        raise MediaProblem(f"The {WORDS[media['kind']]} could not be fetched just now.", again=True)
    _kind, limit, starts_right = TYPES[media['mime']]
    if len(body) > limit:
        raise MediaProblem(f"The {WORDS[media['kind']]} is larger than {limit // 1048576} MB, which WhatsApp does not accept.")
    if not starts_right(body):
        raise MediaProblem(f"{media['name']} is not a real {media['mime'].split('/')[1].upper()} file.")
    return body


def header(db, provider, account: dict, media, folder: str = None, reason=None) -> dict:
    """The template's header part for Meta, with the file handed over when that has not happened yet."""
    media = checked(media, folder)
    key = (str(account.get('phone_number_id') or account['id']), media['path'])
    with _lock:
        known = _ids.get(key)
    if known and time.time() - known[1] < KEEP_SECONDS:
        media_id = known[0]
    else:
        body = _read(db, media)
        try:
            media_id = provider.upload_media(media['name'], media['mime'], body)
        except Exception as err:
            response = getattr(err, 'response', None)
            again = isinstance(err, httpx.TransportError) or (response is not None and (response.status_code == 429 or response.status_code >= 500))
            raise MediaProblem(f"WhatsApp did not take the {WORDS[media['kind']]}: {reason(err) if reason else err}", again=again)
        with _lock:
            for old in [k for k, v in _ids.items() if time.time() - v[1] >= KEEP_SECONDS]:
                del _ids[old]
            _ids[key] = (media_id, time.time())
    file = {'id': media_id, **({'filename': media['name']} if media['kind'] == 'document' else {})}
    return {'type': 'header', 'parameters': [{'type': media['kind'], media['kind']: file}]}
