"""
raptor/crm/scoring.py: a contact's lead score from the organization's rules (lead_score_rules). The same reading as the CRM screen
(raptor-app/src/lib/scoring.ts): a change to one belongs in the other.
"""
import math
from datetime import datetime, timezone
from typing import Optional


def _read(contact: dict, field: str, now: datetime):
    if field == "company":
        return (contact.get("companies") or {}).get("name")
    if field == "tags":
        return contact.get("tags") or []
    if field == "days_since_contact":
        text = str(contact.get("last_interaction_at") or "").replace("Z", "+00:00")
        try:
            at = datetime.fromisoformat(text[:19] + "+00:00" if len(text) >= 19 and "+00:00" in text else text)
        except ValueError:
            return None
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return math.floor((now - at).total_seconds() / 86_400)
    if field.startswith("cf:"):
        return (contact.get("custom_fields") or {}).get(field[3:])
    return contact.get(field)


def _number(value) -> Optional[float]:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def rule_matches(contact: dict, rule: dict, now: Optional[datetime] = None) -> bool:
    found = _read(contact, rule.get("field") or "", now or datetime.now(timezone.utc))
    empty = found is None or found == "" or found == []
    op = rule.get("op")
    if op == "empty":
        return empty
    if op == "filled":
        return not empty
    if empty:
        return False
    wanted = str(rule.get("value") or "").strip().lower()
    if not wanted:
        return False
    if op in ("over", "under"):
        a, b = _number(found), _number(wanted)
        return a is not None and b is not None and (a > b if op == "over" else a < b)
    if isinstance(found, list):
        return any(str(t).lower() == wanted for t in found)
    text = str(found).lower()
    return text == wanted if op == "is" else wanted in text


def score_contact(contact: dict, rules: list, now: Optional[datetime] = None) -> int:
    return sum(int(r.get("points") or 0) for r in rules if rule_matches(contact, r, now))
