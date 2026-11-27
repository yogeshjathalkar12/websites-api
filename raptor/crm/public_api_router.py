"""
raptor/crm/public_api_router.py: the CRM API for other programs, with keys.

  Authorization: Bearer rpt_...            (or X-API-Key: rpt_...)

  GET   /api/raptor/v1/me
  GET   /api/raptor/v1/{contacts|companies|deals|tasks|notes}?limit=100&offset=0&email=&updated_since=...
  GET   /api/raptor/v1/{kind}/{id}
  POST  /api/raptor/v1/{kind}               one JSON object
  PATCH /api/raptor/v1/{kind}/{id}          only the fields to change (not for notes)

The rules (whose data a key sees, which fields may be written, what is refused) live in the database
(db/migrations/2026-11-28_n_api_keys.sql: api_me, api_list, api_save). This file reads the key, passes its fingerprint, keeps one
program from asking too often and turns database refusals into HTTP answers. There is no delete.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from supabase import Client, create_client

logger = logging.getLogger("public_api_router")
router = APIRouter()

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one

supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

KINDS = ("contacts", "companies", "deals", "tasks", "notes")
KEY = re.compile(r"^rpt_[0-9a-f]{64}$")
MAX_BODY = 100_000
PER_MINUTE = 120                                  # requests per key
BAD_PER_MINUTE = 20                               # wrong keys per caller address
STATUS = {"28000": 401, "42501": 403, "P0002": 404, "22023": 400}

_seen: dict = {}
_lock = threading.Lock()


def _too_many(bucket: str, limit: int, count: bool = True) -> bool:
    """A minute's window per bucket, kept in memory (one server process)."""
    now = time.monotonic()
    with _lock:
        if len(_seen) > 10_000:
            for name in [n for n, q in _seen.items() if not q or q[-1] < now - 60]:
                del _seen[name]
        q = _seen.setdefault(bucket, deque())
        while q and q[0] < now - 60:
            q.popleft()
        if len(q) >= limit:
            return True
        if count:
            q.append(now)
        return False


def _address(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return (forwarded.split(",")[0].strip() if forwarded else "") or (request.client.host if request.client else "?")


def _key_hash(request: Request) -> str:
    given = request.headers.get("x-api-key", "")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        given = auth[7:]
    given = given.strip()
    if _too_many("bad:" + _address(request), BAD_PER_MINUTE, count=False):
        raise HTTPException(429, "Too many requests with a wrong key. Wait a minute.", headers={"Retry-After": "60"})
    if not KEY.match(given):
        _too_many("bad:" + _address(request), BAD_PER_MINUTE)
        raise HTTPException(401, "Send your API key as: Authorization: Bearer rpt_...")
    hashed = hashlib.sha256(given.encode()).hexdigest()
    if _too_many("key:" + hashed, PER_MINUTE):
        raise HTTPException(429, f"Too many requests: at most {PER_MINUTE} a minute for one key.", headers={"Retry-After": "60"})
    return hashed


def _call(request: Request, name: str, args: dict):
    if not supabase:
        raise HTTPException(500, "The API is not configured: SUPABASE_URL / SUPABASE_KEY missing.")
    try:
        return supabase.rpc(name, args).execute().data
    except Exception as error:
        code = str(getattr(error, "code", "") or "")
        message = str(getattr(error, "message", "") or "")
        if code in ("PGRST202", "42883"):
            raise HTTPException(503, "The API is not switched on yet.")
        if code in STATUS:
            if code == "28000":
                _too_many("bad:" + _address(request), BAD_PER_MINUTE)
            raise HTTPException(STATUS[code], message or "Refused.")
        logger.exception("API call %s failed", name)
        raise HTTPException(500, "Something went wrong. Please try again.")


def _kind(kind: str) -> str:
    if kind not in KINDS:
        raise HTTPException(404, "Unknown kind of record. Use one of: " + ", ".join(KINDS))
    return kind


def _record_id(text: str) -> str:
    try:
        return str(uuid.UUID(text))
    except ValueError:
        raise HTTPException(404, "not found")


async def _body(request: Request) -> dict:
    too_large = HTTPException(413, "The request is too large.")
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        raise too_large
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise too_large
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        raise HTTPException(400, "Send one JSON object.")
    if not isinstance(data, dict):
        raise HTTPException(400, "Send one JSON object.")
    return data


@router.get("/me")
def me(request: Request):
    return _call(request, "api_me", {"p_hash": _key_hash(request)})


@router.get("/{kind}")
def list_records(kind: str, request: Request):
    hashed = _key_hash(request)
    filters = dict(request.query_params)
    try:
        limit, offset = int(filters.pop("limit", 100)), int(filters.pop("offset", 0))
    except ValueError:
        raise HTTPException(400, "limit and offset are whole numbers.")
    return _call(request, "api_list", {"p_hash": hashed, "p_entity": _kind(kind), "p_filters": filters,
                                       "p_limit": max(1, min(limit, 500)), "p_offset": max(0, min(offset, 1_000_000))})


@router.get("/{kind}/{record_id}")
def get_record(kind: str, record_id: str, request: Request):
    hashed = _key_hash(request)
    found = _call(request, "api_list", {"p_hash": hashed, "p_entity": _kind(kind), "p_filters": {"id": _record_id(record_id)},
                                        "p_limit": 1, "p_offset": 0})
    if not found["data"]:
        raise HTTPException(404, "not found")
    return found["data"][0]


@router.post("/{kind}", status_code=201)
async def create_record(kind: str, request: Request):
    hashed = _key_hash(request)
    data = await _body(request)
    return await run_in_threadpool(_call, request, "api_save", {"p_hash": hashed, "p_entity": _kind(kind), "p_id": None, "p_data": data})


@router.patch("/{kind}/{record_id}")
async def change_record(kind: str, record_id: str, request: Request):
    hashed = _key_hash(request)
    data = await _body(request)
    return await run_in_threadpool(_call, request, "api_save",
                                   {"p_hash": hashed, "p_entity": _kind(kind), "p_id": _record_id(record_id), "p_data": data})
