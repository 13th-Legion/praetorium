"""Age policy flag on 13th Legion Deck cards (Cav, 2026-12-02).

Applicants must be 18-65. The daemon only flags the card; S1 decides, so
exceptions (e.g. an outstanding referral) stay possible.
"""

from datetime import date

import pytest

TODAY = date(2026, 12, 2)


def ans(**qs):
    """NC Forms v3 list-format answers: ans(q7='1990-01-01', q23='Bob')."""
    return [{"questionId": int(k[1:]), "text": v} for k, v in qs.items()]


@pytest.mark.parametrize("dob,flagged", [
    ("2008-12-02", False),  # 18 today
    ("2008-12-03", True),   # 17, one day short
    ("1990-06-15", False),  # 36
    ("1960-12-03", False),  # 65, still inside the policy
    ("1960-12-02", True),   # 66 today
])
def test_boundaries(daemon, dob, flagged):
    assert (daemon.age_flag(ans(q7=dob), today=TODAY) is not None) is flagged


def test_over_65_with_referral_names_the_referrer(daemon):
    flag = daemon.age_flag(ans(q7="1955-01-01", q23="John Doe", q24="Friend"), today=TODAY)
    assert "applicant is 71, over the 18-65 policy" in flag
    assert "exceptions are allowed" in flag
    assert "Referral listed: John Doe (Friend)." in flag


def test_under_18_without_referral(daemon):
    flag = daemon.age_flag(ans(q7="2010-05-05"), today=TODAY)
    assert "applicant is 16, under the 18-65 policy" in flag
    assert "Referral" not in flag


@pytest.mark.parametrize("raw,expect", [
    ("not a date", "could not read date of birth"),
    ("", "no date of birth provided"),
])
def test_unreadable_or_missing_dob_is_flagged_for_manual_check(daemon, raw, expect):
    answers = ans(q7=raw) if raw else ans(q3="No Dob")
    flag = daemon.age_flag(answers, today=TODAY)
    assert expect in flag and "Verify the applicant is 18-65" in flag


def test_us_date_format_fallback(daemon):
    assert daemon.age_flag(ans(q7="12/03/2008"), today=TODAY) is not None  # 17
    assert daemon.age_flag(ans(q7="06/15/1990"), today=TODAY) is None


def _capture_card(daemon, monkeypatch, answers):
    sent = {}
    def fake_nc_api(method, path, json_data=None, **kw):
        sent["data"] = json_data
        return {"id": 999}
    monkeypatch.setattr(daemon, "nc_api", fake_nc_api)
    monkeypatch.setattr(daemon, "attach_submission_files", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "geocode_address", lambda *a, **k: (32.80, -97.10))
    daemon.create_deck_card({"id": 4242, "answers": answers})
    return sent["data"]["description"]


def test_card_description_leads_with_the_flag(daemon, monkeypatch):
    desc = _capture_card(daemon, monkeypatch, ans(q3="Old Timer", q6="Male", q7="1940-01-01"))
    assert desc.startswith("⚠️ **AGE CHECK:** applicant is")
    assert "**Legal Name:** Old Timer" in desc  # flag is added, nothing removed


def test_in_range_card_has_no_flag(daemon, monkeypatch):
    desc = _capture_card(daemon, monkeypatch, ans(q3="Right Age", q6="Male", q7="1990-06-15"))
    assert "AGE CHECK" not in desc
