"""Self-service contact edit — policy rejection surfaces a visible error.

DeLong's bug: his personal_email was a byte-for-byte copy of his official
Proton address, so validate_personal rejected EVERY contact save — including
unrelated edits like the emergency phone. The 400 was raised as HTTPException,
and HTMX does not swap on 4xx, so the member saw nothing happen. The fix
re-renders the edit form with a uniform su-flash error (200 so HTMX swaps it).
"""

import pytest

from sqlalchemy import select

from app.models.member import Member
from tests.factories import make_member


def _csrf(c):
    tok = c.cookies.get("csrftoken")
    if not tok:
        c.get("/health")
        tok = c.cookies.get("csrftoken")
    return tok


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contact_save_rejection_shows_error_and_preserves_input(
    auth_client, db_session, db_sessionmaker, patch_global_session
):
    m = await make_member(
        db_session,
        nc_username="test.soldier",
        email="official@proton.me",
        first_name="Test",
        last_name="Soldier",
    )
    await db_session.commit()

    tok = _csrf(auth_client)
    resp = auth_client.post(
        "/api/profile/contact",
        data={
            "phone": "555-1234",
            "personal_email": "official@proton.me",  # dupe -> must reject
            "address": "",
            "city": "",
            "state": "TX",
            "zip_code": "",
            "emergency_contact": "Mom Soldier",
            "emergency_phone": "555-9999",  # the thing they were actually changing
            "csrf_token": tok,
        },
        headers={"X-CSRF-Token": tok, "HX-Request": "true"},
    )

    # 200 so HTMX swaps the response into the card; a 400 would be silently dropped.
    assert resp.status_code == 200, resp.text[:300]
    body = resp.text
    assert "su-flash su-err" in body, "error must use the uniform flash style"
    assert "different from your official" in body
    # Input preserved so the member can fix and resubmit without retyping.
    assert "555-9999" in body

    # Nothing persisted.
    async with db_sessionmaker() as s:
        saved = (await s.execute(select(Member).where(Member.id == m.id))).scalar_one()
        assert saved.emergency_phone is None
        assert saved.phone is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contact_save_success_unaffected(
    auth_client, db_session, db_sessionmaker, patch_global_session
):
    m = await make_member(
        db_session,
        nc_username="test.soldier",
        email="official@proton.me",
        first_name="Test",
        last_name="Soldier",
    )
    await db_session.commit()

    tok = _csrf(auth_client)
    resp = auth_client.post(
        "/api/profile/contact",
        data={
            "phone": "555-1234",
            "personal_email": "",
            "address": "",
            "city": "",
            "state": "TX",
            "zip_code": "",
            "emergency_contact": "Mom Soldier",
            "emergency_phone": "555-9999",
            "csrf_token": tok,
        },
        headers={"X-CSRF-Token": tok, "HX-Request": "true"},
    )

    assert resp.status_code == 200
    assert "Contact info updated" in resp.text

    async with db_sessionmaker() as s:
        saved = (await s.execute(select(Member).where(Member.id == m.id))).scalar_one()
        assert saved.emergency_phone == "555-9999"
        assert saved.phone == "555-1234"
