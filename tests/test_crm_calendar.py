"""tests/test_crm_calendar.py: the calendar feed (raptor/crm/calendar_router.py). No network."""
import types
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from raptor.crm import calendar_router as cr

TOKEN = "ab" * 32


def stand_in(monkeypatch, answer):
    def rpc(name, args):
        assert name == "calendar_feed_items"

        def execute():
            if isinstance(answer, Exception):
                raise answer
            return types.SimpleNamespace(data=answer if args["p_token"] == TOKEN else None)
        return types.SimpleNamespace(execute=execute)
    monkeypatch.setattr(cr, "supabase", types.SimpleNamespace(rpc=rpc))
    app = FastAPI()
    app.include_router(cr.router, prefix="/api/raptor/calendar")
    return TestClient(app)


ITEM = {"id": "task-1", "title": "Call Asha; pricing, terms\nsecond line", "starts_at": "2026-11-28T09:30:00.12345+05:30",
        "ends_at": "2026-11-28T10:00:00+05:30"}


def test_a_known_address_gives_a_calendar(monkeypatch):
    r = stand_in(monkeypatch, [ITEM, {"id": "bad", "title": "x"}]).get(f"/api/raptor/calendar/{TOKEN}.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    text = r.text
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n") and text.count("BEGIN:VEVENT") == 1
    assert "DTSTART:20261128T040000Z" in text and "DTEND:20261128T043000Z" in text
    assert "SUMMARY:Call Asha\\; pricing\\, terms\\nsecond line" in text


def test_long_lines_are_folded_without_breaking_characters():
    text = cr.calendar_text([{**ITEM, "title": "मीटिंग " * 40}], now=datetime(2026, 11, 27, tzinfo=timezone.utc))
    for line in text.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75
    assert ("मीटिंग " * 40) in text.replace("\r\n ", "")


def test_a_title_cannot_add_lines_to_the_file():
    text = cr.calendar_text([{**ITEM, "title": "a\r\nEND:VEVENT\rBEGIN:VEVENT"}])
    assert text.count("\r\nBEGIN:VEVENT") == 1 and "\rBEGIN" not in text.replace("\r\n", "")


@pytest.mark.parametrize("path", ["short", "z" * 64, "ab" * 31 + "a", "../" + "ab" * 32])
def test_addresses_of_the_wrong_shape_are_not_even_looked_up(monkeypatch, path):
    assert stand_in(monkeypatch, AssertionError("looked up")).get(f"/api/raptor/calendar/{path}.ics").status_code == 404


def test_unknown_address_and_database_trouble(monkeypatch):
    assert stand_in(monkeypatch, []).get(f"/api/raptor/calendar/{'cd' * 32}.ics").status_code == 404
    assert stand_in(monkeypatch, RuntimeError("down")).get(f"/api/raptor/calendar/{TOKEN}.ics").status_code == 503
    monkeypatch.setattr(cr, "supabase", None)
    with pytest.raises(HTTPException):
        cr.feed(TOKEN)
