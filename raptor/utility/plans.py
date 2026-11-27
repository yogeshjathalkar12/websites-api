"""raptor/utility/plans.py: what each Raptor plan allows, on the server.

The same table lives in the database (db/migrations/2026-11-27_plans.sql in the Raptor repository), in the desktop engine
(raptor/core/plans.py) and in the web app (src/lib/plans.ts). A test in the Raptor repository checks that they agree.

Works before and after that database change: without the new columns an account is judged by its plan name alone, so the earlier plans
(Pro, Prime, Enterprise) keep everything and Free stays Free.
"""
from datetime import datetime, timedelta, timezone

GRACE = timedelta(days=3)           # a paid plan keeps working this long after its end date

ALL_FEATURES = ["crm", "automation", "desktop_send", "desktop_engine", "ai_sdr", "brain"]
RULES = {
    "free":  {"features": ["crm"], "users": 3, "contacts": 5000, "researched": None, "contacted": None, "credits": None},
    "reach": {"features": ALL_FEATURES[:3], "users": 3, "contacts": None, "researched": None, "contacted": None, "credits": 500},
    "core":  {"features": ALL_FEATURES[:4], "users": 3, "contacts": None, "researched": 200, "contacted": None, "credits": 1500},
    "sdr":   {"features": ALL_FEATURES[:5], "users": 5, "contacts": None, "researched": None, "contacted": 750, "credits": None},
    "brain": {"features": ALL_FEATURES, "users": 10, "contacts": None, "researched": None, "contacted": 1500, "credits": None},
    "full":  {"features": ALL_FEATURES, "users": None, "contacts": None, "researched": None, "contacted": None, "credits": None},
}
LIMIT_NAMES = ("users", "contacts", "researched", "contacted", "credits")
_KEYS = {"reach": "reach", "core": "core", "sdr": "sdr", "brain": "brain", "pro": "full", "prime": "full", "enterprise": "full"}


def plan_key(plan) -> str:
    return _KEYS.get(str(plan or "").strip().lower(), "free")


def has_feature(plan, feature: str) -> bool:
    """By plan name alone (use when the name already has expiry applied, as my_membership() and org_plan() give it)."""
    return feature in RULES[plan_key(plan)]["features"]


def is_paid(plan) -> bool:
    return plan_key(plan) != "free"


def _parse_time(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def entitlements(row, now=None) -> dict:
    """Everything one raptor_users row allows (the same answer as raptor_org_entitlements() in the database). `row` may be None."""
    now = now or datetime.now(timezone.utc)
    found = bool(row)
    row = row or {}
    ends = _parse_time(row.get("plan_expires_at"))
    expired = ends is not None and now > ends + GRACE
    key = "free" if expired else plan_key(row.get("plan"))
    rules = RULES[key]
    limits = {name: None for name in LIMIT_NAMES}
    if not (expired or (found and row.get("grandfathered") and key == "free")):
        for name in ("contacts", "researched", "contacted"):
            limits[name] = rules[name]
        limits["users"] = None if rules["users"] is None else rules["users"] + int(row.get("extra_users") or 0)
        if key not in ("free", "full"):
            agreed = row.get("monthly_credits")
            limits["credits"] = rules["credits"] if agreed is None else int(agreed)
    return {"plan": row.get("plan") or "Free", "key": key, "expired": expired, "grandfathered": bool(row.get("grandfathered")),
            "features": list(rules["features"]), "limits": limits}
