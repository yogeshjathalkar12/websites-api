"""common.py: what every phone provider adapter shares: the normalized call event, how a webhook request arrives, and number, time and duration reading.

A provider says things in its own words (Tata: $call_status = "Answered", Exotel: Status = "no-answer", Ozonetel: DialStatus ...). Each adapter turns them into the same
CallEvent; store.py files that. Nothing here talks to the network."""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:      # pragma: no cover
    ZoneInfo = None

STATUSES = ('ringing', 'answered', 'missed', 'completed', 'failed', 'busy')
# a status that ends the call must not be replaced by one that happens earlier
STATUS_RANK = {'ringing': 0, 'answered': 1, 'busy': 2, 'failed': 2, 'missed': 2, 'completed': 3}


@dataclass
class Hook:
    """One webhook request, whatever its encoding. `body` holds the parsed JSON or form fields; `query` the address's own query string."""
    method: str = 'POST'
    url: str = ''
    headers: dict = field(default_factory=dict)
    query: dict = field(default_factory=dict)
    body: dict = field(default_factory=dict)
    raw: bytes = b''
    timezone: str = 'Asia/Kolkata'
    default_country: str = 'IN'
    settings: dict = field(default_factory=dict)

    def header(self, name: str) -> str:
        wanted = name.lower()
        return next((str(v) for k, v in self.headers.items() if k.lower() == wanted), '')


@dataclass
class CallEvent:
    provider_call_id: str
    event: str = 'update'                      # start | answer | end | recording | update
    alt_ids: list = field(default_factory=list)
    ref: Optional[str] = None                  # Raptor's own reference, when the provider echoes it
    direction: Optional[str] = None            # inbound | outbound
    status: Optional[str] = None
    customer_number: Optional[str] = None
    agent_number: Optional[str] = None
    agent_name: Optional[str] = None
    started_at: Optional[datetime] = None
    answered_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    duration_seconds: Optional[int] = None
    talk_seconds: Optional[int] = None
    recording_ref: Optional[str] = None
    raw: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# reading values
# ---------------------------------------------------------------------------

def clean(value) -> str:
    return '' if value is None else str(value).strip()


def first(d: dict, *names, prefix_dollar: bool = False):
    """The first non-empty value among these keys (case-insensitive; with prefix_dollar also tries '$name', as Tata's template variables are written)."""
    lowered = {str(k).lower(): v for k, v in (d or {}).items()}
    for name in names:
        for key in ([name, '$' + name] if prefix_dollar else [name]):
            value = lowered.get(key.lower())
            if value not in (None, '', 'null', 'None', '-'):
                return value
    return None


def seconds(value) -> Optional[int]:
    """'93', 93, '00:01:33', '1:33' -> 93; anything else -> None."""
    text = clean(value)
    if not text:
        return None
    if re.fullmatch(r'\d+(\.\d+)?', text):
        return int(float(text))
    parts = re.fullmatch(r'(?:(\d+):)?(\d{1,2}):(\d{2})', text)
    if parts:
        h, m, s = (int(parts.group(1) or 0), int(parts.group(2)), int(parts.group(3)))
        return h * 3600 + m * 60 + s
    return None


def parse_time(value, tz_name: str = 'Asia/Kolkata') -> Optional[datetime]:
    """An aware UTC datetime from epoch seconds or milliseconds, ISO 8601 (with or without zone) or 'YYYY-MM-DD HH:MM:SS' / 'DD-MM-YYYY HH:MM:SS' read in `tz_name`."""
    text = clean(value)
    if not text:
        return None
    if re.fullmatch(r'\d{9,13}(\.\d+)?', text):
        number = float(text)
        return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, tz=timezone.utc)
    zone = None
    try:
        zone = ZoneInfo(tz_name) if ZoneInfo else None
    except Exception:
        zone = None
    zone = zone or timezone.utc
    cleaned = text.replace('Z', '+00:00')
    for candidate in (cleaned, cleaned.replace(' ', 'T', 1)):
        try:
            when = datetime.fromisoformat(candidate)
            return (when if when.tzinfo else when.replace(tzinfo=zone)).astimezone(timezone.utc)
        except ValueError:
            pass
    for pattern in ('%d-%m-%Y %H:%M:%S', '%d/%m/%Y %H:%M:%S', '%Y/%m/%d %H:%M:%S', '%a, %d %b %Y %H:%M:%S %z'):
        try:
            when = datetime.strptime(text, pattern)
            return (when if when.tzinfo else when.replace(tzinfo=zone)).astimezone(timezone.utc)
        except ValueError:
            pass
    return None


def join_date_time(date_text, time_text, tz_name: str):
    if clean(date_text) and clean(time_text):
        return parse_time(f"{clean(date_text)} {clean(time_text)}", tz_name)
    return parse_time(date_text, tz_name)


# ---------------------------------------------------------------------------
# phone numbers
# ---------------------------------------------------------------------------

DIAL = {'IN': '91', 'US': '1', 'CA': '1', 'GB': '44', 'AE': '971', 'SG': '65', 'AU': '61', 'NZ': '64', 'DE': '49', 'FR': '33', 'SA': '966', 'ZA': '27',
        'KE': '254', 'NG': '234', 'PK': '92', 'BD': '880', 'LK': '94', 'NP': '977', 'MY': '60', 'ID': '62', 'PH': '63', 'JP': '81', 'ES': '34', 'IT': '39'}


def digits(raw) -> str:
    return re.sub(r'\D', '', clean(raw))


def normalize_number(raw, default_country: str = 'IN') -> str:
    """+<country><number> when it can be told, else the digits as given. Never guesses a country for an unmarked foreign number: 10 digits are read in
    the connection's own country."""
    text = clean(raw)
    if not text:
        return ''
    d = digits(text)
    if not d:
        return ''
    if text.startswith('+'):
        return '+' + d
    if d.startswith('00'):
        return '+' + d[2:]
    dial = DIAL.get((default_country or 'IN').upper(), '91')
    if d.startswith('0') and 10 <= len(d) <= 12:
        return '+' + dial + d.lstrip('0')
    if d.startswith(dial) and len(d) >= len(dial) + 8:
        return '+' + d
    if 8 <= len(d) <= 11:
        return '+' + dial + d
    return d


def same_number(a, b) -> bool:
    """Two numbers match when their last ten digits do (so +91 98765 43210, 09876543210 and 9876543210 are one person)."""
    da, db = digits(a), digits(b)
    return len(da) >= 7 and len(db) >= 7 and da[-10:] == db[-10:]


def status_from_duration(answered: bool, talk: Optional[int]) -> str:
    return 'completed' if answered or (talk or 0) > 0 else 'missed'
