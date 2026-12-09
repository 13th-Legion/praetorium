"""TRADOC subject archive audit — archived_at/archived_by (PP-459)."""

import pytest

from app.models.training import TradocItem

pytestmark = pytest.mark.integration


def _csrf(c) -> str:
    tok = c.cookies.get("csrftoken")
    if not tok:
        c.get("/health")
        tok = c.cookies.get("csrftoken")
    assert tok, "no csrftoken cookie was issued"
    return tok


@pytest.mark.asyncio
async def test_subject_archive_records_and_clears_audit(auth_client, db_session, patch_global_session):
    it = TradocItem(block=100, block_name="Certifications", name="Sabre", sort_order=1)
    db_session.add(it)
    await db_session.flush()
    it_id = int(it.id)
    await db_session.commit()

    tok = _csrf(auth_client)

    # Archive
    resp = auth_client.post(
        f"/training/tradoc/manage/subject/{it_id}/archive",
        data={"csrf_token": tok},
        headers={"X-CSRF-Token": tok},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    db_session.expire_all()
    row = await db_session.get(TradocItem, it_id)
    assert row.archived is True
    assert row.archived_at is not None
    assert row.archived_by == "test.soldier"

    # Unarchive
    resp = auth_client.post(
        f"/training/tradoc/manage/subject/{it_id}/archive",
        data={"unarchive": "1", "csrf_token": tok},
        headers={"X-CSRF-Token": tok},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    db_session.expire_all()
    row = await db_session.get(TradocItem, it_id)
    assert row.archived is False
    assert row.archived_at is None
    assert row.archived_by is None
