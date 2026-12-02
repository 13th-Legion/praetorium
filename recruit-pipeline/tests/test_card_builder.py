"""Card-builder correctness: geocode the address, surface q82 + q80/q81.

Regression (2026-12-02): the suggested-team geocoder read q6 (Biological sex)
instead of q8 (Home address); "How Heard" pointed at a dead q22; emergency
contact (q80/q81) was missing from the card.
"""


def _answers(**qs):
    return [{"questionId": int(k[1:]), "text": v} for k, v in qs.items()]


def _desc(daemon, monkeypatch, answers, geo=None):
    sent = {}

    def fake_nc_api(method, path, json_data=None, **kw):
        sent["data"] = json_data
        return {"id": 999}

    monkeypatch.setattr(daemon, "nc_api", fake_nc_api)
    monkeypatch.setattr(daemon, "attach_submission_files", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "geocode_address", geo or (lambda *a, **k: (32.80, -97.10)))
    daemon.create_deck_card({"id": 4242, "answers": answers})
    return sent["data"]["description"]


def test_geocodes_home_address_not_sex(daemon, monkeypatch):
    calls = []

    def fake_geo(addr, *a, **k):
        calls.append(addr)
        return (32.80, -97.10)

    _desc(daemon, monkeypatch, _answers(q3="Test", q6="Male", q8="123 Main St, Fort Worth, TX 76102"), geo=fake_geo)
    assert calls, "geocode_address was not called"
    assert "123 Main St" in calls[0]
    assert all("Male" not in c for c in calls)


def test_how_heard_uses_q82_and_emergency_contact_appears(daemon, monkeypatch):
    desc = _desc(daemon, monkeypatch, _answers(
        q3="T", q6="Male", q8="1 Main St",
        q82="Referred by a member", q80="Mom", q81="555-1234",
    ))
    assert "**How Heard:** Referred by a member" in desc
    assert "**Emergency Contact Name:** Mom" in desc
    assert "**Emergency Contact Phone Number:** 555-1234" in desc


def test_legacy_q22_is_ignored(daemon, monkeypatch):
    desc = _desc(daemon, monkeypatch, _answers(q3="T", q6="Male", q8="1 Main St", q22="Website"))
    assert "How Heard" not in desc


def test_geocode_fallback_uses_city_state_zip(daemon, monkeypatch):
    calls = []

    def fake_geo(addr, *a, **k):
        calls.append(addr)
        if addr == "1 Main St, Fort Worth, TX 76102":
            return (None, None)  # full address fails to resolve
        return (32.80, -97.10)

    _desc(daemon, monkeypatch, _answers(q3="Test", q6="Male", q8="1 Main St, Fort Worth, TX 76102"), geo=fake_geo)
    assert calls[0] == "1 Main St, Fort Worth, TX 76102"
    assert "Fort Worth, TX 76102" in calls  # city/state/zip fallback attempted
