"""Pipeline must not advance a card into onboarding without a Proton Mail address.

Regression (2026-12-03): card 1089 (Shane Morrell) advanced to Complete without a
Proton email, so the recruit daemon dead-lettered it after 5 onboarding attempts.
"""

from app.routes.s1_admin import _has_proton_email


def test_real_proton_email_passes():
    desc = "**📧 Proton Mail:** *Farmersvillechad@protonmail.com*"
    assert _has_proton_email(desc) is True


def test_pending_placeholder_blocks():
    desc = "**📧 Proton Mail:** _(pending — applicant must provide before approval)_"
    assert _has_proton_email(desc) is False


def test_missing_line_blocks():
    assert _has_proton_email("**Email:** x@y.com") is False


def test_literal_pending_asterisk_blocks():
    assert _has_proton_email("**📧 Proton Mail:** *pending*") is False


def test_empty_desc_blocks():
    assert _has_proton_email("") is False
    assert _has_proton_email(None) is False
