"""live.py - a phone provider's call audio, streamed while the call is going on, on its way to the person's desktop app.

The provider opens a web socket to this server and sends the call's sound (Twilio Media Streams: 8 kHz mu-law, both sides apart; Exotel's Stream applet: 8 kHz
16-bit PCM, one mixed track). Nothing here is stored: the audio is gathered into short pieces and passed to ONE desktop, the one of the person who switched live
coaching on for this connection. It never goes to anyone else, and nowhere when that computer is not connected.

Written from the providers' published message formats; never run against a real stream.

What reaches the desktop (over the relay):
  {type:'phone_audio_start', call, codec:'mulaw'|'pcm16', rate, direction, number, contact_id}
  {type:'phone_audio', call, who:'rep'|'prospect'|'mixed', data: base64}
  {type:'phone_audio_stop', call}
"""
import base64
import binascii

BATCH_SECONDS = 0.2
MAX_FRAME_BYTES = 64 * 1024          # one message from the provider is a few hundred bytes; anything huge is not audio
SUPPORTED = ('twilio', 'exotel')


def _bytes(payload) -> bytes:
    try:
        data = base64.b64decode(str(payload or ''), validate=True)
    except (binascii.Error, ValueError):
        return b''
    return data if len(data) <= MAX_FRAME_BYTES else b''


def parse(provider: str, msg) -> dict | None:
    """One message of the provider's stream as {'type': 'start'|'media'|'stop', ...}, or None for anything else (connected, marks, digits, junk)."""
    if not isinstance(msg, dict):
        return None
    event = msg.get('event')
    if event == 'stop':
        return {'type': 'stop'}
    if event == 'start':
        start = msg.get('start') or {}
        if provider == 'twilio':
            return {'type': 'start', 'codec': 'mulaw', 'rate': 8000, 'params': dict(start.get('customParameters') or {}), 'from': '', 'to': ''}
        fmt = start.get('media_format') or {}
        try:
            rate = int(fmt.get('sample_rate') or 8000)
        except (TypeError, ValueError):
            rate = 8000
        if rate not in (8000, 16000, 24000):
            rate = 8000
        return {'type': 'start', 'codec': 'pcm16', 'rate': rate, 'params': dict(start.get('custom_parameters') or {}), 'from': str(start.get('from') or ''), 'to': str(start.get('to') or '')}
    if event == 'media':
        media = msg.get('media') or {}
        data = _bytes(media.get('payload'))
        if not data:
            return None
        return {'type': 'media', 'track': str(media.get('track') or 'mixed'), 'data': data}
    return None


def who(provider: str, direction: str, track: str) -> str:
    """Whose voice a track is. With Twilio the streamed leg of a click-to-call is the AGENT's phone (rung first): its 'inbound' audio is the agent and what Twilio plays
    into it is the customer. On a call the customer made to the company, the streamed leg is the customer's, so it is the other way round."""
    if provider != 'twilio' or track not in ('inbound', 'outbound'):
        return 'mixed'
    agent_leg = direction != 'inbound'
    return ('rep' if track == 'inbound' else 'prospect') if agent_leg else ('prospect' if track == 'inbound' else 'rep')


class Batcher:
    """Gathers the provider's tiny frames into pieces of about BATCH_SECONDS per voice, so the desktop gets a few messages a second instead of a hundred."""

    def __init__(self, codec: str, rate: int):
        self.size = int(rate * BATCH_SECONDS) * (1 if codec == 'mulaw' else 2)
        self.parts: dict = {}

    def add(self, voice: str, data: bytes) -> list:
        buffer = self.parts.setdefault(voice, bytearray())
        buffer.extend(data)
        if len(buffer) < self.size:
            return []
        self.parts[voice] = bytearray()
        return [(voice, bytes(buffer))]

    def flush(self) -> list:
        out = [(voice, bytes(buf)) for voice, buf in self.parts.items() if buf]
        self.parts = {}
        return out


def audio_message(call: str, voice: str, data: bytes) -> dict:
    return {'type': 'phone_audio', 'call': call, 'who': voice, 'data': base64.b64encode(data).decode('ascii')}
