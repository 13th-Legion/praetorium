"""Editing a signable bumps its version: current members must re-sign and get a bell.

Regression (2026-12-02): document_edit cleared EVERY member's denormal
signed_at, including separated/inactive rows, and never notified anyone, so
members only found out about a revised waiver by stumbling on their profile.
"""

from datetime import datetime

import pytest
from sqlalchemy import select

from app.models.document import Document
from app.models.member import Member
from app.models.notifications import Notification
from app.routes.documents import _require_resign
from tests.factories import make_member

pytestmark = pytest.mark.integration

SIGNED = datetime(2026, 11, 1, 12, 0)


async def _waiver(db, **kw):
    d = Document(slug="general_waiver", title="General Waiver & Release of Liability",
                 content_html="<p>v2</p>", version=2, **kw)
    db.add(d)
    await db.flush()
    return d


async def _notifications(db):
    return (await db.execute(select(Notification))).scalars().all()


def _csrf(c) -> str:
    tok = c.cookies.get("csrftoken")
    if not tok:
        c.get("/health")
        tok = c.cookies.get("csrftoken")
    assert tok, "no csrftoken cookie was issued"
    return tok


async def test_edit_route_bumps_version_and_rings_bell(
    auth_client, db_session, patch_global_session, db_sessionmaker
):
    """End to end: the S1 edit route must actually call the re-sign helper."""
    current = await make_member(db_session, status="active",
                                waiver_signed_at=SIGNED, waiver_ip_address="1.2.3.4")
    gone = await make_member(db_session, status="separated",
                             waiver_signed_at=SIGNED, waiver_ip_address="1.2.3.4")
    doc = Document(slug="general_waiver", title="General Waiver & Release of Liability",
                   content_html="<p>v1</p>", version=1)
    db_session.add(doc)
    await db_session.commit()

    tok = _csrf(auth_client)
    resp = auth_client.post(
        f"/api/s1/documents/{doc.id}/edit",
        data={"csrf_token": tok, "title": doc.title, "content": "<p>v2</p>"},
        headers={"X-CSRF-Token": tok},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text

    async with db_sessionmaker() as s:
        assert (await s.get(Document, doc.id)).version == 2
        notes = (await s.execute(select(Notification))).scalars().all()
        assert {n.member_id for n in notes} == {current.id}
        assert notes[0].source_id == f"document:{doc.id}:v2"
        assert (await s.get(Member, current.id)).waiver_signed_at is None
        assert (await s.get(Member, gone.id)).waiver_signed_at == SIGNED


class TestRequireResign:
    async def test_current_members_get_bell_with_sign_link(self, db_session):
        active = await make_member(db_session, status="active")
        recruit = await make_member(db_session, status="recruit")
        await make_member(db_session, status="separated")
        await make_member(db_session, status="inactive")
        doc = await _waiver(db_session)

        assert await _require_resign(db_session, doc) == 2
        await db_session.flush()

        rows = await _notifications(db_session)
        assert {r.member_id for r in rows} == {active.id, recruit.id}
        for r in rows:
            assert r.category == "document"
            assert r.link == "/api/s1/documents/sign/general_waiver"
            assert r.source_id == f"document:{doc.id}:v2"
            assert "General Waiver" in r.title

    async def test_signed_at_cleared_only_for_current_members(self, db_session):
        active = await make_member(db_session, status="active",
                                   waiver_signed_at=SIGNED, waiver_ip_address="1.2.3.4")
        gone = await make_member(db_session, status="separated",
                                 waiver_signed_at=SIGNED, waiver_ip_address="1.2.3.4")
        doc = await _waiver(db_session)

        await _require_resign(db_session, doc)
        await db_session.flush()
        await db_session.refresh(active)
        await db_session.refresh(gone)

        assert active.waiver_signed_at is None and active.waiver_ip_address is None
        assert gone.waiver_signed_at == SIGNED and gone.waiver_ip_address == "1.2.3.4"

    async def test_inactive_doc_clears_but_rings_no_bell(self, db_session):
        await make_member(db_session, status="active")
        doc = await _waiver(db_session, active=False)

        assert await _require_resign(db_session, doc) == 0
        assert await _notifications(db_session) == []

    async def test_slug_without_sign_flow_is_a_noop(self, db_session):
        await make_member(db_session, status="active")
        d = Document(slug="custom_memo", title="Memo", content_html="x", version=2)
        db_session.add(d)
        await db_session.flush()

        assert await _require_resign(db_session, d) == 0
        assert await _notifications(db_session) == []
