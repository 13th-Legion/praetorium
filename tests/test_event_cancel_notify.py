"""Event cancel/delete notification fan-out (Cav, 2026-12-02).

A cancel used to notify a hardcoded command+s3. It must instead notify
command plus the event's own invite groups (e.g. S6 for a shop meeting),
and it must be idempotent so a repeat submit can't stack duplicates.
"""

import json

import pytest
from sqlalchemy import select

from app.models.events import EventRSVP
from app.models.notifications import Notification
from app.routes import events as events_mod
from tests.factories import make_event, make_member, make_rsvp

pytestmark = pytest.mark.integration


async def _noop(*a, **k):
    return None


def _patch(monkeypatch):
    monkeypatch.setattr(events_mod, "_post_talk", _noop)
    monkeypatch.setattr(events_mod, "WARNO_TALK_ROOM", lambda: "room123")


async def _rows(db):
    return (await db.execute(select(Notification))).scalars().all()


async def test_notifies_invite_groups_plus_command_not_s3(db_session, monkeypatch):
    _patch(monkeypatch)
    cmd = await make_member(db_session, nc_username="cmd1", portal_roles=json.dumps(["command"]))
    s3m = await make_member(db_session, nc_username="s3m", portal_roles=json.dumps(["s3"]))
    s6m = await make_member(db_session, nc_username="s6m", portal_roles=json.dumps(["s6"]))
    plain = await make_member(db_session, nc_username="plain", portal_roles=json.dumps([]))
    ev = await make_event(db_session, invite_groups="s6")
    await db_session.commit()

    label = await events_mod._notify_affected(db_session, [ev], action="cancelled")

    got = {r.member_id for r in await _rows(db_session)}
    assert cmd.id in got          # command is always notified
    assert s6m.id in got          # the owning shop (S6), not S3
    assert s3m.id not in got
    assert plain.id not in got    # no RSVP, not in the invite group
    assert "S6" in label and "Command" in label


async def test_rsvp_members_are_notified_too(db_session, monkeypatch):
    _patch(monkeypatch)
    m = await make_member(db_session, nc_username="m1")
    ev = await make_event(db_session, invite_groups=None)
    await make_rsvp(db_session, ev, m, attended=False, checked_in=False, status="pending")
    await db_session.commit()

    await events_mod._notify_affected(db_session, [ev], action="cancelled")
    got = {r.member_id for r in await _rows(db_session)}
    assert m.id in got


async def test_notify_is_idempotent(db_session, monkeypatch):
    _patch(monkeypatch)
    m = await make_member(db_session, nc_username="m1", portal_roles=json.dumps(["command"]))
    ev = await make_event(db_session, invite_groups=None)
    await db_session.commit()

    await events_mod._notify_affected(db_session, [ev], action="cancelled")
    await events_mod._notify_affected(db_session, [ev], action="cancelled")

    rows = await _rows(db_session)
    assert len(rows) == 1, "repeat cancel must not stack a duplicate"
    assert rows[0].source_id == f"event:{ev.id}:cancelled:1"


async def test_label_does_not_repeat_command(db_session, monkeypatch):
    """Real S6 events carry invite_groups='s6,command'; the banner must not say Command twice."""
    _patch(monkeypatch)
    await make_member(db_session, nc_username="s6x", portal_roles=json.dumps(["s6"]))
    ev = await make_event(db_session, invite_groups="s6,command")
    await db_session.commit()

    label = await events_mod._notify_affected(db_session, [ev], action="cancelled")

    assert label == "Command + S6 — Communications"


async def test_series_anchor_and_dedup_key_are_order_independent(db_session, monkeypatch):
    """targets can arrive in any order (unordered siblings query)."""
    from datetime import datetime
    _patch(monkeypatch)
    cmd = await make_member(db_session, nc_username="cmdx", portal_roles=json.dumps(["command"]))
    evs = [await make_event(db_session, series_id="ser1", date_start=datetime(2026, m, 3, 19, 0)) for m in (3, 1, 2)]
    await db_session.commit()
    earliest = min(evs, key=lambda e: e.date_start)

    await events_mod._notify_affected(db_session, evs, action="cancelled")
    await events_mod._notify_affected(db_session, list(reversed(evs)), action="cancelled", anchor=evs[0])

    rows = [r for r in await _rows(db_session) if r.member_id == cmd.id]
    assert len(rows) == 1, "same target set in a different order must dedup"
    assert rows[0].link == f"/events/{earliest.id}"   # fallback anchor = earliest, not targets[0]
    assert rows[0].source_id == f"event:{min(e.id for e in evs)}:cancelled:3"
    assert "(3 occurrences)" in rows[0].body


async def test_cancel_route_banner_names_invite_groups(
    auth_client, db_session, patch_global_session, db_sessionmaker, monkeypatch
):
    _patch(monkeypatch)
    monkeypatch.setattr(events_mod, "_delete_caldav_event", _noop)
    ev = await make_event(db_session, invite_groups="s6,command")
    await db_session.commit()
    tok = auth_client.cookies.get("csrftoken")
    if not tok:
        auth_client.get("/health")
        tok = auth_client.cookies.get("csrftoken")
    resp = auth_client.post(
        f"/api/events/{ev.id}/cancel",
        data={"csrf_token": tok, "series_scope": "this"},
        headers={"X-CSRF-Token": tok},
    )
    assert resp.status_code == 200, resp.text
    assert "Affected members and Command + S6 — Communications have been notified" in resp.text
    assert "S3" not in resp.text
