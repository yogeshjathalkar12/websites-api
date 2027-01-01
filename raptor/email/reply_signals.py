# COPY of raptor/outreach/reply_signals.py in the desktop engine: the server reads replies exactly as the PC does. Change both together.
"""
reply_signals.py - things a reply SAYS that nothing acted on: when someone is back, when to try again, who else to write to, and a spam complaint.

Pure functions (text in, answer out, no network, no model) so they can be tested with real sentences:

  return_date()       an out-of-office message: "back on the 14th", "until 3 January", "returning Monday", "in two weeks"  -> the day AFTER they are back
  not_now_date()      "not now, try next quarter", "after the summer", "in 3 months", "circle back in March"                -> a date, or None
  referrals()         "the right person is Priya Sharma, priya@x.com"                                                       -> addresses to offer as new contacts
  complaint_recipient()  a spam-complaint (feedback) report a mail provider sends back                                      -> the address that complained

Dates are never guessed from numbers alone: "3/4" is not read (it is 3 April in India and 4 March in the US). A date already in the past is
ignored, and nothing is snoozed beyond MAX_DAYS.
"""
import re
from datetime import datetime, timedelta, timezone

MAX_DAYS = 180
DEFAULT_NOT_NOW_DAYS = 60

_MONTHS = {m: i + 1 for i, m in enumerate(
    ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'])}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS['sept'] = 9
_WEEKDAYS = {d: i for i, d in enumerate(['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'])}
_WEEKDAYS.update({k[:3]: v for k, v in list(_WEEKDAYS.items())})
_NUMBERS = {'a': 1, 'an': 1, 'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'twelve': 12}
_MONTH_RE = '(' + '|'.join(sorted(_MONTHS, key=len, reverse=True)) + r')\.?'


def _clean(text: str) -> str:
    text = (text or '').lower()
    text = re.sub(r'(\d)(st|nd|rd|th)\b', r'\1', text)
    return re.sub(r'\s+', ' ', text)


def _at(day: datetime, extra_days: int = 0) -> datetime:
    return (day + timedelta(days=extra_days)).replace(hour=9, minute=0, second=0, microsecond=0)


def _valid(when, now: datetime):
    """The date, if it is ahead of now and within MAX_DAYS."""
    if when is None:
        return None
    if when <= now or when > now + timedelta(days=MAX_DAYS):
        return None
    return when


def _month_day(month: int, day: int, year, now: datetime):
    try:
        if year:
            return datetime(year, month, day, tzinfo=timezone.utc)
        for y in (now.year, now.year + 1):
            candidate = datetime(y, month, day, tzinfo=timezone.utc)
            if candidate.date() >= now.date():
                return candidate
    except ValueError:
        return None
    return None


def _explicit_date(t: str, now: datetime):
    m = re.search(r'\b(20\d\d)-(\d\d)-(\d\d)\b', t)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            return None
    m = re.search(r'\b(\d{1,2})\s+(?:of\s+)?' + _MONTH_RE + r'(?:,?\s+(20\d\d))?\b', t)
    if m:
        return _month_day(_MONTHS[m.group(2)], int(m.group(1)), int(m.group(3)) if m.group(3) else None, now)
    m = re.search(r'\b' + _MONTH_RE + r'\s+(\d{1,2})(?:,?\s+(20\d\d))?\b', t)
    if m:
        return _month_day(_MONTHS[m.group(1)], int(m.group(2)), int(m.group(3)) if m.group(3) else None, now)
    return None


def _relative(t: str, now: datetime):
    m = re.search(r'\bin\s+(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|twelve)\s+(day|week|month)s?\b', t)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _NUMBERS[m.group(1)]
        return now + timedelta(days=n * {'day': 1, 'week': 7, 'month': 30}[m.group(2)])
    if re.search(r'\bnext\s+week\b', t):
        return now + timedelta(days=(7 - now.weekday()))                  # the coming Monday
    if re.search(r'\bnext\s+month\b', t):
        first = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
        return first + timedelta(days=2)
    return None


def _weekday(t: str, now: datetime):
    m = re.search(r'\b(?:back|return(?:ing|s)?|in\s+the\s+office|available)(?:\s+\w+){0,3}?\s+(next\s+)?(' + '|'.join(sorted(_WEEKDAYS, key=len, reverse=True)) + r')\b', t)
    if not m:
        return None
    ahead = (_WEEKDAYS[m.group(2)] - now.weekday()) % 7
    if ahead == 0 or m.group(1):
        ahead += 7
    return now + timedelta(days=ahead)


def _day_only(t: str, now: datetime):
    m = re.search(r'\b(?:back|return(?:ing|s)?)\s+(?:on\s+)?the\s+(\d{1,2})\b', t)
    if not m:
        return None
    day = int(m.group(1))
    for add in (0, 1):
        month = now.month + add
        year = now.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        try:
            candidate = datetime(year, month, day, tzinfo=timezone.utc)
        except ValueError:
            continue
        if candidate.date() >= now.date():
            return candidate
    return None


def return_date(text: str, now: datetime = None):
    """When an out-of-office sender is back, as the day AFTER (09:00 UTC), or None when no clear future date is given."""
    now = now or datetime.now(timezone.utc)
    t = _clean(text)
    for finder in (_explicit_date, _day_only, _weekday, _relative):
        found = finder(t, now)
        if found:
            return _valid(_at(found, 1), now)
    return None


def not_now_date(text: str, now: datetime = None):
    """When to try again after "not now": a date inside MAX_DAYS, or None (the caller then uses DEFAULT_NOT_NOW_DAYS)."""
    now = now or datetime.now(timezone.utc)
    t = _clean(text)
    found = _explicit_date(t, now) or _relative(t, now)
    if not found:
        if re.search(r'\bnext\s+quarter\b', t):
            q_first_month = ((now.month - 1) // 3 + 1) * 3 + 1
            year = now.year + (1 if q_first_month > 12 else 0)
            found = datetime(year, q_first_month - (12 if q_first_month > 12 else 0), 1, tzinfo=timezone.utc) + timedelta(days=7)
        elif re.search(r'\bnext\s+year\b', t):
            found = datetime(now.year + 1, 1, 15, tzinfo=timezone.utc)
        elif re.search(r'\bafter\s+(the\s+)?summer\b', t):
            found = _month_day(9, 1, None, now)
        elif re.search(r'\bafter\s+(the\s+)?holidays?\b', t):
            found = _month_day(1, 8, None, now)
        else:
            m = re.search(r'\bq([1-4])\b', t)
            if m:
                found = _month_day((int(m.group(1)) - 1) * 3 + 1, 1, None, now)
            else:
                m = re.search(r'\b(?:after|in|by|until|till|during|around|early|late|end\s+of)\s+' + _MONTH_RE + r'\b', t)
                if m:
                    found = _month_day(_MONTHS[m.group(1)], 1, None, now)
                    if found and re.search(r'\bafter\s+' + _MONTH_RE, t):
                        found = found + timedelta(days=30)
    return _valid(_at(found), now) if found else None


# --------------------------------------------------------------------------
# Referrals
# --------------------------------------------------------------------------

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_NAME_BEFORE = re.compile(
    r"(?:contact|speak\s+to|talk\s+to|reach\s+out\s+to|ask|email|try|forward(?:ed)?(?:\s+(?:this|it))?\s+to|introduc\w+\s+you\s+to|cc'?d?|copying)\s+"
    r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)(?:\s+at)?[\s,(<:-]*$")


def referrals(text: str, exclude=(), limit: int = 3) -> list:
    """[{'email', 'name'}] for other people a reply points to. The sender, anything in `exclude` and no-reply addresses are left out."""
    skip = {e.strip().lower() for e in exclude if e}
    out, seen = [], set()
    for m in _EMAIL.finditer(text or ''):
        address = m.group(0).strip('.').lower()
        local = address.split('@')[0]
        if address in skip or address in seen or re.match(r'(no-?reply|donotreply|mailer-daemon|postmaster|bounce)', local):
            continue
        seen.add(address)
        before = (text[max(0, m.start() - 80):m.start()]).replace('\n', ' ')
        n = _NAME_BEFORE.search(before)
        out.append({'email': address, 'name': n.group(1) if n else ''})
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Spam complaints (feedback reports)
# --------------------------------------------------------------------------

def complaint_recipient(msg):
    """The address that marked our mail as spam, when `msg` is a feedback report (ARF, RFC 5965) from a mail provider; else None."""
    try:
        is_report = msg.get_content_type() == 'multipart/report' and 'feedback-report' in str(msg.get_param('report-type') or '').lower()
        parts = list(msg.walk())
        if not is_report and not any(p.get_content_type() == 'message/feedback-report' for p in parts):
            return None
        for part in parts:
            if part.get_content_type() == 'message/feedback-report':
                for block in part.get_payload() if isinstance(part.get_payload(), list) else []:
                    for header in ('Original-Rcpt-To', 'Removal-Recipient'):
                        value = str(block.get(header) or '').strip().strip('<>').lower()
                        if '@' in value:
                            return value
        for part in parts:                      # fallback: the copy of our email that came back inside the report
            if part.get_content_type() in ('message/rfc822', 'text/rfc822-headers'):
                inner = part.get_payload()
                inner = inner[0] if isinstance(inner, list) and inner else None
                value = str(inner.get('To') or '') if inner is not None else ''
                m = _EMAIL.search(value)
                if m:
                    return m.group(0).lower()
    except Exception:
        return None
    return None


# --------------------------------------------------------------------------
# "Do not email me again"
# --------------------------------------------------------------------------

# a line that IS the request ("STOP", "Unsubscribe please", "remove me from your list")
_OPTOUT_LINE = re.compile(
    r"^\W*(please\s+|pls\s+|kindly\s+)?(stop(?!\s+(by|over|in|at|for|worrying|press|off)\b)|unsubscribe|opt(ing)?[\s-]?out|"
    r"remove\s+(me|us|my|our)\b|take\s+(me|us)\s+off\b|do\s+not\s+(contact|e-?mail)\b|no\s+more\s+(e-?)?mails?\b)", re.I)
# the same inside a sentence, near the top of what they wrote
_OPTOUT_PHRASE = re.compile(
    r"\b(stop|quit|do\s*n[o']?t|don\u2019t|do\s+not|never)\s+(ever\s+)?(e-?mail(ing)?|contact(ing)?|writ(e|ing)\s+to|messag(e|ing)|spam(ming)?)\s+(me|us|here|this)\b(?!\s+(before|until|till|on|this|next)\b)|"
    r"\b(stop|do\s*n[o']?t|don\u2019t|do\s+not|never)\s+(ever\s+)?send(ing)?\s+(me\s+|us\s+)?(any\s+|these\s+|such\s+)?(more\s+)?(e-?mails?|mails?|messages?)\b|"
    r"\b(remove|delete|take)\s+(me|us|my\s+(name|e-?mail|address|details)[\w\s]{0,20}|our\s+\w+)\s+(from|off|out\s+of)\s+(your|the|this|all)\b|"
    r"\bunsubscribe\s+(me|us|this)\b|\bwant\s+to\s+(unsubscribe|opt[\s-]?out)\b|\bno\s+(more|further)\s+(e-?mails?|mails?|messages?|contact)\b|"
    r"\b(e-?mails?|mails?|messages?|msgs?)\s+(mat|na|band|bandh)\s+(kar|bhej|kij|kr)\w*|\bmat\s+bhej\w*|"
    r"(\u0908\u092e\u0947\u0932|\u0907\u092e\u0947\u0932|\u092e\u0947\u0932|\u092e\u0948\u0938\u0947\u091c|\u0938\u0902\u0926\u0947\u0936)[^.\n\u0964]{0,25}(\u092e\u0924|\u092c\u0902\u0926|\u0928\u0939\u0940\u0902\s+\u091a\u093e\u0939)", re.I)
_OPTOUT_SUBJECT = re.compile(r"^\s*(stop|unsubscribe|opt[\s-]?out|remove(\s+me)?|stop\s+e-?mail\w*|unsubscribe\s+me)\s*[.!]*\s*$", re.I)
# Raptor's own line under every email, which some mail programs repeat without marking it as quoted
_OUR_FOOTER = re.compile(r"if you['\u2019]?d rather not hear from me", re.I)


def wants_no_more_mail(subject: str, text: str, strict: bool = False) -> bool:
    """Has this person asked not to be emailed again? `subject`: the unsubscribe button of our own emails sends an EMPTY message with the subject
    "unsubscribe". `text`: only what they typed themselves. `strict`: for mail a machine may have sent, only the bare request counts."""
    if _OPTOUT_SUBJECT.match(subject or ""):
        return True
    text = _OUR_FOOTER.split(text or "")[0]
    lines = [line.strip() for line in text.splitlines() if line.strip()][:6]
    if strict:
        return bool(lines and _OPTOUT_SUBJECT.match(lines[0]))
    return any(_OPTOUT_LINE.match(line) for line in lines) or bool(_OPTOUT_PHRASE.search(" ".join(lines)[:700]))
