# COPY of raptor/outreach/addresses.py in the desktop engine: the server reads replies exactly as the PC does. Change both together.
"""
addresses.py - one reading of an email address, used wherever one is typed, imported, compared or sent to.

"<ann@x.in>", "ann@x.in," and "mailto:ann@x.in" are all ann@x.in. They used to be stored as typed, so somebody who had asked not to be emailed
under the plain spelling was emailed again under another one, and "a,b@x.in" reached two people.
"""
import re

_LOCAL = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_DOMAIN = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9-]{2,63}"
VALID = re.compile(rf"^{_LOCAL}@{_DOMAIN}$")
_INSIDE = re.compile(r"<\s*(?:mailto:)?\s*([^<>\s]+@[^<>\s]+)\s*>")


def tidy(value) -> str:
    """The address as it is compared: lower case, without the signs people and lists leave around it. Never raises; may still be invalid."""
    text = str(value or "").strip()
    found = _INSIDE.search(text)
    if found:
        text = found.group(1)
    text = re.sub(r"^mailto:", "", text.strip(" \t\r\n<>()[]\"',;:\u200b\ufeff\u00a0"), flags=re.I).split("?")[0]
    text = text.strip(" <>()[]\"',;:.").lower()
    local, at, domain = text.rpartition("@")
    if at and not domain.isascii():
        try:
            domain = domain.encode("idna").decode("ascii")          # b\u00fccher.de is sent to as xn--bcher-kva.de
        except UnicodeError:
            pass
    return f"{local}@{domain}" if at else text


def clean(value) -> str:
    """The address mail can really be sent to, or '' when it is not one (accented letters before the @ included: most mail servers refuse them)."""
    text = tidy(value)
    return text if len(text) <= 254 and VALID.match(text) and len(text.rpartition("@")[0]) <= 64 else ""


def parseaddr(value) -> tuple:
    """(name, address). Python's own reader stops with an error on some damaged header lines; a damaged line simply names nobody."""
    from email.utils import parseaddr as read
    try:
        return read(str(value or ''))
    except (IndexError, ValueError, TypeError):
        return '', ''


def getaddresses(values) -> list:
    from email.utils import getaddresses as read
    out = []
    for value in values:
        try:
            out += read([str(value or '')])
        except (IndexError, ValueError, TypeError):
            continue
    return out
