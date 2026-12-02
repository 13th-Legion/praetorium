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
    assert rows[0].source_id == f"event:{ev.id}:cancelled"
