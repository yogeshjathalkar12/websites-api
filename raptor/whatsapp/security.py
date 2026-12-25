"""
security.py — Meta signs webhook payloads with header X-Hub-Signature-256:
HMAC-SHA256 of the raw request body, keyed with your Meta App Secret (a
DIFFERENT credential than any user's access token — one per Meta App,
found in the app dashboard. A customer who made their own app saves its
secret on their account; META_APP_SECRET covers numbers on the server's app). Without this check, anyone could POST a fake inbound
message and trigger a keyword-based auto-reply or forge an opt-out/opt-in
for a number they don't control.
"""
import hashlib
import hmac
import os

META_APP_SECRET = os.environ.get('META_APP_SECRET')
META_WEBHOOK_VERIFY_TOKEN = os.environ.get('META_WEBHOOK_VERIFY_TOKEN')  # used only for the one-time GET handshake


def signature_matches(payload_bytes: bytes, signature_header: str, secret) -> bool:
    """Whether Meta signed this message with this App Secret."""
    if not secret or not signature_header or not signature_header.startswith('sha256='):
        return False
    expected = hmac.new(secret.encode(), payload_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature_header.split('=', 1)[1].encode())
