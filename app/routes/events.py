"""Events & RSVP routes — PP-027.

Calendar sync from NC CalDAV, events CRUD, RSVP management,
dashboard widget, and full events pages.
"""

import re
import uuid
import calendar
import bleach
from datetime import datetime, date, timedelta, time as dtime
from typing import Optional

import httpx
from dateutil.rrule import rrulestr
from fastapi import APIRouter, Request, Form, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func, and_, or_, case, update
from sqlalchemy.orm import selectinload

from app.auth import require_auth, require_role, get_current_user
from app import database
from app.models.events import Event, EventRSVP, EventDocument, EventAARItem, EventFrago, EventVexillation
from app.models.schedule import EventScheduleBlock
from app.models.member import Member
from app.models.training import TradocItem, MemberTradoc, TradocBlock
from app.models.ribbons import MemberRibbon, MissionLeaderGrant, VolunteerServiceGrant
from config import get_settings
from app.constants import RECIPIENT_GROUPS, FIELD_TASKS_BLOCK, TEAM_ORDER
from app.services import ranks as _ranks
from app.services import nc_rooms as _nc_rooms_svc
from app.services import attendance as attendance_svc

PORTAL_BASE = get_settings().app_url
WEBSITE_BASE = get_settings().website_url

router = APIRouter(tags=["events"])
templates = Jinja2Templates(directory="app/templates")

# Register CDT filter for all templates in this module
from zoneinfo import ZoneInfo
_CDT = ZoneInfo("America/Chicago")
_UTC = ZoneInfo("UTC")

def _to_cdt(dt):
    """Convert naive **UTC** datetime to CDT.

    Use ONLY for UTC-stored audit timestamps (responded_at, created_at,
    opord_issued_at, aar_published_at). Do NOT use for event date_start/
    date_end/rsvp_deadline/warno_scheduled_at — those are stored naive CT and
    must use _fmt_ct_stored (applying UTC->CT conversion to a CT value shifts
    it 5–6h early).
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.astimezone(_CDT)


def _fmt_ct_stored(dt):
    """Attach CT tz to an already-naive-CT datetime WITHOUT converting.

    Event date_start/date_end/rsvp_deadline/warno_scheduled_at are stored as
    naive wall-clock America/Chicago (see _parse_mil_datetime). This just tags
    them with the CT zone so %Z renders CDT/CST — no clock shift. Fixes the
    5–6h-early times in order emails (WARNO/OPORD/FRAGORD), AAR, ops console
    and dashboard.
    """
    if dt is None:
        return None
    return dt.replace(tzinfo=_CDT) if dt.tzinfo is None else dt.astimezone(_CDT)

templates.env.filters["cdt"] = _to_cdt
templates.env.filters["cdt_stored"] = _fmt_ct_stored

# ─── CalDAV Config ───────────────────────────────────────────────────────────

from app.settings import NC_SVC_USER as CALENDAR_USER, NC_SVC_PASS as CALENDAR_PASS
CALENDAR_PATH = f"/remote.php/dav/calendars/{CALENDAR_USER}/13th-legion/"
from app.settings import NC_TALK_USER, NC_TALK_PASS
from app.settings import SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM

REPORT_BODY = """<?xml version="1.0"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop>
    <d:getetag/>
    <c:calendar-data/>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VEVENT">
        <c:time-range start="{start}" end="{end}"/>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>"""

# ─── Category & Icon Mapping ────────────────────────────────────────────────

# Event categories now come from the event_categories table (taxonomies
# service); WARNO room from app_settings. Accessed via functions so edits take
# effect without a code change. These names are kept as thin helpers to keep
# call sites readable.
from app.services import taxonomies as _tax
from app.services import settings_store as _settings_store


def VALID_CATEGORIES() -> list[str]:
    return _tax.valid_categories()


def CATEGORY_LABELS() -> dict[str, str]:
    return _tax.category_labels()


def RSVP_CATEGORIES() -> set[str]:
    return _tax.rsvp_categories()


def WARNO_LEAD_DAYS() -> dict[str, int]:
    return _tax.warno_lead_days()


def WARNO_TALK_ROOM() -> str:
    return _settings_store.warno_talk_room()


def EVENTS_TALK_ROOM() -> str:
    return _settings_store.events_talk_room()


def _subject_date_suffix(date_start, date_end=None):
    """Return an email-subject date suffix like ": 10-12 JUL 26" or ": 10 JUL 26".
    Uses local (CDT) event dates. Returns "" if no start date."""
    if not date_start:
        return ""
    try:
        s = _fmt_ct_stored(date_start)
    except Exception:
        s = date_start
    mon = s.strftime("%b").upper()
    yr = s.strftime("%y")
    d1 = str(int(s.strftime("%d")))
    e = None
    if date_end:
        try:
            e = _fmt_ct_stored(date_end)
        except Exception:
            e = date_end
    if e and (e.year, e.month, e.day) != (s.year, s.month, s.day):
        emon = e.strftime("%b").upper()
        eyr = e.strftime("%y")
        d2 = str(int(e.strftime("%d")))
        if emon == mon and eyr == yr:
            return f": {d1}-{d2} {mon} {yr}"
        if eyr == yr:
            return f": {d1} {mon}-{d2} {emon} {yr}"
        return f": {d1} {mon} {yr}-{d2} {emon} {eyr}"
    return f": {d1} {mon} {yr}"




def _calc_warno_schedule(category: str, date_start) -> "datetime | None":
    """Calculate WARNO auto-issue date based on category defaults."""
    lead = WARNO_LEAD_DAYS().get(category)
    if lead and date_start:
        from datetime import timedelta
        return date_start - timedelta(days=lead)


async def _build_recipient_groups(db=None) -> dict:
    """Ordered recipient-group registry = static groups from constants +
    one "Team <Name>" group per DB team (Aquila..Foxtrot), injected after
    "Shop Heads". Team groups use key "team:<Name>" and a `team` matcher so
    they always track the teams table (renames included).
    """
    from app.services import teams as _teams
    team_metas = [t for t in await _teams.all_teams() if not t.is_hq]
    team_metas.sort(key=lambda t: t.sort_order)

    out: dict[str, dict] = {}
    for key, cfg in RECIPIENT_GROUPS.items():
        if key == "s1":
            # inject team groups right before the shops block
            for tm in team_metas:
                out[f"team:{tm.name}"] = {"label": f"Team {tm.name}", "team": tm.name}
        out[key] = cfg
    return out


async def _resolve_invite_groups(db, group_keys: list) -> set:
    """Resolve invite group keys to member IDs. Optimized: single query per group type."""
    import json
    member_ids = set()

    groups = await _build_recipient_groups(db)

    filter_keys = [k for k in group_keys if "filter" in groups.get(k, {})]
    role_keys = [k for k in group_keys if "roles" in groups.get(k, {})]
    leadership_keys = [k for k in group_keys if "leadership" in groups.get(k, {})]
    billet_lead_keys = [k for k in group_keys if groups.get(k, {}).get("billet_lead")]
    team_keys = [k for k in group_keys if "team" in groups.get(k, {})]

    # Resolve filter-based groups (status filter)
    for key in filter_keys:
        config = groups[key]
        result = await db.execute(
            select(Member.id).where(Member.status.in_(config["filter"]))
        )
        member_ids.update(r[0] for r in result.all())

    # Resolve team-based groups (Member.team == name), active/recruit only
    if team_keys:
        wanted_teams = {groups[k]["team"] for k in team_keys}
        result = await db.execute(
            select(Member.id).where(
                Member.status.in_(["active", "recruit"]),
                Member.team.in_(wanted_teams),
            )
        )
        member_ids.update(r[0] for r in result.all())

    # Resolve leadership-title groups (Team Leaders), active/recruit only
    if leadership_keys:
        wanted_titles = set()
        for k in leadership_keys:
            wanted_titles.update(groups[k]["leadership"])
        result = await db.execute(
            select(Member.id).where(
                Member.status.in_(["active", "recruit"]),
                Member.leadership_title.in_(wanted_titles),
            )
        )
        member_ids.update(r[0] for r in result.all())

    # Resolve shop-head groups (any billet marked "(Lead)"), active/recruit only
    if billet_lead_keys:
        result = await db.execute(
            select(Member.id).where(
                Member.status.in_(["active", "recruit"]),
                Member.primary_billet.ilike("%(Lead)%"),
            )
        )
        member_ids.update(r[0] for r in result.all())

    # Resolve role-based groups - load all active/recruit once, filter in Python
    if role_keys:
        result = await db.execute(
            select(Member.id, Member.portal_roles).where(
                Member.status.in_(["active", "recruit"])
            )
        )
        rows = result.all()
        for (mid, portal_roles_raw) in rows:
            if not portal_roles_raw:
                continue
            try:
                roles = json.loads(portal_roles_raw) if isinstance(portal_roles_raw, str) else portal_roles_raw
                if not isinstance(roles, list):
                    continue
                member_role_set = set(roles)
            except Exception:
                continue
            for key in role_keys:
                config = groups[key]
                if member_role_set & set(config["roles"]):
                    member_ids.add(mid)
                    break

    return member_ids


async def _activate_warno(db, event, *, already_claimed=False, issued_by: str = "system"):
    """Activate WARNO for an event: enable RSVP, create pending RSVPs, cross-post to Talk, email active+recruit members.

    IDEMPOTENT: atomically claims the WARNO via a conditional UPDATE so concurrent
    or duplicate calls (e.g. the manual Issue button racing the banner auto-issuer,
    or two page loads) cannot both send emails/notifications. Pass already_claimed=True
    when the caller has already atomically set warno_issued_at in the same txn.
    """
    import httpx as _httpx
    import logging
    from datetime import datetime as _dt
    from sqlalchemy import update as _sa_update

    _warno_log = logging.getLogger("events.warno")

    settings = get_settings()
    now = _dt.utcnow()

    # ── Idempotency claim ─────────────────────────────────────────────────────
    # Atomically claim the WARNO. If another request already issued it, bail out
    # silently — prevents the duplicate-email / duplicate-notification storm.
    if not already_claimed:
        claim = await db.execute(
            _sa_update(Event)
            .where(Event.id == event.id, Event.warno_issued_at.is_(None))
            .values(warno_issued_at=now, warno_issued_by=issued_by)
        )
        if claim.rowcount == 0:
            _warno_log.info(f"WARNO '{event.title}' already issued — skipping duplicate activation.")
            return None
        event.warno_issued_at = now
        event.warno_issued_by = issued_by

    # 1. Enable RSVP and create pending RSVPs for all active/recruit members
    event.rsvp_enabled = True
    event.updated_at = now

    existing_rsvps = await db.execute(
        select(EventRSVP.member_id).where(EventRSVP.event_id == event.id)
    )
    existing_ids = {r[0] for r in existing_rsvps.all()}

    # Determine target member IDs based on invite_groups
    if event.invite_groups:
        group_keys = [g.strip() for g in event.invite_groups.split(",") if g.strip()]
        target_ids = await _resolve_invite_groups(db, group_keys)
    else:
        # Default: all active/recruit members
        ids_result = await db.execute(
            select(Member.id).where(
                Member.status.in_(["active", "recruit"]),
                Member.company == "13th Legion",
            )
        )
        target_ids = {r[0] for r in ids_result.all()}

    # Also fetch full member objects for email/notification (active only, with email)
    members_result = await db.execute(
        select(Member).where(
            Member.status.in_(["active", "recruit"]),
            Member.company == "13th Legion",
        )
    )
    members = members_result.scalars().all()

    for m in members:
        if m.id not in existing_ids and m.id in target_ids:
            db.add(EventRSVP(
                event_id=event.id,
                member_id=m.id,
                status="pending",
            ))

    await db.flush()

    # Format event date for display
    local_dt = _fmt_ct_stored(event.date_start)
    date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0") + f" @ {local_dt.strftime('%H%M')} {local_dt.strftime('%Z')}"

    # 2. Cross-post to T1 · Announcements NC Talk channel
    try:
        talk_msg = (
            f"⚡ **WARNO ISSUED — {event.title}**\n\n"
            f"📅 {date_str}\n"
            f"📍 {event.location or 'TBD'}\n\n"
            f"RSVP is now open on the Portal. Log in and respond.\n"
            f"🔗 {PORTAL_BASE}/events/{event.id}"
        )
        async with _httpx.AsyncClient(timeout=15) as client:
            await client.post(
                f"{settings.nc_url}/ocs/v2.php/apps/spreed/api/v1/chat/{WARNO_TALK_ROOM()}",
                headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                auth=(NC_TALK_USER, NC_TALK_PASS),
                data={"message": talk_msg},
            )
    except Exception:
        pass  # Don't fail WARNO if Talk post fails

    # 3. Email all active members
    try:
        # Recipients: all active AND recruit members with an email.
        # (Recruits attend FTXs and need WARNOs — they were wrongly excluded here
        # from 2026-04-14 until this fix, even though RSVPs/notifications include them.)
        warno_recipients = [
            m for m in members
            if m.email and m.status in ("active", "recruit")
        ]
        if warno_recipients:
            html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #1a1a2e; line-height: 1.6; max-width: 650px; margin: 0 auto;">
<div style="background: #1a1a2e; padding: 20px; text-align: center;">
    <table style="margin: 0 auto;" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align: middle; padding-right: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/crest.png" alt="13th Legion" height="70">
        </td>
        <td style="vertical-align: middle; text-align: center;">
            <h1 style="color: #d4a537; margin: 0; font-size: 28px;">13TH LEGION</h1>
            <p style="color: #ccc; margin: 5px 0 0;">Texas State Militia — Dallas / Fort Worth</p>
        </td>
        <td style="vertical-align: middle; padding-left: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/tsm-seal.png" alt="TSM" height="70">
        </td>
    </tr></table>
</div>
<div style="padding: 20px;">
<h2 style="color: #c62828;">⚡ WARNO ISSUED — {event.title}</h2>
<p><strong>Date:</strong> {date_str}<br>
<strong>Location:</strong> {event.location or 'TBD'}</p>
<p>A Warning Order has been issued for the upcoming exercise. RSVP is now open.</p>
<p><strong>Log in to the Portal to RSVP:</strong><br>
<a href="{PORTAL_BASE}/events/{event.id}" style="color: #6fa8dc;">{PORTAL_BASE}/events/{event.id}</a></p>
<p style="margin-top: 20px;">
    <em>Nunquam Non Paratus,</em><br>
    <strong>S3 — Operations & Training</strong><br>
    13th Legion, Texas State Militia
</p>
</div>
<div style="background: #1a1a2e; padding: 10px; text-align: center; font-size: 11px; color: #888;">
    13th Legion · Texas State Militia · DFW
</div>
</body></html>"""

            # Reuse ONE SMTP connection for every recipient (~40 members) via the
            # shared email service's send_bulk — avoids the ~40 sequential TLS
            # handshakes that used to hammer the droplet + time out the gateway.
            from app.integrations import email as email_service
            _warno_subj = f"⚡ WARNO — {event.title}{_subject_date_suffix(event.date_start, event.date_end)}"
            _sent, _failed = email_service.send_bulk([
                email_service.EmailMessage(to=m.email, subject=_warno_subj, html=html_body)
                for m in warno_recipients if getattr(m, "email", None)
            ])
            _warno_log.info(
                f"WARNO '{event.title}': emailed {_sent}/{len(warno_recipients)} active+recruit members"
                + (f" ({_failed} failed)" if _failed else "")
            )
    except Exception:
        pass  # Don't fail WARNO if email blast fails

    # 4. Create portal notifications for all members
    try:
        from app.routes.notifications import create_notification_for_all
        await create_notification_for_all(
            db, "event", f"⚡ WARNO — {event.title}",
            body=f"{date_str} · RSVP now open",
            link=f"/events/{event.id}",
            icon="⚡"
        )
    except Exception:
        pass
    return None

def CATEGORY_ICONS() -> dict[str, str]:
    return _tax.category_icons()

# Filter tab groupings
FILTER_TABS = {
    "all": {"label": "All", "categories": None},
    "ftx": {"label": "FTX", "categories": ["ftx", "mcftx"]},
    "training": {"label": "Training", "categories": ["online_training", "external_training"]},
    "meetings": {"label": "Meetings", "categories": ["meeting"]},
    "social": {"label": "Social", "categories": ["social", "family_day"]},
    "volunteering": {"label": "Volunteering", "categories": ["volunteering"]},
}

# Keyword → category auto-mapping for CalDAV sync
TITLE_CATEGORY_MAP = [
    (["multi-company field training", "mcftx", "multi company"], "mcftx"),
    (["field training exercise", "ftx"], "ftx"),
    (["online training", "virtual training"], "online_training"),
    (["leaders meeting", "command meeting", "s3 shop", "nco meeting", "meeting"], "meeting"),
    (["uscca", "external training", "outside training"], "external_training"),
    (["family day", "team day"], "family_day"),
    (["urban evasion", "social", "secret santa", "bbq", "cookout"], "social"),
    (["volunteering", "community service"], "volunteering"),
]


def _guess_category(title: str) -> str:
    """Auto-map event title to category using keyword matching."""
    lower = title.lower()
    for keywords, category in TITLE_CATEGORY_MAP:
        for kw in keywords:
            if kw in lower:
                return category
    return "other"


def _get_icon(category: str) -> str:
    return CATEGORY_ICONS().get(category, "📅")


# Fallback length for a timed event with no recorded end. Long enough to cover
# a normal meeting or drill, short enough that a stale row does not linger.
DEFAULT_EVENT_HOURS = 3


def _effective_end(event, all_day: bool = None) -> datetime:
    """When an event is actually over.

    Used to decide ongoing vs past. Previously the events page treated
    ``date_start < now`` as "past", so an event was filed under Past Events the
    moment it STARTED and got hidden in a collapsed section precisely while it
    was running.

    The obvious replacement -- "no ``date_end`` means it is still going" -- is
    wrong and was checked against production: 6 rows have no ``date_end`` at
    all, including Field Training Exercises from 2021, 2022 and 2023. Treating
    a missing end as open-ended would have featured those as happening right
    now. So a missing end is always bounded.
    """
    start = event.date_start
    end = event.date_end
    if all_day is None:
        all_day = (start.hour == 0 and start.minute == 0
                   and (not end or (end.hour == 0 and end.minute == 0)))

    if end:
        # A single all-day event stores end == start (both midnight). Without
        # this it could never satisfy start <= now <= end and so could never
        # be shown as ongoing on its own day.
        if all_day and end <= start:
            return end + timedelta(days=1)
        return end

    if all_day:
        return start + timedelta(days=1)
    return start + timedelta(hours=DEFAULT_EVENT_HOURS)


# ─── iCal Parsing (reused from original) ────────────────────────────────────

def _unescape_ical_text(text: str) -> str:
    """Unescape iCal text property values (RFC 5545 §3.3.11)."""
    if not text:
        return text
    return (text
            .replace("\\n", "\n")
            .replace("\\N", "\n")
            .replace("\\,", ",")
            .replace("\\;", ";")
            .replace("\\\\", "\\"))


def _parse_ical_date(dtstr: str) -> Optional[datetime]:
    dtstr = dtstr.strip()
    if ":" in dtstr:
        dtstr = dtstr.split(":")[-1]
    try:
        if "T" in dtstr:
            if dtstr.endswith("Z"):
                return datetime.strptime(dtstr, "%Y%m%dT%H%M%SZ")
            return datetime.strptime(dtstr, "%Y%m%dT%H%M%S")
        else:
            return datetime.strptime(dtstr, "%Y%m%d")
    except ValueError:
        return None


def _expand_recurring(start: datetime, rrule_str: str,
                      window_start: datetime, window_end: datetime,
                      duration: Optional[timedelta] = None) -> list[tuple[datetime, Optional[datetime]]]:
    try:
        dtstart_str = start.strftime("%Y%m%dT%H%M%S") if start.hour or start.minute else start.strftime("%Y%m%d")
        rule_text = f"DTSTART:{dtstart_str}\nRRULE:{rrule_str}"
        rule = rrulestr(rule_text, ignoretz=True)
        occurrences = []
        for occ in rule.between(window_start, window_end, inc=True):
            end = occ + duration if duration else None
            occurrences.append((occ, end))
            if len(occurrences) >= 20:
                break
        return occurrences
    except Exception:
        return []


# ─── Recurring-event series builder (PP-224) ───────────────────────────────
MAX_SERIES_OCCURRENCES = 52
_WEEKDAY_CODES = {"MO", "TU", "WE", "TH", "FR", "SA", "SU"}


def build_rrule_from_form(form) -> Optional[str]:
    """Build an iCal RRULE string from create-event form fields, or None if not recurring.

    Form fields (all optional unless recurring):
      recur_freq      : '' | 'WEEKLY' | 'MONTHLY' | 'YEARLY'
      recur_monthly_mode (when MONTHLY):
          'day'        -> on a specific numeric day; recur_monthday (1-31, or -1 for last)
          'nth_weekday'-> recur_nth (1-4 or -1) + recur_weekday (MO..SU)
          'first_day'  -> BYMONTHDAY=1
          'last_day'   -> BYMONTHDAY=-1
      recur_end_mode  : 'count' | 'until'
      recur_count     : int (capped at MAX_SERIES_OCCURRENCES)
      recur_until     : 'YYYY-MM-DD'
    Returns an RRULE WITHOUT the leading 'RRULE:' prefix, or None.
    """
    freq = (form.get("recur_freq") or "").strip().upper()
    if freq not in ("WEEKLY", "MONTHLY", "YEARLY"):
        return None

    parts = [f"FREQ={freq}"]

    if freq == "MONTHLY":
        mode = (form.get("recur_monthly_mode") or "day").strip()
        if mode == "day":
            md = (form.get("recur_monthday") or "").strip()
            try:
                mdi = int(md)
            except ValueError:
                mdi = 0
            if mdi == -1 or 1 <= mdi <= 31:
                parts.append(f"BYMONTHDAY={mdi}")
        elif mode == "nth_weekday":
            nth = (form.get("recur_nth") or "").strip()
            wd = (form.get("recur_weekday") or "").strip().upper()
            try:
                nthi = int(nth)
            except ValueError:
                nthi = 0
            if wd in _WEEKDAY_CODES and (nthi == -1 or 1 <= nthi <= 4):
                parts.append(f"BYDAY={nthi}{wd}")
        elif mode == "first_day":
            parts.append("BYMONTHDAY=1")
        elif mode == "last_day":
            parts.append("BYMONTHDAY=-1")

    # End condition (required; default to a bounded count if somehow missing)
    end_mode = (form.get("recur_end_mode") or "count").strip()
    if end_mode == "until":
        until = (form.get("recur_until") or "").strip()
        if until:
            try:
                u = datetime.strptime(until, "%Y-%m-%d")
                parts.append(f"UNTIL={u.strftime('%Y%m%dT235959')}")
            except ValueError:
                parts.append(f"COUNT={MAX_SERIES_OCCURRENCES}")
        else:
            parts.append(f"COUNT={MAX_SERIES_OCCURRENCES}")
    else:
        cnt = (form.get("recur_count") or "").strip()
        try:
            cnti = int(cnt)
        except ValueError:
            cnti = MAX_SERIES_OCCURRENCES
        cnti = max(1, min(cnti, MAX_SERIES_OCCURRENCES))
        parts.append(f"COUNT={cnti}")

    return ";".join(parts)


def generate_series_starts(start: datetime, rrule_str: str) -> list[datetime]:
    """Expand an RRULE into a bounded list of occurrence start datetimes (<= 52).

    Always includes the DTSTART as the first occurrence. Hard-capped so a bad
    UNTIL can never produce an unbounded series.
    """
    try:
        dtstart_str = start.strftime("%Y%m%dT%H%M%S")
        rule = rrulestr(f"DTSTART:{dtstart_str}\nRRULE:{rrule_str}", ignoretz=True)
        out = []
        for occ in rule:
            out.append(occ)
            if len(out) >= MAX_SERIES_OCCURRENCES:
                break
        return out
    except Exception:
        return [start]


# ─── Series recurrence range editing (PP-326) ───────────────────────────────
_WEEKDAY_NAME = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _series_cadence(occurrences) -> Optional[tuple]:
    """Return a cadence descriptor for a series' occurrences, or None.

    Prefers the master row's stored recurrence_rule; falls back to inferring
    from the gaps between existing occurrences (weekly = 7-day gaps; monthly =
    28–32 day gaps, classified as day-of-month, nth-weekday, or last-weekday).

    Returns one of:
      ("weekly",)
      ("monthly_day", dom)            # dom: 1..31, or -1 for last day
      ("monthly_nth", nth, wd_name)   # nth: 1..5, or -1 for last weekday
    """
    if not occurrences:
        return None
    master = next((e for e in occurrences if e.is_series_master), occurrences[0])
    rule = (master.recurrence_rule or "").upper()
    if "WEEKLY" in rule:
        return ("weekly",)
    if "MONTHLY" in rule:
        m = re.search(r"BYMONTHDAY=(-?\d+)", rule)
        if m:
            return ("monthly_day", int(m.group(1)))
        m = re.search(r"BYDAY=(-?\d?)(MO|TU|WE|TH|FR|SA|SU)", rule)
        if m:
            nth = int(m.group(1) or "1")
            return ("monthly_nth", nth, m.group(2))
        return None
    dts = sorted(e.date_start for e in occurrences)
    if len(dts) < 2:
        return None
    gaps = [(dts[i + 1] - dts[i]).days for i in range(len(dts) - 1)]
    if all(6 <= g <= 8 for g in gaps):
        return ("weekly",)
    if all(27 <= g <= 35 for g in gaps):
        doms = {d.day for d in dts}
        if len(doms) == 1:
            return ("monthly_day", next(iter(doms)))
        wds = {d.weekday() for d in dts}
        if len(wds) == 1:
            wd = next(iter(wds))
            if all((d + timedelta(days=7)).month != d.month for d in dts):
                return ("monthly_nth", -1, _WEEKDAY_NAME[wd])
            nths = {((d.day - 1) // 7) + 1 for d in dts}
            if len(nths) == 1:
                return ("monthly_nth", next(iter(nths)), _WEEKDAY_NAME[wd])
    return None


def _nth_weekday_of_month(year: int, month: int, nth: int, wd_name: str) -> Optional[int]:
    """Day-of-month of the nth (or last) weekday, or None if absent that month."""
    wd = _WEEKDAY_NAME.index(wd_name)
    first_wd = calendar.monthrange(year, month)[0]  # weekday of day 1 (Mon=0)
    dom = 1 + ((wd - first_wd) % 7)
    if nth == -1:
        days_in = calendar.monthrange(year, month)[1]
        while dom + 7 <= days_in:
            dom += 7
        return dom
    dom += 7 * (nth - 1)
    if dom > calendar.monthrange(year, month)[1]:
        return None
    return dom


def _step_occurrence(dt: datetime, cadence: tuple, direction: int) -> datetime:
    """Return the next (+1) or previous (-1) occurrence datetime for the cadence."""
    if cadence[0] == "weekly":
        return dt + direction * timedelta(days=7)
    y, m = dt.year, dt.month
    m += direction
    if m == 0:
        y, m = y - 1, 12
    elif m == 13:
        y, m = y + 1, 1
    if cadence[0] == "monthly_day":
        dom = cadence[1]
        if dom == -1:
            dom = calendar.monthrange(y, m)[1]
        else:
            dom = min(dom, calendar.monthrange(y, m)[1])
    else:  # monthly_nth
        dom = _nth_weekday_of_month(y, m, cadence[1], cadence[2])
        if dom is None:
            return _step_occurrence(datetime(y, m, 1, dt.hour, dt.minute), cadence, direction)
    return datetime(y, m, dom, dt.hour, dt.minute)


def _occurrences_between(anchor: datetime, cadence: tuple, start: datetime, end: datetime) -> list[datetime]:
    """All occurrence datetimes on the cadence falling within [start, end]."""
    out = []
    d = anchor
    guard = 0
    while d > start and guard < 600:
        d = _step_occurrence(d, cadence, -1)
        guard += 1
    while d <= end and guard < 600:
        if d >= start:
            out.append(d)
        d = _step_occurrence(d, cadence, 1)
        guard += 1
    return out


def _parse_events_ical(ical_data: str, window_start: datetime, window_end: datetime) -> list[dict]:
    events = []
    blocks = re.findall(r'BEGIN:VEVENT(.*?)END:VEVENT', ical_data, re.DOTALL)
    for block in blocks:
        summary_m = re.search(r'SUMMARY:([^\r\n]+)', block)
        dtstart_m = re.search(r'DTSTART[^:]*:?([^\r\n]+)', block)
        dtend_m = re.search(r'DTEND[^:]*:?([^\r\n]+)', block)
        rrule_m = re.search(r'RRULE:([^\r\n]+)', block)
        location_m = re.search(r'LOCATION:([^\r\n]+)', block)
        desc_m = re.search(r'DESCRIPTION:([^\r\n]+)', block)
        if not summary_m or not dtstart_m:
            continue
        summary = summary_m.group(1).strip()
        start = _parse_ical_date(dtstart_m.group(1))
        end = _parse_ical_date(dtend_m.group(1)) if dtend_m else None
        # iCal all-day events: DTEND is exclusive (day after last day).
        # Detect by date-only format (no "T") and subtract 1 day.
        raw_dtstart = dtstart_m.group(1).strip()
        if ":" in raw_dtstart:
            raw_dtstart = raw_dtstart.split(":")[-1]
        if end and "T" not in raw_dtstart and end > start:
            end = end - timedelta(days=1)
        location = _unescape_ical_text(location_m.group(1).strip()) if location_m else None
        description = _unescape_ical_text(desc_m.group(1).strip()) if desc_m else None
        if not start or start.year < 2020:
            continue
        duration = (end - start) if (start and end) else None
        if rrule_m:
            for occ_start, occ_end in _expand_recurring(start, rrule_m.group(1), window_start, window_end, duration):
                if occ_start.year < 2020:
                    continue
                events.append({"summary": summary, "start": occ_start, "end": occ_end,
                               "location": location, "description": description})
        else:
            events.append({"summary": summary, "start": start, "end": end,
                           "location": location, "description": description})
    events.sort(key=lambda e: e["start"])
    return events


# ─── Formatting Helpers ──────────────────────────────────────────────────────

def _parse_blocks_form(form) -> list[int]:
    """PP-225: parse selected TRADOC block numbers from an event form.

    Prefers the multi-value `training_blocks` checkboxes/select; falls back to
    the legacy single `training_block` field. Returns a de-duplicated, sorted
    list of ints (empty if none selected).
    """
    raw = form.getlist("training_blocks")
    if not raw:
        single = (form.get("training_block") or "").strip()
        raw = [single] if single else []
    out = set()
    for v in raw:
        v = str(v).strip()
        if v.lstrip("-").isdigit():
            out.add(int(v))
    return sorted(out)


_EMPTY_P = r"<p>(?:<br\s*/?>|\s|&nbsp;)*</p>"
_CONSECUTIVE_EMPTY_P = re.compile(r"(?:%s\s*){2,}" % _EMPTY_P, re.IGNORECASE)
_LEADING_EMPTY_P = re.compile(r"^(?:%s\s*)+" % _EMPTY_P, re.IGNORECASE)
_TRAILING_EMPTY_P = re.compile(r"(?:%s\s*)+$" % _EMPTY_P, re.IGNORECASE)


# Rich-text sanitization allowlist for event descriptions. Mirrors
# announcements.py so Quill output is treated consistently everywhere. The
# template renders event.description with `| safe`, so this MUST sanitize to
# prevent stored XSS (reachable even by the description-only instructor path).
_DESC_ALLOWED_TAGS = [
    "p", "br", "b", "i", "u", "s", "strong", "em",
    "ul", "ol", "li", "a", "h1", "h2", "h3",
    "blockquote", "pre", "code", "span", "div", "img",
    "sub", "sup",
]
_DESC_ALLOWED_ATTRS = {
    "a": ["href", "target", "rel"],
    "img": ["src", "alt", "width", "height"],
    "span": ["style", "class"],
    "p": ["style", "class"],
    "div": ["style", "class"],
    "li": ["class"],
}


def _clean_description(html: str) -> str:
    """Sanitize + normalize a rich-text description before storing.

    Security: runs bleach.clean first so no <script>/onerror/etc. survives to
    the `| safe` render on event_detail.html (stored-XSS fix). Then normalizes
    Quill's empty-paragraph churn:
      - collapses any run of >=2 consecutive empty paragraphs to a single one
      - strips empty paragraphs at the very start and very end
    Blank lines the user intentionally put *between* content are preserved.
    """
    if not html:
        return ""
    s = bleach.clean(
        html.strip(),
        tags=_DESC_ALLOWED_TAGS,
        attributes=_DESC_ALLOWED_ATTRS,
        strip=True,
    )
    s = _CONSECUTIVE_EMPTY_P.sub("<p><br></p>", s)
    s = _LEADING_EMPTY_P.sub("", s)
    s = _TRAILING_EMPTY_P.sub("", s)
    return s.strip()


def _html_to_plain_text(html: str) -> str:
    """Strip HTML tags for plain-text channels (Talk) and emptiness checks."""
    import re
    import html as _html
    NL = chr(10)
    s = (html or "").replace("<br>", NL).replace("<br/>", NL).replace("<br />", NL)
    s = s.replace("</p>", NL).replace("</li>", NL)
    s = re.sub(r"<[^>]+>", "", s)
    return _html.unescape(s).strip()


def _parse_mil_datetime(date_str: str, time_str: str = "") -> datetime:
    """Parse a date string + optional HHMM military time into a naive CT datetime.

    Input is treated as CDT/CST (America/Chicago).
    Stored as naive CT to match CalDAV-synced events.
    date_str: '2026-03-15'
    time_str: '0600' or '' (blank = midnight / all-day)
    """
    d = datetime.strptime(date_str, "%Y-%m-%d")
    if time_str and len(time_str) == 4:
        hour = int(time_str[:2])
        minute = int(time_str[2:])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Invalid time: {time_str}")
        d = d.replace(hour=hour, minute=minute)
    return d  # store as naive CT


def _now_ct() -> datetime:
    """Current time as naive CT datetime — matches DB storage convention."""
    return datetime.now(_CDT).replace(tzinfo=None)


def _format_time_mil(dt: datetime) -> str:
    """Format time as military HHMM CT.

    DB stores naive datetimes in America/Chicago (CalDAV synced with TZID).
    """
    # Determine CDT vs CST label based on date
    local = dt.replace(tzinfo=_CDT) if dt.tzinfo is None else dt.astimezone(_CDT)
    tz_label = local.strftime("%Z")  # CDT or CST
    return f"{dt.hour:02d}{dt.minute:02d} {tz_label}"


def _format_date(dt: datetime, all_day: bool = False) -> str:
    # Include year for past/future events not in the current year
    fmt = "%a, %b %d, %Y" if dt.year != _now_ct().year else "%a, %b %d"
    if all_day:
        return dt.strftime(fmt)
    return dt.strftime(fmt) + " · " + _format_time_mil(dt)


def _format_range(start: datetime, end: Optional[datetime], all_day: bool = False) -> str:
    s = _format_date(start, all_day)
    if end and end != start:
        if all_day and (end - start).days > 1:
            s += f" – {_format_date(end - timedelta(days=1), True)}"
        elif not all_day and end.date() == start.date():
            s += f" – {_format_time_mil(end)}"
        elif not all_day:
            s += f" – {_format_date(end, False)}"
    return s


def _is_admin(user: dict) -> bool:
    """Check if user has command/s3/s1 roles."""
    roles = set(user.get("roles", []))
    return bool(roles & {"command", "s3", "s1", "admin"})


# ─── Calendar Sync ───────────────────────────────────────────────────────────

@router.post("/api/events/sync", response_class=HTMLResponse)
@require_role("command", "s3", "admin")
async def sync_calendar(request: Request):
    """Pull events from NC CalDAV and sync to DB."""
    settings = get_settings()
    nc_url = settings.nc_url
    user = request.session.get("user", {})

    now = datetime.utcnow()
    start = now.strftime("%Y%m%dT%H%M%SZ")
    end = (now + timedelta(days=365)).strftime("%Y%m%dT%H%M%SZ")

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.request(
                "REPORT",
                f"{nc_url}{CALENDAR_PATH}",
                content=REPORT_BODY.format(start=start, end=end),
                headers={"Depth": "1", "Content-Type": "application/xml"},
                auth=(CALENDAR_USER, CALENDAR_PASS),
            )
            resp.raise_for_status()

        window_start = now - timedelta(days=7)  # include very recent past
        window_end = now + timedelta(days=365)
        cal_events = _parse_events_ical(resp.text, window_start, window_end)

        if not cal_events:
            return HTMLResponse('<div class="alert alert-warning">No events found in calendar.</div>')

        created = 0
        updated = 0

        async with database.async_session() as db:
            # Get all active + recruit members for RSVP creation
            members_result = await db.execute(
                select(Member.id).where(
                    Member.status.in_(["active", "recruit"])
                )
            )
            member_ids = [r[0] for r in members_result.all()]

            for ev in cal_events:
                # Check for existing event by title + date_start (within same day)
                date_start = ev["start"]
                existing = await db.execute(
                    select(Event).where(
                        and_(
                            Event.title == ev["summary"],
                            func.date(Event.date_start) == date_start.date(),
                        )
                    )
                )
                event = existing.scalar_one_or_none()

                if event:
                    # Update existing
                    event.date_end = ev["end"]
                    event.location = ev.get("location") or event.location
                    event.description = ev.get("description") or event.description
                    event.updated_at = datetime.utcnow()
                    updated += 1
                else:
                    # Create new
                    category = _guess_category(ev["summary"])
                    # RSVP defaults on for all RSVP-eligible categories incl. FTX/MCFTX
                    rsvp_on = category in RSVP_CATEGORIES()
                    warno_sched = _calc_warno_schedule(category, date_start)
                    event = Event(
                        title=ev["summary"],
                        category=category,
                        description=ev.get("description"),
                        location=ev.get("location"),
                        date_start=date_start,
                        date_end=ev["end"],
                        status="active",
                        rsvp_enabled=rsvp_on,
                        warno_scheduled_at=warno_sched,
                        created_by=user.get("username", "sync"),
                        created_at=datetime.utcnow(),
                        updated_at=datetime.utcnow(),
                    )
                    db.add(event)
                    await db.flush()  # get event.id

                    # Create pending RSVPs only for RSVP-enabled events
                    if rsvp_on:
                        for mid in member_ids:
                            rsvp = EventRSVP(
                                event_id=event.id,
                                member_id=mid,
                                status="pending",
                                created_at=datetime.utcnow(),
                                updated_at=datetime.utcnow(),
                            )
                            db.add(rsvp)
                    created += 1

            await db.commit()

        return HTMLResponse(
            f'<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;margin-top:12px;">'
            f'✅ Sync complete — {created} created, {updated} updated from {len(cal_events)} calendar events.'
            f'</div>'
        )
    except Exception as e:
        return HTMLResponse(
            f'<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;margin-top:12px;">'
            f'❌ Sync failed: {e}</div>'
        )


# ─── Events List Page ────────────────────────────────────────────────────────

@router.get("/events", response_class=HTMLResponse)
@require_auth
async def events_page(request: Request):
    """Full events list page."""
    user = request.session.get("user", {})
    roles = set(user.get("roles", []))
    tab = request.query_params.get("tab", "all")

    async with database.async_session() as db:
        # Get member_id for current user
        member_result = await db.execute(
            select(Member.id).where(Member.nc_username == user.get("username", ""))
        )
        member_row = member_result.first()
        member_id = member_row[0] if member_row else None

        # Build query
        # Exclude cancelled occurrences from the list (still viewable directly
        # via /events/{id} with a Cancelled badge for audit purposes).
        query = (
            select(Event)
            .options(selectinload(Event.instructor))
            .where(Event.status != "cancelled")
            .order_by(Event.date_start.desc())
        )

        # Apply category filter
        tab_config = FILTER_TABS.get(tab, FILTER_TABS["all"])
        if tab_config["categories"]:
            query = query.where(Event.category.in_(tab_config["categories"]))

        result = await db.execute(query)
        events = result.scalars().all()

        # Batch RSVP counts — 1 query instead of N
        event_ids = [e.id for e in events]
        rsvp_stats_map = {}  # {event_id: {status: count}}
        if event_ids:
            rsvp_stats = await db.execute(
                select(
                    EventRSVP.event_id,
                    EventRSVP.status,
                    func.count(EventRSVP.id)
                ).where(EventRSVP.event_id.in_(event_ids))
                .group_by(EventRSVP.event_id, EventRSVP.status)
            )
            for eid, status, cnt in rsvp_stats.all():
                rsvp_stats_map.setdefault(eid, {})[status] = cnt

        # Batch user RSVPs — 1 query instead of N
        my_rsvps_map = {}  # {event_id: status}
        if member_id and event_ids:
            my_rsvps = await db.execute(
                select(EventRSVP.event_id, EventRSVP.status).where(
                    and_(EventRSVP.member_id == member_id, EventRSVP.event_id.in_(event_ids))
                )
            )
            for eid, status in my_rsvps.all():
                my_rsvps_map[eid] = status

        events_data = []
        now = _now_ct()
        for event in events:
            counts = rsvp_stats_map.get(event.id, {})
            attending = counts.get("attending", 0)
            declined = counts.get("declined", 0)
            pending = counts.get("pending", 0)
            total = attending + declined + pending

            all_day = (event.date_start.hour == 0 and event.date_start.minute == 0
                       and (not event.date_end or (event.date_end.hour == 0 and event.date_end.minute == 0)))

            # An event is only "past" once it has actually FINISHED. This used
            # to be `event.date_start < now`, which shunted an event into Past
            # Events the instant it began — so the thing you most need to reach
            # was hidden in a collapsed section exactly while it was running.
            effective_end = _effective_end(event, all_day)
            is_ongoing = event.date_start <= now <= effective_end
            is_past = effective_end < now

            events_data.append({
                "event": event,
                "icon": _get_icon(event.category),
                "category_label": CATEGORY_LABELS().get(event.category, event.category),
                "date_display": _format_range(event.date_start, event.date_end, all_day),
                "attending": attending,
                "declined": declined,
                "pending": pending,
                "total": total,
                "my_rsvp": my_rsvps_map.get(event.id),
                "is_past": is_past,
                "is_ongoing": is_ongoing,
            })
            
        # Get members for the instructor dropdown
        all_members_result = await db.scalars(select(Member).where(Member.status.in_(["active", "recruit"])).order_by(Member.last_name))
        members = all_members_result.all()

        # PP-225: selectable TRADOC blocks (single source of truth = TRADOC table)
        tradoc_blocks = await _active_tradoc_blocks(db)

    # Split into ongoing / upcoming / past. Ongoing is featured at the top of
    # the page rather than being buried in the collapsed Past section.
    ongoing = [e for e in events_data if e["is_ongoing"]]
    ongoing.sort(key=lambda e: e["event"].date_start)  # earliest start first
    upcoming = [e for e in events_data if not e["is_past"] and not e["is_ongoing"]]
    upcoming.reverse()  # ascending for upcoming
    past = [e for e in events_data if e["is_past"]]  # already desc from query

    # Needs Finalization — past FTX/MCFTX not yet finalized (Command/S3/S1 only)
    needs_finalization = []
    if roles & {"command", "s3", "s1", "admin"}:
        needs_finalization = [
            e for e in past
            if e["event"].category in ("ftx", "mcftx", "volunteering")
            and not e["event"].finalized_at
        ]

    # Needs AAR — finalized events whose AAR is still unpublished (Command/S3/S1 only).
    # An event "includes an AAR" if it is FTX/MCFTX or already carries AAR content.
    # AARs only count from when the feature shipped (2026-04-14, PP-118–126) — older
    # historical events predate AAR tracking and must not surface here.
    _aar_go_live = datetime(2026, 4, 14)
    needs_aar = []
    if roles & {"command", "s3", "s1", "admin"}:
        needs_aar = [
            e for e in past
            if e["event"].date_start >= _aar_go_live
            and e["event"].finalized_at
            and not e["event"].aar_published_at
            and (
                e["event"].category in ("ftx", "mcftx")
                or e["event"].aar_commander_intent is not None
                or e["event"].aar_mission_summary is not None
            )
        ]

    recipient_groups = await _build_recipient_groups(None)
    return templates.TemplateResponse("pages/events.html", {
        "request": request,
        "user": user,
        "is_admin": _is_admin(user),
        "can_create": bool(roles & {"command", "s3", "admin", "leader"}),
        "ongoing": ongoing,
        "upcoming": upcoming,
        "past": past,
        "needs_finalization": needs_finalization,
        "needs_aar": needs_aar,
        "current_tab": tab,
        "filter_tabs": FILTER_TABS,
        "categories": VALID_CATEGORIES(),
        "category_labels": CATEGORY_LABELS(),
        "members": members,
        "rank_abbr": _ranks.abbr_map(),
        "recipient_groups": recipient_groups,
        "tradoc_blocks": tradoc_blocks,
        "nc_rooms": _nc_rooms_svc.selectable_rooms(),
        "rsvp_categories": sorted(RSVP_CATEGORIES()),
    })


async def _active_tradoc_blocks(db):
    """Selectable TRADOC blocks for event forms (PP-225). Excludes the
    field-standing-tasks block (always credited) and archived blocks. Source of
    truth = the TRADOC table managed at /training/tradoc."""
    rows = await db.execute(
        select(TradocBlock.number, TradocBlock.name).where(
            and_(TradocBlock.archived == False, TradocBlock.number != FIELD_TASKS_BLOCK)
        ).order_by(TradocBlock.sort_order, TradocBlock.number)
    )
    return [{"number": r[0], "name": r[1]} for r in rows.all()]


# ─── Event Detail Page ───────────────────────────────────────────────────────


async def _maintain_event_roster(db, event_id, event):
    """Maintain event roster: add new members, prune separated ones.
    
    Called on event detail and roster partial loads for unfinalised, RSVP-enabled events.
    - Adds pending RSVPs for active/recruit members who joined after event creation
    - Removes ALL RSVPs (pending/attending/declined) for members who have been separated/inactivated
    """
    if not event or event.finalized_at:
        return
    # Keep the invitee roster in sync even before RSVP opens, for events that
    # have an invite target (e.g. an FTX with invite_groups='entire_unit').
    # RSVP being off gates the RSVP buttons, not the roster itself.
    if not event.rsvp_enabled and not (event.invite_groups or "").strip():
        return

    # Get existing RSVPs for this event
    existing_result = await db.execute(
        select(EventRSVP).where(EventRSVP.event_id == event_id)
    )
    existing_rsvps = existing_result.scalars().all()
    existing_by_member = {r.member_id: r for r in existing_rsvps}

    # Get target member IDs based on event invite_groups
    if event.invite_groups:
        group_keys = [g.strip() for g in event.invite_groups.split(",") if g.strip()]
        active_ids = await _resolve_invite_groups(db, group_keys)
    else:
        # Default: all active/recruit
        active_result = await db.execute(
            select(Member.id).where(
                Member.status.in_(["active", "recruit"]),
            )
        )
        active_ids = {r[0] for r in active_result.all()}

    changed = False

    # 1. Add missing members (new since event creation)
    missing = active_ids - set(existing_by_member.keys())
    for mid in missing:
        db.add(EventRSVP(
            event_id=event_id,
            member_id=mid,
            status="pending",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        ))
        changed = True

    # 2. Prune separated/inactive members only (not invite-group mismatches)
    #    Manual additions outside the invite group should persist.
    all_active_result = await db.execute(
        select(Member.id).where(
            Member.status.in_(["active", "recruit"]),
        )
    )
    all_active_ids = {r[0] for r in all_active_result.all()}

    for member_id, rsvp in existing_by_member.items():
        if member_id not in all_active_ids:
            await db.delete(rsvp)
            changed = True

    if changed:
        await db.commit()

@router.get("/events/{event_id}", response_class=HTMLResponse)
@require_auth
async def event_detail(request: Request, event_id: int):
    """Event detail page with RSVP and roster."""
    user = request.session.get("user", {})

    async with database.async_session() as db:
        result = await db.execute(
            select(Event).options(
                selectinload(Event.documents),
                selectinload(Event.instructor)
            ).where(Event.id == event_id)
        )
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("<h1>Event not found</h1>", status_code=404)

        # Get member_id
        member_result = await db.execute(
            select(Member.id).where(Member.nc_username == user.get("username", ""))
        )
        member_row = member_result.first()
        member_id = member_row[0] if member_row else None

        # My RSVP
        my_rsvp = None
        my_guest_count = 0
        my_meal_plan = False
        if member_id:
            rsvp_result = await db.execute(
                select(EventRSVP.status, EventRSVP.guest_count, EventRSVP.meal_plan).where(
                    and_(EventRSVP.event_id == event_id, EventRSVP.member_id == member_id)
                )
            )
            row = rsvp_result.first()
            if row:
                my_rsvp = row[0]
                my_guest_count = row[1] or 0
                my_meal_plan = bool(row[2])

        # Meal plan context (FTX/MCFTX with meal planning enabled).
        meal_event = event.category in ("ftx", "mcftx") and event.meal_planning_enabled
        meal_price = "15.00"
        meal_menu = "Sat Dinner, Sun Breakfast"
        if meal_event:
            from app.services.meals import meal_offer
            meal_price, meal_menu = await meal_offer(db, event)

        # Maintain roster: add new members, prune separated
        await _maintain_event_roster(db, event_id, event)

        # Roster with member info
        roster_result = await db.execute(
            select(EventRSVP, Member).join(Member, EventRSVP.member_id == Member.id).where(
                EventRSVP.event_id == event_id
            ).order_by(Member.last_name)
        )
        roster_rows = roster_result.all()

        attending = [(r, m) for r, m in roster_rows if r.status == "attending"]
        declined = [(r, m) for r, m in roster_rows if r.status == "declined"]
        pending = [(r, m) for r, m in roster_rows if r.status == "pending"]

        # Headcount rollup (social/family + FTX guests)
        guests_allowed = event.category in ("family_day", "social", "ftx", "mcftx")
        hc_members = len(attending)
        hc_guests = sum((r.guest_count or 0) for r, _ in attending)
        hc_total = hc_members + hc_guests

        all_day = (event.date_start.hour == 0 and event.date_start.minute == 0
                   and (not event.date_end or (event.date_end.hour == 0 and event.date_end.minute == 0)))
        
        all_members = await db.scalars(select(Member).where(Member.status.in_(["active", "recruit"])).order_by(Member.last_name))
        members = all_members.all()

        # AAR items (PP-125)
        aar_result = await db.execute(
            select(EventAARItem).where(EventAARItem.event_id == event_id).order_by(EventAARItem.ordinal)
        )
        aar_items = aar_result.scalars().all()

        # Training schedule blocks
        schedule_result = await db.execute(
            select(EventScheduleBlock)
            .where(EventScheduleBlock.event_id == event_id)
            .order_by(EventScheduleBlock.day_number, EventScheduleBlock.sort_order, EventScheduleBlock.start_time)
        )
        schedule_blocks = schedule_result.scalars().all()

        # Group schedule blocks by day
        schedule_by_day = {}
        for b in schedule_blocks:
            if b.day_number not in schedule_by_day:
                schedule_by_day[b.day_number] = []
            schedule_by_day[b.day_number].append(b)

        # Build instructor lookup for schedule blocks
        sched_instructor_ids = {b.instructor_id for b in schedule_blocks if b.instructor_id}
        schedule_instructors = {}
        if sched_instructor_ids:
            instr_result = await db.execute(
                select(Member).where(Member.id.in_(sched_instructor_ids))
            )
            for m in instr_result.scalars().all():
                abbr = _ranks.abbr_map().get(m.rank_grade, "")
                schedule_instructors[m.id] = f"{abbr} {m.last_name}".strip()

        # PP-225: selectable TRADOC blocks (single source of truth = TRADOC table)
        tradoc_blocks = await _active_tradoc_blocks(db)

    rsvp_locked = bool(event.rsvp_deadline and _now_ct() > event.rsvp_deadline)

    _uname = (user or {}).get("username")
    _is_instr = bool(
        event.instructor and event.instructor.nc_username
        and event.instructor.nc_username == _uname
    )
    # Owning leader (created the event) gets full edit; see edit_event auth.
    _owns_event = bool(
        "leader" in set((user or {}).get("roles", []))
        and event.created_by and event.created_by == _uname
    )
    _can_edit = _is_admin(user) or _is_instr or _owns_event
    # full_edit = may edit ALL fields (admins + owning leaders); instructors
    # get description-only, so they are excluded here.
    _full_edit = _is_admin(user) or _owns_event

    # FRAGOs issued against this event, newest first. Loaded here (rather than via the
    # Event.fragos relationship) so the ordering is explicit and the session is still open.
    async with database.async_session() as _fdb:
        _fragos = (await _fdb.execute(
            select(EventFrago)
            .where(EventFrago.event_id == event.id)
            .order_by(EventFrago.number.desc())
        )).scalars().all()
        _creator = await _resolve_creator(_fdb, event.created_by)
        # Series recurrence summary (PP-326): first/last occurrence + count +
        # a human cadence label, so the admin sees the range before editing it.
        series_summary = None
        if event.series_id:
            _sibs = (await _fdb.execute(
                select(Event).where(Event.series_id == event.series_id)
            )).scalars().all()
            _dts = sorted((e.date_start for e in _sibs if e.date_start is not None))
            if _dts:
                _cad = _series_cadence(_sibs)
                if _cad and _cad[0] == "weekly":
                    _label = "Weekly"
                elif _cad and _cad[0] == "monthly_day":
                    _label = f"Monthly (day {_cad[1]})" if _cad[1] != -1 else "Monthly (last day)"
                elif _cad and _cad[0] == "monthly_nth":
                    _nth = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th"}.get(_cad[1], str(_cad[1]) + "th") if _cad[1] != -1 else "last"
                    _label = f"Monthly ({_nth} {_cad[2]})"
                else:
                    _label = "Unknown cadence"
                series_summary = {
                    "count": len(_sibs),
                    "first": _dts[0],
                    "last": _dts[-1],
                    "cadence": _label,
                }

    return templates.TemplateResponse("pages/event_detail.html", {
        "members": members,
        "request": request,
        "user": user,
        "is_admin": _is_admin(user),
        "full_edit": _full_edit,
        "is_instructor": _is_instr,
        "can_edit": _can_edit,
        "event": event,
        "fragos": _fragos,
        "creator": _creator,
        "icon": _get_icon(event.category),
        "category_label": CATEGORY_LABELS().get(event.category, event.category),
        "date_display": _format_range(event.date_start, event.date_end, all_day),
        # Online-meeting support: curated NC Talk rooms for the dropdown + the
        # derived join link for the current event (if online).
        "nc_rooms": _nc_rooms_svc.selectable_rooms(),
        "talk_join_url": (_nc_rooms_svc.join_url(event.talk_token) if event.talk_token else None),
        "is_series": bool(event.series_id),
        "series_summary": series_summary,
        "my_rsvp": my_rsvp,
        "my_guest_count": my_guest_count,
        "guests_allowed": guests_allowed,
        "hc_members": hc_members,
        "hc_guests": hc_guests,
        "hc_total": hc_total,
        "rsvp_locked": rsvp_locked,
        "attending": attending,
        "rank_abbr": _ranks.abbr_map(),
        "declined": declined,
        "pending": pending,
        "documents": event.documents,
        "aar_items": aar_items,
        "schedule_blocks": schedule_blocks,
        "schedule_by_day": schedule_by_day,
        "schedule_instructors": schedule_instructors,
        "now": _now_ct(),
        "recipient_groups": await _build_recipient_groups(None),
        "tradoc_blocks": tradoc_blocks,
        "meal_event": meal_event,
        "my_meal_plan": my_meal_plan,
        "meal_price": meal_price,
        "meal_menu": meal_menu,
    })


# ─── RSVP Endpoints ─────────────────────────────────────────────────────────

@router.post("/api/events/{event_id}/rsvp", response_class=HTMLResponse)
@require_auth
async def submit_rsvp(request: Request, event_id: int, background_tasks: BackgroundTasks):
    """Submit or update RSVP for an event."""
    user = request.session.get("user", {})
    form = await request.form()
    new_status = form.get("status", "attending")

    if new_status not in ("attending", "declined"):
        return HTMLResponse("Invalid status", status_code=400)

    # Parse optional guest count (self-reported headcount, e.g. Family Day)
    raw_guests = (form.get("guest_count") or "").strip()
    guest_count = None
    if raw_guests != "":
        try:
            guest_count = max(0, min(50, int(raw_guests)))
        except ValueError:
            guest_count = None

    # Meal plan opt-in/out (FTX/MCFTX only). The choice is REQUIRED when
    # attending — this is not optional per Cav (2026-09-24).
    raw_meal = (form.get("meal_plan") or "").strip()
    meal_plan = raw_meal == "in"

    async with database.async_session() as db:
        # Check event exists and RSVP is enabled/open
        event_result = await db.execute(select(Event).where(Event.id == event_id))
        event = event_result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        if not event.rsvp_enabled:
            return HTMLResponse(
                '<div style="padding:8px;background:#b71c1c;color:#fff;border-radius:6px;font-size:13px;">RSVP is not enabled for this event.</div>'
            )
        if event.rsvp_deadline and _now_ct() > event.rsvp_deadline:
            return HTMLResponse(
                '<div style="padding:8px;background:#b71c1c;color:#fff;border-radius:6px;font-size:13px;">RSVP deadline has passed.</div>'
            )

        # Get member
        member_result = await db.execute(
            select(Member).where(Member.nc_username == user.get("username", ""))
        )
        member = member_result.scalar_one_or_none()
        if not member:
            return HTMLResponse("Member not found", status_code=404)
        member_id = member.id

        # Find or create RSVP
        rsvp_result = await db.execute(
            select(EventRSVP).where(
                and_(EventRSVP.event_id == event_id, EventRSVP.member_id == member_id)
            )
        )
        rsvp = rsvp_result.scalar_one_or_none()
        old_status = rsvp.status if rsvp else None

        # Meal plan applies to FTX/MCFTX. Required only when NEWLY attending, so a
        # post-attending guest_count update doesn't demand a meal re-pick.
        meal_event = event.category in ("ftx", "mcftx") and event.meal_planning_enabled
        meal_required = meal_event and new_status == "attending" and old_status != "attending"
        if meal_required and raw_meal not in ("in", "out"):
            return HTMLResponse(
                '<div style="padding:8px;background:#b71c1c;color:#fff;border-radius:6px;font-size:13px;">Please choose whether you\'re opting into the meal plan (in or out).</div>',
                status_code=400,
            )

        # Only honor guest count for events that support guests
        guests_allowed = event.category in ("family_day", "social", "ftx", "mcftx")
        event_category = event.category  # capture before session closes
        meal_planning_enabled = event.meal_planning_enabled  # capture before session closes
        from app.services.meals import meal_offer
        meal_price_txt, meal_menu_txt = await meal_offer(db, event)

        if rsvp:
            rsvp.status = new_status
            rsvp.responded_at = datetime.utcnow()
            rsvp.updated_at = datetime.utcnow()
            if guests_allowed and guest_count is not None:
                rsvp.guest_count = guest_count
            if new_status == "declined":
                rsvp.guest_count = 0
                rsvp.meal_plan = False
                rsvp.meal_paid = False
                rsvp.meal_payment_method = None
                rsvp.meal_paid_at = None
            elif meal_event and (old_status != "attending" or raw_meal in ("in", "out")):
                rsvp.meal_plan = meal_plan
        else:
            rsvp = EventRSVP(
                event_id=event_id,
                member_id=member_id,
                status=new_status,
                responded_at=datetime.utcnow(),
                guest_count=(guest_count or 0) if (guests_allowed and new_status == "attending") else 0,
                meal_plan=(meal_plan if meal_event else False),
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            db.add(rsvp)

        # Catch-up: if newly attending and OPORD/WARNO already issued, send emails + notification
        send_opord_catchup = (
            new_status == "attending"
            and old_status != "attending"
            and event.opord_issued_at
            and member.email
        )
        send_warno_catchup = (
            new_status == "attending"
            and old_status != "attending"
            and event.warno_issued_at
            and not event.opord_issued_at  # Don't send WARNO if OPORD already sent (OPORD supersedes)
            and member.email
        )

        # Capture data for background email before session closes
        catchup_email = None
        if send_opord_catchup or send_warno_catchup:
            local_dt = _fmt_ct_stored(event.date_start)
            date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0") + f" @ {local_dt.strftime('%H%M')} {local_dt.strftime('%Z')}"
            catchup_email = member.email
            evt_title = event.title
            evt_id = event.id
            evt_location = event.location or "TBD"

        if send_opord_catchup:
            # Build SMEAC for email
            smeac_html = ""
            smeac_paras = [
                ("1. SITUATION", event.opord_situation),
                ("2. MISSION", event.opord_mission),
                ("3. EXECUTION", event.opord_execution),
                ("4. ADMIN & LOGISTICS", event.opord_admin_logistics),
                ("5. COMMAND & SIGNAL", event.opord_command_signal),
            ]
            for label, para_content in smeac_paras:
                if para_content:
                    escaped = para_content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                    smeac_html += f'<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">{label}</h3><p style="color:#333;font-size:14px;line-height:1.6;">{escaped}</p>'

            freq_html = ""
            if event.freq_convoy_primary or event.freq_fob_primary:
                freq_html = '<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">RADIO FREQUENCIES</h3><p style="font-size:14px;">'
                if event.freq_convoy_primary:
                    freq_html += f'Convoy: <strong>{event.freq_convoy_primary}</strong>'
                    if event.freq_convoy_alternate:
                        freq_html += f' / {event.freq_convoy_alternate}'
                    freq_html += '<br>'
                if event.freq_fob_primary:
                    freq_html += f'FOB: <strong>{event.freq_fob_primary}</strong>'
                    if event.freq_fob_alternate:
                        freq_html += f' / {event.freq_fob_alternate}'
                freq_html += '</p>'

            maps_html = _site_maps_html(event)
            rally_html = ""
            if event.rally_point:
                rally_html = f'<p style="font-size:14px;"><strong>Rally Point:</strong> {event.rally_point}'
                if event.rally_point_time:
                    rally_html += f' @ {event.rally_point_time}'
                rally_html += '</p>'

            opord_html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #1a1a2e; line-height: 1.6; max-width: 650px; margin: 0 auto;">
<div style="background: #1a1a2e; padding: 20px; text-align: center;">
    <table style="margin: 0 auto;" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align: middle; padding-right: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/crest.png" alt="13th Legion" height="70">
        </td>
        <td style="vertical-align: middle; text-align: center;">
            <h1 style="color: #d4a537; margin: 0; font-size: 28px;">13TH LEGION</h1>
            <p style="color: #ccc; margin: 5px 0 0;">Texas State Militia - Dallas / Fort Worth</p>
        </td>
        <td style="vertical-align: middle; padding-left: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/tsm-seal.png" alt="TSM" height="70">
        </td>
    </tr></table>
</div>
<div style="padding: 20px;">
<h2 style="color: #2e7d32;">OPERATIONS ORDER - {evt_title}</h2>
<p><strong>Date:</strong> {date_str}<br>
<strong>Location:</strong> {evt_location}</p>
{rally_html}
{freq_html}
{maps_html}
{smeac_html}
<p style="margin-top: 20px;"><strong>Full details on the Portal:</strong><br>
<a href="{PORTAL_BASE}/events/{evt_id}" style="color: #6fa8dc;">{PORTAL_BASE}/events/{evt_id}</a></p>
<p style="margin-top: 20px;">
    <em>Nunquam Non Paratus,</em><br>
    <strong>S3 - Operations & Training</strong><br>
    13th Legion, Texas State Militia
</p>
</div>
<div style="background: #1a1a2e; padding: 10px; text-align: center; font-size: 11px; color: #888;">
    13th Legion - Texas State Militia - DFW
</div>
</body></html>"""

            opord_subject = f"OPORD - {evt_title}{_subject_date_suffix(event.date_start, event.date_end)}"

        # Notification for the member
        if send_opord_catchup:
            try:
                from app.routes.notifications import create_notification
                await create_notification(
                    db, member_id, "event", f"OPORD - {evt_title}",
                    body=f"{date_str} - Operations Order published",
                    link=f"/events/{evt_id}",
                    icon="📋"
                )
            except Exception:
                pass
        elif send_warno_catchup:
            try:
                from app.routes.notifications import create_notification
                await create_notification(
                    db, member_id, "event", f"RSVP Confirmed — {evt_title}",
                    body=f"{date_str} - RSVP now open",
                    link=f"/events/{evt_id}",
                    icon="⚡"
                )
            except Exception:
                pass

        await db.commit()
        rsvp_guest_count = rsvp.guest_count  # capture after commit, before session closes
        rsvp_meal_plan = rsvp.meal_plan

    # Background: send catch-up email
    if send_opord_catchup and catchup_email:
        def _send_opord_catchup_email():
            from app.integrations import email as email_service
            email_service.send_email(catchup_email, opord_subject, opord_html_body)

        background_tasks.add_task(_send_opord_catchup_email)

    elif send_warno_catchup and catchup_email:
        warno_html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #1a1a2e; line-height: 1.6; max-width: 650px; margin: 0 auto;">
<div style="background: #1a1a2e; padding: 20px; text-align: center;">
    <table style="margin: 0 auto;" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align: middle; padding-right: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/crest.png" alt="13th Legion" height="70">
        </td>
        <td style="vertical-align: middle; text-align: center;">
            <h1 style="color: #d4a537; margin: 0; font-size: 28px;">13TH LEGION</h1>
            <p style="color: #ccc; margin: 5px 0 0;">Texas State Militia - Dallas / Fort Worth</p>
        </td>
        <td style="vertical-align: middle; padding-left: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/tsm-seal.png" alt="TSM" height="70">
        </td>
    </tr></table>
</div>
<div style="padding: 20px;">
<h2 style="color: #c62828;">RSVP Confirmed</h2>
<p><strong>Date:</strong> {date_str}<br>
<strong>Location:</strong> {evt_location}</p>
<p>You're confirmed for the upcoming exercise. Details below.</p>
<p><strong>Full details on the Portal:</strong><br>
<a href="{PORTAL_BASE}/events/{evt_id}" style="color: #6fa8dc;">{PORTAL_BASE}/events/{evt_id}</a></p>
<p style="margin-top: 20px;">
    <em>Nunquam Non Paratus,</em><br>
    <strong>S3 - Operations & Training</strong><br>
    13th Legion, Texas State Militia
</p>
</div>
<div style="background: #1a1a2e; padding: 10px; text-align: center; font-size: 11px; color: #888;">
    13th Legion - Texas State Militia - DFW
</div>
</body></html>"""

        _warno_subject = f"RSVP Confirmed — {evt_title}{_subject_date_suffix(event.date_start, event.date_end)}"

        def _send_warno_catchup_email():
            from app.integrations import email as email_service
            email_service.send_email(catchup_email, _warno_subject, warno_html_body)

        background_tasks.add_task(_send_warno_catchup_email)

    # Return updated RSVP controls
    return _render_rsvp_controls(
        event_id, new_status,
        guests_allowed=(event_category in ("family_day", "social", "ftx", "mcftx")),
        guest_count=(rsvp_guest_count if new_status == "attending" else 0),
        meal_event=(event_category in ("ftx", "mcftx") and meal_planning_enabled),
        meal_plan=(rsvp_meal_plan if new_status == "attending" else False),
        meal_price=meal_price_txt,
        meal_menu=meal_menu_txt,
    )


def _render_rsvp_controls(
    event_id: int,
    current_status: str,
    guests_allowed: bool = False,
    guest_count: int = 0,
    meal_event: bool = False,
    meal_plan: bool = False,
    meal_price: str = "15.00",
    meal_menu: str = "Sat Dinner, Sun Breakfast",
) -> HTMLResponse:
    """Render inline RSVP buttons (+ optional guest-count stepper for social events)."""
    import html as _html
    attending_cls = "rsvp-btn-active" if current_status == "attending" else ""
    declined_cls = "rsvp-btn-active-danger" if current_status == "declined" else ""

    guest_html = ""
    if guests_allowed:
        show = "block" if current_status == "attending" else "none"
        guest_html = f"""
        <div id="guest-count-wrap-{event_id}" style="flex-basis:100%;display:{show};margin-top:4px;">
            <form hx-post="/api/events/{event_id}/rsvp" hx-target="#rsvp-controls-{event_id}" hx-swap="outerHTML">
                <input type="hidden" name="status" value="attending">
                <label style="font-size:12px;color:#bbb;display:block;margin-bottom:4px;">Guests you're bringing</label>
                <div style="display:flex;align-items:center;gap:6px;">
                    <input type="number" name="guest_count" value="{guest_count}" min="0" max="50"
                           style="width:70px;padding:6px;border-radius:6px;border:1px solid #444;background:#1a1a2e;color:#fff;font-size:14px;">
                    <button type="submit" class="rsvp-btn" style="padding:6px 12px;font-size:13px;">Update</button>
                </div>
                <div style="font-size:11px;color:#888;margin-top:4px;">Count only your guests (not yourself). Helps the host with the headcount.</div>
            </form>
        </div>"""

    meal_html = ""
    if meal_event:
        meal_html = f"""
        <div style="flex-basis:100%;padding:10px 14px;background:rgba(255,255,255,0.03);border:1px solid #2a2a3e;border-radius:8px;font-size:13px;color:#bbb;">
            <div style="font-size:12px;color:#888;margin-bottom:8px;">🍽️ <strong style="color:#ccc;">Meal plan</strong> — <strong>${_html.escape(meal_price)}</strong> ({_html.escape(meal_menu)}). Required.</div>
            <div style="display:flex;gap:14px;">
                <label style="display:flex;align-items:center;gap:5px;cursor:pointer;">
                    <input type="radio" name="meal_plan" value="in" {'checked' if meal_plan else ''} style="accent-color:#4caf50;">
                    <span>Opt in (+${_html.escape(meal_price)})</span>
                </label>
                <label style="display:flex;align-items:center;gap:5px;cursor:pointer;">
                    <input type="radio" name="meal_plan" value="out" {'checked' if current_status == "attending" and not meal_plan else ''} style="accent-color:#888;">
                    <span>Opt out</span>
                </label>
            </div>
        </div>"""

    html = f"""
    <div class="rsvp-controls" id="rsvp-controls-{event_id}">
        <form hx-post="/api/events/{event_id}/rsvp" hx-target="#rsvp-controls-{event_id}" hx-swap="outerHTML" style="display:contents;">
            <input type="hidden" name="status" value="attending">
            {meal_html}
            <button type="submit" class="rsvp-btn rsvp-btn-attend {attending_cls}">
                ✅ Attending
            </button>
        </form>
        <form hx-post="/api/events/{event_id}/rsvp" hx-target="#rsvp-controls-{event_id}" hx-swap="outerHTML" style="display:contents;">
            <input type="hidden" name="status" value="declined">
            <button type="submit" class="rsvp-btn rsvp-btn-decline {declined_cls}">
                ❌ Declined
            </button>
        </form>
        {guest_html}
    </div>"""
    return HTMLResponse(html)


@router.get("/api/events/{event_id}/roster", response_class=HTMLResponse)
@require_auth
async def event_roster(request: Request, event_id: int):
    """Return RSVP roster HTML partial. Shows confirmed attendees for finalized events."""
    async with database.async_session() as db:
        # Check if event is finalized
        evt = await db.execute(select(Event).where(Event.id == event_id))
        event = evt.scalar_one_or_none()

        # Dynamic roster: add new members, prune separated
        await _maintain_event_roster(db, event_id, event)

        roster_result = await db.execute(
            select(EventRSVP, Member).join(Member, EventRSVP.member_id == Member.id).where(
                EventRSVP.event_id == event_id
            ).order_by(Member.last_name)
        )
        roster_rows = roster_result.all()

    if event and event.finalized_at:
        # Finalized: show only confirmed attendees
        confirmed = [(r, m) for r, m in roster_rows if r.attended]
        absent = [(r, m) for r, m in roster_rows if not r.attended]
        count = len(confirmed)
        names = ", ".join(m.display_name for _, m in confirmed) if confirmed else "—"
        html = f"""
        <div style="margin-bottom:12px;">
            <div style="font-weight:600;color:#27ae60;font-size:14px;margin-bottom:4px;">
                Confirmed Attendees ({count})
            </div>
            <div style="font-size:13px;color:#ccc;padding-left:8px;">{names}</div>
        </div>"""
        if absent:
            absent_names = ", ".join(m.display_name for _, m in absent)
            html += f"""
        <div style="margin-bottom:12px;">
            <div style="font-weight:600;color:#888;font-size:14px;margin-bottom:4px;">
                Did Not Attend ({len(absent)})
            </div>
            <div style="font-size:13px;color:#666;padding-left:8px;">{absent_names}</div>
        </div>"""
    else:
        # Not finalized: show RSVP breakdown
        attending = [(r, m) for r, m in roster_rows if r.status == "attending"]
        declined = [(r, m) for r, m in roster_rows if r.status == "declined"]
        pending = [(r, m) for r, m in roster_rows if r.status == "pending"]
        html = _render_roster_section("Attending", attending, "#27ae60")
        html += _render_roster_section("Declined", declined, "#e74c3c")
        html += _render_roster_section("Pending", pending, "#f39c12")

    return HTMLResponse(html)


def _render_roster_section(label: str, entries: list, color: str) -> str:
    count = len(entries)
    names = _render_grouped_names(entries) if entries else "—"
    return f"""
    <div style="margin-bottom:12px;">
        <div style="font-weight:600;color:{color};font-size:14px;margin-bottom:4px;">
            {label} ({count})
        </div>
        <div style="font-size:13px;color:#ccc;padding-left:8px;line-height:1.7;">{names}</div>
    </div>"""


def _render_grouped_names(entries: list) -> str:
    """Group roster entries by team (TEAM_ORDER), then rank descending, then last name."""
    rank_map = _ranks.order_map()
    grouped: dict[str, list] = {}
    for r, m in entries:
        grouped.setdefault(m.team or "", []).append((r, m))

    def _team_key(name: str) -> tuple:
        return (TEAM_ORDER.get(name, 9999), name.lower())

    lines = []
    for team_name in sorted(grouped.keys(), key=_team_key):
        members = grouped[team_name]
        members.sort(
            key=lambda rm: (
                -rank_map.get(rm[1].rank_grade, -1),
                (rm[1].last_name or "").lower(),
            )
        )
        names = ", ".join(m.display_name for _, m in members)
        header = team_name or "Unassigned"
        lines.append(f'<span style="color:#8a8a9a;">{header}:</span> {names}')
    return "<br>".join(lines)


# ─── Event Creation ──────────────────────────────────────────────────────────

@router.post("/api/events/create", response_class=HTMLResponse)
@require_role("command", "s3", "admin", "leader")
async def create_event(request: Request):
    """Create a new event manually."""
    user = request.session.get("user", {})
    form = await request.form()

    title = form.get("title", "").strip()
    category = form.get("category", "other")
    # Meeting mode: online meetings pick an NC Talk room; location becomes the
    # room name and the join link is derived from the token at render time.
    meeting_mode = (form.get("meeting_mode") or "physical").strip().lower()
    meeting_mode = "online" if meeting_mode == "online" else "physical"
    talk_token = None
    if meeting_mode == "online":
        talk_token = (form.get("talk_token") or "").strip() or None
        from app.services import nc_rooms as _nc_rooms
        location = (_nc_rooms.name_for(talk_token) if talk_token else None) or "Online (Nextcloud Talk)"
    else:
        location = form.get("location", "").strip() or None
    description = _clean_description(form.get("description", "")) or None
    # PP-225: multi-select TRADOC blocks. Accept the new multi-value
    # training_blocks[] (preferred) and fall back to the legacy single field.
    training_blocks = _parse_blocks_form(form)
    instructor_id = form.get("instructor_id", "").strip()
    invite_groups = form.getlist("invite_groups")

    # Parse split date + military time fields
    date_start_date = form.get("date_start_date", "").strip()
    date_start_time = form.get("date_start_time", "").strip()
    date_end_date = form.get("date_end_date", "").strip()
    date_end_time = form.get("date_end_time", "").strip()

    if not title or not date_start_date:
        return HTMLResponse(
            '<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;">Title and start date are required.</div>'
        )

    try:
        date_start = _parse_mil_datetime(date_start_date, date_start_time)
        date_end = _parse_mil_datetime(date_end_date, date_end_time) if date_end_date else None
    except ValueError:
        return HTMLResponse(
            '<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;">Invalid date/time format. Use HHMM for time (e.g. 0600).</div>'
        )

    if category not in VALID_CATEGORIES():
        category = "other"

    # RSVP defaults on for all RSVP-eligible categories incl. FTX/MCFTX
    _rsvp_default = category in RSVP_CATEGORIES()
    # Explicit toggle from the create form overrides the category default
    # (checkbox present => honor it; absent field => fall back to the default).
    if "rsvp_enabled" in form.keys():
        rsvp_on = form.get("rsvp_enabled") == "on"
    else:
        rsvp_on = _rsvp_default

    # Optional RSVP deadline (mirrors update_event): default 2359 if date-only.
    rsvp_deadline = None
    if rsvp_on and form.get("rsvp_deadline_date"):
        try:
            _dl_time = form.get("rsvp_deadline_time", "").strip() or "2359"
            rsvp_deadline = _parse_mil_datetime(form["rsvp_deadline_date"].strip(), _dl_time)
        except ValueError:
            rsvp_deadline = None

    # Recurrence (PP-224): build RRULE + occurrence start datetimes.
    rrule_str = build_rrule_from_form(form)
    event_duration = (date_end - date_start) if date_end else None
    if rrule_str:
        starts = generate_series_starts(date_start, rrule_str)
        series_id = uuid.uuid4().hex
    else:
        starts = [date_start]
        series_id = None

    async with database.async_session() as db:
        # Resolve the RSVP recipient set ONCE (same for every occurrence)
        rsvp_member_ids = set()
        if rsvp_on:
            if invite_groups:
                rsvp_member_ids = await _resolve_invite_groups(db, invite_groups)
            else:
                ids_result = await db.execute(
                    select(Member.id).where(
                        Member.status.in_(["active", "recruit"])
                    )
                )
                rsvp_member_ids = {r[0] for r in ids_result.all()}

        first_event = None
        for idx, occ_start in enumerate(starts):
            occ_end = (occ_start + event_duration) if event_duration else None
            occ_warno = _calc_warno_schedule(category, occ_start)
            event = Event(
                title=title,
                category=category,
                description=description,
                location=location,
                meeting_mode=meeting_mode,
                talk_token=talk_token,
                date_start=occ_start,
                date_end=occ_end,
                status="active",
                rsvp_enabled=rsvp_on,
                rsvp_deadline=rsvp_deadline,
                warno_scheduled_at=occ_warno,
                training_block=(training_blocks[0] if training_blocks else None),
                training_blocks=(",".join(str(b) for b in training_blocks) if training_blocks else None),
                instructor_id=int(instructor_id) if instructor_id else None,
                invite_groups=",".join(invite_groups) if invite_groups else None,
                series_id=series_id,
                recurrence_rule=rrule_str if (series_id and idx == 0) else None,
                is_series_master=bool(series_id and idx == 0),
                created_by=user.get("username", "unknown"),
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            db.add(event)
            await db.flush()
            if first_event is None:
                first_event = event
            if rsvp_on and rsvp_member_ids:
                for mid in rsvp_member_ids:
                    db.add(EventRSVP(
                        event_id=event.id,
                        member_id=mid,
                        status="pending",
                        created_at=datetime.utcnow(),
                        updated_at=datetime.utcnow(),
                    ))

        await db.commit()

        from app.routes.notifications import create_notification_for_all
        n = len(starts)
        if n > 1:
            notif_title = f"📅 New Event Series: {title}"
            notif_body = f"{n} occurrences starting {date_start_date} {date_start_time}".strip()
        else:
            notif_title = f"📅 New Event: {title}"
            notif_body = f"{date_start_date} {date_start_time}".strip()
        await create_notification_for_all(
            db, "event", notif_title, body=notif_body,
            link=f"/events/{first_event.id}", icon="📅"
        )

        # Cross-post the new event to the T2 · Events Talk room.
        try:
            _d = _fmt_ct_stored(first_event.date_start)
            _dstr = _d.strftime("%a %d %b %Y").upper().lstrip("0") + f" @ {_d.strftime('%H%M')} {_d.strftime('%Z')}"
            _ev_msg = (
                f"📅 **New Event: {title}**\n\n"
                f"📆 {_dstr}\n"
                f"📍 {first_event.location or 'TBD'}\n\n"
                f"RSVP and details on the Portal.\n"
                f"🔗 {PORTAL_BASE}/events/{first_event.id}"
            )
            async with httpx.AsyncClient(timeout=15) as client:
                await client.post(
                    f"{get_settings().nc_url}/ocs/v2.php/apps/spreed/api/v1/chat/{EVENTS_TALK_ROOM()}",
                    headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                    auth=(NC_TALK_USER, NC_TALK_PASS),
                    data={"message": _ev_msg},
                )
        except Exception:
            # Cross-post failure must never block event creation.
            pass

    if len(starts) > 1:
        msg = f'✅ Series "{title}" created — {len(starts)} occurrences.'
    else:
        msg = f'✅ Event "{title}" created.'
    return HTMLResponse(
        '<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        f'{msg}</div>'
        '<script>setTimeout(()=>window.location.reload(),1000)</script>'
    )


# ─── Event Edit ──────────────────────────────────────────────────────────────

@router.post("/api/events/{event_id}/edit", response_class=HTMLResponse)
@require_auth
async def edit_event(request: Request, event_id: int):
    """Edit event details.

    Admins (command/s3/s1/admin) may edit all fields. The member assigned as the
    event instructor may edit ONLY the description (so they can post the topics
    they intend to cover). Anyone else gets 403.
    """
    _user = get_current_user(request)
    form = await request.form()

    import logging
    logger = logging.getLogger("events.edit")
    # Log field keys + truncated values (descriptions can be huge, e.g. pasted
    # base64 images) so the log stays readable.
    form_dict = {k: (str(form[k])[:120] + "…" if len(str(form[k])) > 120 else form[k]) for k in form}
    logger.warning(f"EDIT event_id={event_id} form={form_dict}")

    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)

        # ── Authorization: admin (full) vs owning leader (full) vs assigned
        # instructor (description-only).
        #   - command/s3/s1/admin: full edit on ALL events
        #   - leader: full edit ONLY on events they created (created_by)
        #   - assigned instructor: description-only on that event
        _roles = set((_user or {}).get("roles", []))
        _admin = _is_admin(_user)
        if not _admin and "leader" in _roles and event.created_by \
                and event.created_by == (_user or {}).get("username"):
            _admin = True  # owning leader gets full-edit privileges on their event
        _instructor_only = False
        if not _admin:
            _instr_username = None
            if event.instructor_id:
                _im = (await db.execute(
                    select(Member.nc_username).where(Member.id == event.instructor_id)
                )).scalar_one_or_none()
                _instr_username = _im
            if _instr_username and _instr_username == (_user or {}).get("username"):
                _instructor_only = True
            else:
                raise HTTPException(status_code=403, detail="Insufficient permissions")

        logger.warning(f"BEFORE: date_start={event.date_start}, date_end={event.date_end}")

        if _admin and form.get("title"):
            event.title = form["title"].strip()
        if _admin and form.get("category") and form["category"] in VALID_CATEGORIES():
            event.category = form["category"]
        # Meeting mode: physical (free-text location) vs online (NC Talk room).
        if _admin and form.get("meeting_mode") is not None:
            mode = form["meeting_mode"].strip().lower()
            event.meeting_mode = "online" if mode == "online" else "physical"
            if event.meeting_mode == "online":
                token = (form.get("talk_token") or "").strip()
                event.talk_token = token or None
                # Location display = the room name (join link derived at render).
                from app.services import nc_rooms as _nc_rooms
                event.location = _nc_rooms.name_for(token) if token else "Online (Nextcloud Talk)"
            else:
                event.talk_token = None
                if form.get("location") is not None:
                    event.location = form["location"].strip() or None
        elif _admin and form.get("location") is not None:
            event.location = form["location"].strip() or None
        # Description is editable by admins AND the assigned instructor.
        if form.get("description") is not None:
            event.description = _clean_description(form["description"]) or None
        if _admin and form.get("date_start_date"):
            try:
                event.date_start = _parse_mil_datetime(
                    form["date_start_date"].strip(),
                    form.get("date_start_time", "").strip()
                )
            except ValueError:
                pass
        if _admin and form.get("date_end_date"):
            try:
                event.date_end = _parse_mil_datetime(
                    form["date_end_date"].strip(),
                    form.get("date_end_time", "").strip()
                )
            except ValueError:
                pass
        # PP-225: multi-select TRADOC blocks. Only touch if the form carries
        # block fields (training_blocks[] multi-value or legacy training_block).
        if _admin and (("training_blocks" in form.keys()) or ("training_block" in form.keys())):
            tblocks = _parse_blocks_form(form)
            event.training_blocks = ",".join(str(b) for b in tblocks) if tblocks else None
            event.training_block = tblocks[0] if tblocks else None
        if _admin and form.get("instructor_id") is not None:
            iid = form["instructor_id"].strip()
            event.instructor_id = int(iid) if iid else None

        # RSVP controls
        if _admin and "rsvp_enabled" in form.keys():
            event.rsvp_enabled = form.get("rsvp_enabled") == "on"
        if _admin and form.get("rsvp_deadline_date"):
            try:
                # A deadline is an end-of-window: if no time is given, default
                # to 2359 (end of that day) rather than 0000 (start of day),
                # which is what users intuitively expect from a "deadline date".
                _dl_time = form.get("rsvp_deadline_time", "").strip() or "2359"
                event.rsvp_deadline = _parse_mil_datetime(
                    form["rsvp_deadline_date"].strip(),
                    _dl_time
                )
            except ValueError:
                pass
        elif _admin and "rsvp_deadline_date" in form.keys():
            # Explicitly cleared
            event.rsvp_deadline = None

        # invite_groups
        if _admin and "invite_groups" in form.keys():
            groups = form.getlist("invite_groups")
            event.invite_groups = ",".join(groups) if groups else None

        event.updated_at = datetime.utcnow()
        logger.warning(f"AFTER: date_start={event.date_start}, date_end={event.date_end}")

        # Series scope (PP-224 + PP-284): propagate CONTENT changes across the
        # series. Date/time stays per-occurrence (the recurrence pattern is a
        # separate operation). Scopes:
        #   'this'   (default) — only this occurrence
        #   'future' — this + all LATER occurrences in the series
        #   'series' — EVERY occurrence in the series (incl. past)
        scope = (form.get("series_scope") or "this").strip()
        if not _admin:
            scope = "this"  # instructors edit only this occurrence
        propagated = 0
        if scope in ("future", "series") and event.series_id:
            conds = [Event.series_id == event.series_id, Event.id != event.id]
            if scope == "future":
                conds.append(Event.date_start >= event.date_start)
            siblings = (await db.execute(select(Event).where(*conds))).scalars().all()
            for ev in siblings:
                ev.title = event.title
                ev.category = event.category
                ev.location = event.location
                ev.meeting_mode = event.meeting_mode
                ev.talk_token = event.talk_token
                ev.description = event.description
                ev.training_block = event.training_block
                ev.training_blocks = event.training_blocks
                # NOTE: instructor_id is deliberately NOT propagated. It is
                # per-occurrence assignment data (instructors rotate week to
                # week), not series content. Propagating it stamped one
                # instructor across every future occurrence and wiped the
                # rotation. Use the S3 Instructor Rotation tool to assign.
                ev.rsvp_enabled = event.rsvp_enabled
                ev.invite_groups = event.invite_groups
                ev.updated_at = datetime.utcnow()
                propagated += 1

        await db.commit()

    extra = f" (+{propagated} future occurrences)" if propagated else ""
    return HTMLResponse(
        '<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        f'✅ Event updated{extra}. <a href="/events/{event_id}" style="color:#8f8;text-decoration:underline;">Refresh</a></div>'
        f'<script>window.location.href="/events/{event_id}";</script>'
    )


def _resolve_series_targets(db_events, event, scope: str) -> list:
    """Given the anchor event and a series scope, return the list of target events.

    scope values:
      - "this"   : just this occurrence (default)
      - "future" : this occurrence + all later occurrences in the same series
      - "entire" : every occurrence in the same series (past + future)
    `db_events` is the list of sibling events already loaded for the series.
    """
    if not event.series_id or scope == "this":
        return [event]
    if scope == "entire":
        return db_events or [event]
    return [e for e in (db_events or [event]) if e.date_start >= event.date_start]


async def _delete_caldav_event(uid: str) -> bool:
    """Best-effort CalDAV DELETE for an event synced from the NC calendar.
    Portal-native events (no caldav_uid) are a no-op. Returns True on success."""
    if not uid:
        return False
    try:
        settings = get_settings()
        href = f"{settings.nc_url}{CALENDAR_PATH}{uid}.ics"
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.request(
                "DELETE", href,
                auth=(CALENDAR_USER, CALENDAR_PASS),
            )
            return r.status_code in (200, 202, 204, 404)
    except Exception:
        return False


#: created_by values written by automation rather than a person. Shown as-is
#: (they are already descriptive) and flagged so the UI can style them apart
#: from a real member.
_SYSTEM_CREATORS = ("backfill", "historical_backfill", "sync", "unknown", "system")


async def _resolve_creator(db, created_by: str) -> dict:
    """Turn ``events.created_by`` (an NC username) into something readable.

    The column has been populated on every event since the table existed — 375
    of 375 rows, no nulls — and drives the owning-leader edit permission. It was
    simply never rendered anywhere, so from the UI it looked like we weren't
    tracking it at all.

    Looks the member up by nc_username with **no status filter**: creators leave
    the unit, and an event created by someone since separated must still show
    their name rather than a bare username. Falls back to the stored string for
    automation ('backfill', 'spooky (series extend)', ...), which is already
    descriptive.
    """
    raw = (created_by or "").strip()
    if not raw:
        return {"raw": "", "display": "Unknown", "is_system": True, "member_id": None}

    lowered = raw.lower()
    looks_system = lowered in _SYSTEM_CREATORS or " " in raw
    if not looks_system:
        row = (await db.execute(
            select(Member).where(Member.nc_username == raw)
        )).scalar_one_or_none()
        if row is not None:
            return {
                "raw": raw,
                "display": row.display_name,
                "is_system": False,
                "member_id": row.id,
            }
    return {"raw": raw, "display": raw, "is_system": True, "member_id": None}


def _site_maps_html(event) -> str:
    """Training-site map links for an OPORD email, or "" if the event has no site.

    The maps were already picked in the S3 event builder (``s3_ops`` renders
    them via ``get_site_maps``) but never reached the published OPORD, so the
    people who actually needed them — everyone driving to the site — got an
    order with no map in it. Reported 2026-09-11.

    Links are absolute and point at ``/static``, which is served without
    authentication (verified: HTTP 200 application/pdf), so they open straight
    from the email rather than bouncing the reader through a login.
    """
    from app.training_sites import TRAINING_SITES, get_site_maps

    maps = get_site_maps(getattr(event, "training_site", None) or "")
    if not maps:
        return ""
    site = TRAINING_SITES.get(event.training_site, {})
    heading = f"MAPS — Training Site {site.get('name', event.training_site)}"
    if site.get("nickname"):
        heading += f" ({site['nickname']})"
    rows = "".join(
        f'<li style="margin:4px 0;">'
        f'<a href="{PORTAL_BASE}{m["url"]}" style="color:#6fa8dc;">{m["label"]}</a>'
        f'</li>'
        for m in maps
    )
    addr = f'<p style="font-size:13px;color:#555;margin:4px 0;">{site["address"]}</p>' \
        if site.get("address") else ""
    return (
        f'<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">{heading}</h3>'
        f'{addr}'
        f'<ul style="font-size:14px;margin:4px 0 0;padding-left:20px;">{rows}</ul>'
    )


def _site_maps_text(event) -> str:
    """Same map links as plain text, for NC Talk messages."""
    from app.training_sites import TRAINING_SITES, get_site_maps

    maps = get_site_maps(getattr(event, "training_site", None) or "")
    if not maps:
        return ""
    site = TRAINING_SITES.get(event.training_site, {})
    name = site.get("name", event.training_site)
    out = f"\n\U0001f5fa\ufe0f **Maps — Training Site {name}"
    if site.get("nickname"):
        out += f" ({site['nickname']})"
    out += "**\n"
    for m in maps:
        out += f"• {m['label']}: {PORTAL_BASE}{m['url']}\n"
    return out


async def _post_talk(room: str, message: str) -> None:
    """Best-effort NC Talk message post."""
    try:
        settings = get_settings()
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                f"{settings.nc_url}/ocs/v2.php/apps/spreed/api/v1/chat/{room}",
                headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                auth=(NC_TALK_USER, NC_TALK_PASS),
                data={"message": message},
            )
    except Exception:
        pass


async def _notify_affected(db, targets, *, action: str, anchor=None) -> str:
    """Fan out notifications for a cancel/delete.

    - Notifies every member with a non-declined RSVP on any target event.
    - Notifies command plus the event's own invite groups (the desk that owns
      the event, e.g. S6 for a shop meeting) — not a hardcoded S3.
    - Drops a message into the Announcements Talk room.
    Idempotent per event+action: a repeat submit does not stack duplicates.
    Returns a human-readable label for who was notified.
    action is 'cancelled' or 'deleted'.
    """
    from app.models.notifications import Notification
    from app.routes.notifications import create_notification

    # Display anchor: the occurrence the user acted on. Fallback is the earliest
    # target. targets can come from an unordered siblings query, so never
    # rely on targets[0] (it showed a random 2027 date on a real S6 cancel).
    anchor = anchor or min(targets, key=lambda t: (t.date_start, t.id))
    n = len(targets)
    verb = "Cancelled" if action == "cancelled" else "Deleted"
    icon = "❌" if action == "cancelled" else "🗑️"
    when = _format_range(anchor.date_start, anchor.date_end)
    occ = f" ({n} occurrences)" if n > 1 else ""
    title = f"{icon} Event {verb}: {anchor.title}"
    body = f"{when}{occ} — this event has been {action}."
    link = f"/events/{anchor.id}" if action == "cancelled" else "/events"
    # Keyed on the target SET (lowest id + count), not the anchor, so a repeat
    # submit of the same scope dedups no matter which occurrence was clicked.
    source_id = f"event:{min(t.id for t in targets)}:{action}:{n}"

    # Idempotency: skip anyone already notified for this exact event+action, so
    # a double- or triple-submitted cancel/delete cannot stack duplicates.
    already = {r[0] for r in (await db.execute(
        select(Notification.member_id).where(Notification.source_id == source_id)
    )).all()}

    target_ids = [t.id for t in targets]
    rsvp_rows = (await db.execute(
        select(EventRSVP.member_id).where(
            EventRSVP.event_id.in_(target_ids),
            EventRSVP.status != "declined",
        ).distinct()
    )).all()
    recipient_ids = {r[0] for r in rsvp_rows}

    # Command owns calendar changes; the event's invite groups own the event
    # itself (S6 for a shop meeting). Resolve both in one pass.
    keys = ["command"]
    for g in (anchor.invite_groups or "").split(","):
        g = g.strip()
        if g and g not in keys:  # 's6,command' must not repeat Command
            keys.append(g)
    recipient_ids |= await _resolve_invite_groups(db, keys)

    for mid in (recipient_ids - already):
        await create_notification(db, mid, "event", title, body=body, link=link, icon=icon, source_id=source_id)
    await db.commit()

    # Human label for the confirm banner.
    labels = ["Command"]
    if anchor.invite_groups:
        groups = await _build_recipient_groups(db)
        for k in keys[1:]:
            cfg = groups.get(k)
            labels.append(cfg.get("label", k) if cfg else k)
    audience_label = " + ".join(labels)

    talk_msg = (
        f"{icon} **Event {verb}** — {anchor.title}\n"
        f"📅 {when}{occ}\n"
        f"📍 {anchor.location or 'TBD'}\n\n"
        + (f"See the portal for details: {PORTAL_BASE}/events/{anchor.id}"
           if action == "cancelled" else
           "This event was removed from the calendar.")
    )
    await _post_talk(WARNO_TALK_ROOM(), talk_msg)
    return audience_label


@router.post("/api/events/{event_id}/cancel", response_class=HTMLResponse)
@require_role("command", "s3", "admin")
async def cancel_event(request: Request, event_id: int):
    """Cancel an event (PP-224). For series, supports this / future / entire.

    Cancelling sets status='cancelled' and disables RSVP. Does not hard-delete
    (preserves attendance history / audit). Notifies affected RSVPs + command +
    the event's invite groups, posts to Talk, and removes the NC calendar entry
    for synced events.
    """
    form = await request.form()
    scope = (form.get("series_scope") or "this").strip()
    async with database.async_session() as db:
        event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        siblings = []
        if event.series_id and scope in ("future", "entire"):
            siblings = (await db.execute(
                select(Event).where(Event.series_id == event.series_id)
            )).scalars().all()
        targets = _resolve_series_targets(siblings, event, scope)
        caldav_uids = [t.caldav_uid for t in targets if t.caldav_uid]
        for ev in targets:
            ev.status = "cancelled"
            ev.rsvp_enabled = False
            ev.updated_at = datetime.utcnow()
        await db.commit()
        n = len(targets)
        audience_label = await _notify_affected(db, targets, action="cancelled", anchor=event)

    for uid in caldav_uids:
        await _delete_caldav_event(uid)

    label = f"{n} occurrences cancelled" if n > 1 else "Event cancelled"
    return HTMLResponse(
        '<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;">'
        f'✅ {label}. Affected members and {audience_label} have been notified.</div>'
        '<script>setTimeout(()=>window.location.href="/events",1200)</script>'
    )


@router.post("/api/events/{event_id}/delete", response_class=HTMLResponse)
@require_role("command", "s3", "admin")
async def delete_event(request: Request, event_id: int):
    """Hard-delete an event (PP-224). For series, supports this / future / entire.

    Removes the event(s) and all attached RSVPs/documents/etc via ORM cascade,
    removes the NC calendar entry for synced events, and notifies command plus
    the event's invite groups and anyone who had RSVP'd. Use for mistakes/test events; prefer cancel for real
    events you want to keep an audit trail for.
    """
    form = await request.form()
    scope = (form.get("series_scope") or "this").strip()
    async with database.async_session() as db:
        event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        siblings = []
        if event.series_id and scope in ("future", "entire"):
            siblings = (await db.execute(
                select(Event).where(Event.series_id == event.series_id)
            )).scalars().all()
        targets = _resolve_series_targets(siblings, event, scope)
        caldav_uids = [t.caldav_uid for t in targets if t.caldav_uid]
        n = len(targets)
        audience_label = await _notify_affected(db, targets, action="deleted", anchor=event)
        for ev in targets:
            await db.delete(ev)
        await db.commit()

    for uid in caldav_uids:
        await _delete_caldav_event(uid)

    label = f"{n} occurrences deleted" if n > 1 else "Event deleted"
    return HTMLResponse(
        '<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;">'
        f'✅ {label}. Affected members and {audience_label} have been notified.</div>'
        '<script>setTimeout(()=>window.location.href="/events",1200)</script>'
    )


@router.post("/api/events/{event_id}/series-recurrence", response_class=HTMLResponse)
@require_role("command", "s3", "admin")
async def edit_series_recurrence(request: Request, event_id: int):
    """Edit the recurrence range (start/end) of an in-progress series (PP-326).

    The series is materialized (one Event row per occurrence, linked by
    series_id), so this reconciles the set of occurrences to match the cadence
    over the requested [start, end] window:

      * occurrences missing from the window are added (cloned from the series
        anchor: title/category/mode/channel/description/invites/blocks);
      * FUTURE occurrences that now fall outside the window are cancelled
        (never hard-deleted — attendance history is preserved);
      * past occurrences are never touched.

    The cadence is taken from the master row's recurrence_rule when present,
    else inferred from the gaps between existing occurrences. If neither is
    available, the edit is refused with a clear message.
    """
    form = await request.form()
    start_raw = (form.get("series_start") or "").strip()
    end_raw = (form.get("series_end") or "").strip()

    def _err(msg: str) -> HTMLResponse:
        return HTMLResponse(
            f'<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;">{msg}</div>'
        )

    async with database.async_session() as db:
        event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        if not event.series_id:
            return _err("This event is not part of a recurring series.")

        siblings = (await db.execute(
            select(Event).where(Event.series_id == event.series_id)
        )).scalars().all()
        if not siblings:
            return _err("Series has no occurrences.")

        cadence = _series_cadence(siblings)
        if cadence is None:
            return _err("Could not determine this series' recurrence pattern. "
                        "Create a new recurring series (Repeat) instead.")

        anchor = min((e for e in siblings if e.date_start is not None), key=lambda e: e.date_start)
        duration = (anchor.date_end - anchor.date_start) if anchor.date_end else None

        def _parse(raw: str) -> Optional[date]:
            try:
                return datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                return None

        now = _now_ct()
        current_first = min((e.date_start for e in siblings if e.date_start is not None))
        current_last = max((e.date_start for e in siblings if e.date_start is not None))

        start_date = _parse(start_raw) if start_raw else current_first.date()
        end_date = _parse(end_raw) if end_raw else current_last.date()
        if start_date is None or end_date is None:
            return _err("Invalid date. Use YYYY-MM-DD.")
        if start_date > end_date:
            return _err("Start date is after the end date.")

        # Inclusive day boundaries so an occurrence on the end date is kept.
        start_dt = datetime.combine(start_date, dtime.min)
        end_dt = datetime.combine(end_date, dtime.max)
        targets = _occurrences_between(anchor.date_start, cadence, start_dt, end_dt)
        existing = {e.date_start: e for e in siblings if e.date_start is not None}

        added = 0
        for occ in targets:
            if occ in existing:
                continue
            db.add(Event(
                title=anchor.title,
                category=anchor.category,
                description=anchor.description,
                location=anchor.location,
                meeting_mode=anchor.meeting_mode,
                talk_token=anchor.talk_token,
                date_start=occ,
                date_end=(occ + duration) if duration else None,
                status="active",
                rsvp_enabled=anchor.rsvp_enabled,
                training_block=anchor.training_block,
                training_blocks=anchor.training_blocks,
                instructor_id=None,  # rotation tool assigns
                invite_groups=anchor.invite_groups,
                series_id=event.series_id,
                is_series_master=False,
                created_by=get_current_user(request).get("username", "unknown"),
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            ))
            added += 1

        cancelled = 0
        target_set = set(targets)
        for e in siblings:
            if e.date_start is None or e.date_start <= now:
                continue
            if e.date_start not in target_set and e.status != "cancelled":
                e.status = "cancelled"
                e.rsvp_enabled = False
                e.updated_at = datetime.utcnow()
                cancelled += 1

        await db.commit()

    return HTMLResponse(
        '<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        f'✅ Series recurrence updated — {added} occurrence(s) added, {cancelled} future occurrence(s) cancelled. '
        f'<a href="/events/{event_id}" style="color:#8f8;text-decoration:underline;">Refresh</a></div>'
        '<script>setTimeout(()=>window.location.href="/events/' + str(event_id) + '",1200)</script>'
    )


# ─── Dashboard Widget (updated to use DB with CalDAV fallback) ───────────────

@router.get("/api/events/tradoc-agenda", response_class=HTMLResponse, response_model=None)
@require_auth
async def tradoc_agenda(request: Request):
    """Render a training agenda (TRADOC subjects) for the given block numbers, for
    one-click insertion into an FTX event description. ?blocks=1,3 (and
    optionally &include_every=1 to append the Field Standing Tasks block)."""
    from app.settings import PUBLIC_BASE_URL
    qs = request.query_params
    raw = (qs.get("blocks") or "").strip()
    block_nums = []
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            block_nums.append(int(part))
    include_every = qs.get("include_every", "1") not in ("0", "false", "")
    # Always surface the field-standing-tasks block for FTXs unless explicitly off.
    ordered = block_nums + ([FIELD_TASKS_BLOCK] if (include_every and FIELD_TASKS_BLOCK not in block_nums) else [])
    if not ordered:
        return HTMLResponse('<p style="color:#888;">Select one or more training blocks first.</p>')

    async with database.async_session() as db:
        blocks = (await db.execute(
            select(TradocBlock).where(TradocBlock.archived.is_(False))
        )).scalars().all()
        by_num = {b.number: b for b in blocks}
        parts = []
        for num in ordered:
            blk = by_num.get(num)
            if not blk:
                continue
            items = (await db.execute(
                select(TradocItem)
                .where(TradocItem.block == num, TradocItem.archived.is_(False))
                .order_by(TradocItem.sort_order, TradocItem.name)
            )).scalars().all()
            if not items:
                continue
            parts.append(f"<h3>{blk.name}</h3>")
            lis = []
            for it in items:
                label = it.name
                # Link items that have docs to the TRADOC subject page.
                if it.doc_type and it.doc_type != "none":
                    url = f"{PUBLIC_BASE_URL}/training/tradoc"
                    label = f'<a href="{url}">{it.name}</a>'
                suffix = " <em>(optional)</em>" if it.optional else ""
                lis.append(f"<li>{label}{suffix}</li>")
            parts.append("<ul>" + "".join(lis) + "</ul>")

    if not parts:
        return HTMLResponse('<p style="color:#888;">No TRADOC subjects found for the selected blocks.</p>')
    agenda = '<h2>Training Agenda</h2>' + "".join(parts)
    return HTMLResponse(agenda)


@router.get("/api/events/upcoming", response_class=HTMLResponse)
@require_auth
async def upcoming_events(request: Request):
    """Dashboard widget — upcoming events from DB, with CalDAV fallback."""
    user = request.session.get("user", {})
    now = _now_ct()

    async with database.async_session() as db:
        # Try DB first — deduplicate recurring events (show next occurrence only)
        result = await db.execute(
            select(Event)
            .where(Event.date_start >= now, Event.status != "cancelled")
            .order_by(Event.date_start).limit(50)
        )
        all_events = result.scalars().all()

        # Keep only the first (soonest) occurrence per title
        # Hide FTX/MCFTX events until WARNO is issued
        seen_titles = set()
        events = []
        for ev in all_events:
            if ev.title not in seen_titles:
                # FTX/MCFTX only appear after WARNO issued
                if ev.category in ("ftx", "mcftx") and not ev.warno_issued_at:
                    continue
                seen_titles.add(ev.title)
                events.append(ev)
            if len(events) >= 4:
                break

        if events:
            # Get member_id for RSVP badge
            member_result = await db.execute(
                select(Member.id).where(Member.nc_username == user.get("username", ""))
            )
            member_row = member_result.first()
            member_id = member_row[0] if member_row else None

            # Batch RSVP counts — 1 query instead of N
            event_ids = [e.id for e in events]
            rsvp_stats_map = {}
            if event_ids:
                rsvp_stats = await db.execute(
                    select(
                        EventRSVP.event_id,
                        EventRSVP.status,
                        func.count(EventRSVP.id)
                    ).where(EventRSVP.event_id.in_(event_ids))
                    .group_by(EventRSVP.event_id, EventRSVP.status)
                )
                for eid, status, cnt in rsvp_stats.all():
                    rsvp_stats_map.setdefault(eid, {})[status] = cnt

            # Batch user RSVPs — 1 query instead of N
            my_rsvps_map = {}
            if member_id and event_ids:
                my_rsvps = await db.execute(
                    select(EventRSVP.event_id, EventRSVP.status).where(
                        and_(EventRSVP.member_id == member_id, EventRSVP.event_id.in_(event_ids))
                    )
                )
                for eid, status in my_rsvps.all():
                    my_rsvps_map[eid] = status

            html_parts = []
            for event in events:
                counts = rsvp_stats_map.get(event.id, {})
                attending = counts.get("attending", 0)
                total = attending + counts.get("declined", 0) + counts.get("pending", 0)
                my_rsvp = my_rsvps_map.get(event.id)

                icon = _get_icon(event.category)
                all_day = (event.date_start.hour == 0 and event.date_start.minute == 0)
                date_str = _format_date(event.date_start, all_day)

                # Days-until badge
                delta = (event.date_start.date() - _now_ct().date()).days
                if delta == 0:
                    badge = '<span style="background:#c62828;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">TODAY</span>'
                elif delta == 1:
                    badge = '<span style="background:#ef6c00;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">TOMORROW</span>'
                elif delta <= 14:
                    badge = f'<span style="background:#2e7d32;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">{delta}d</span>'
                elif delta <= 30:
                    badge = f'<span style="background:#1565c0;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">{delta}d</span>'
                else:
                    badge = f'<span style="font-size:11px;color:#888;margin-left:8px;">{delta}d</span>'

                # RSVP badge
                rsvp_badge = ""
                if my_rsvp == "attending":
                    rsvp_badge = '<span style="background:#27ae60;color:#fff;font-size:10px;padding:2px 6px;border-radius:8px;margin-left:6px;">GOING</span>'
                elif my_rsvp == "declined":
                    rsvp_badge = '<span style="background:#e74c3c;color:#fff;font-size:10px;padding:2px 6px;border-radius:8px;margin-left:6px;">DECLINED</span>'
                elif my_rsvp == "pending":
                    rsvp_badge = '<span style="background:#f39c12;color:#000;font-size:10px;padding:2px 6px;border-radius:8px;margin-left:6px;">PENDING</span>'

                headcount = f'<div style="font-size:12px;color:#999;white-space:nowrap;flex-shrink:0;text-align:right;">{attending}/{total}<br>attending</div>'

                html_parts.append(f"""
                <a href="/events/{event.id}" style="text-decoration:none;color:inherit;">
                <div style="display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid rgba(255,255,255,0.06);cursor:pointer;transition:background 0.2s;overflow:hidden;" onmouseover="this.style.background='rgba(255,255,255,0.03)'" onmouseout="this.style.background='transparent'">
                    <div style="font-size:24px;min-width:32px;flex-shrink:0;text-align:center;">{icon}</div>
                    <div style="flex:1;min-width:0;">
                        <div style="font-weight:600;">{event.title}</div>
                        <div style="font-size:13px;color:#aaa;">{date_str} {badge}{rsvp_badge}</div>
                    </div>
                    {headcount}
                </div>
                </a>""")

            if html_parts:
                return HTMLResponse("".join(html_parts))

    # ─── CalDAV fallback if DB is empty ─────────────────────
    return await _caldav_fallback_widget()


async def _caldav_fallback_widget() -> HTMLResponse:
    """Original CalDAV-only widget as fallback."""
    settings = get_settings()
    nc_url = settings.nc_url
    now = datetime.utcnow()
    start = now.strftime("%Y%m%dT%H%M%SZ")
    end = (now + timedelta(days=90)).strftime("%Y%m%dT%H%M%SZ")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.request(
                "REPORT", f"{nc_url}{CALENDAR_PATH}",
                content=REPORT_BODY.format(start=start, end=end),
                headers={"Depth": "1", "Content-Type": "application/xml"},
                auth=(CALENDAR_USER, CALENDAR_PASS),
            )
            resp.raise_for_status()

        window_start = now
        window_end = now + timedelta(days=90)
        events = _parse_events_ical(resp.text, window_start, window_end)

        if not events:
            return HTMLResponse('<p class="text-muted">No upcoming events.</p>')

        seen = set()
        unique = []
        for ev in events:
            if ev["summary"] not in seen:
                seen.add(ev["summary"])
                unique.append(ev)

        html_parts = []
        for ev in unique[:10]:
            all_day = ev["start"].hour == 0 and ev["start"].minute == 0
            date_str = _format_range(ev["start"], ev["end"], all_day)
            icon = _get_icon(_guess_category(ev["summary"]))
            delta = (ev["start"].date() - _now_ct().date()).days
            if delta == 0:
                badge = '<span style="background:#c62828;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">TODAY</span>'
            elif delta == 1:
                badge = '<span style="background:#ef6c00;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">TOMORROW</span>'
            elif delta <= 14:
                badge = f'<span style="background:#2e7d32;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">{delta}d</span>'
            else:
                badge = f'<span style="font-size:11px;color:#888;margin-left:8px;">{delta}d</span>'

            html_parts.append(f"""
            <div style="display:flex;align-items:flex-start;gap:12px;padding:10px 0;border-bottom:1px solid rgba(255,255,255,0.06);">
                <div style="font-size:24px;min-width:32px;text-align:center;">{icon}</div>
                <div style="flex:1;">
                    <div style="font-weight:600;">{ev["summary"]}{badge}</div>
                    <div style="font-size:13px;color:#aaa;">{date_str}</div>
                </div>
            </div>""")

        return HTMLResponse("".join(html_parts))
    except Exception as e:
        return HTMLResponse(f'<p class="text-muted">⚠️ Could not load events: {e}</p>')


# ─── Pending Finalization Widget (Dashboard) ────────────────────────────────

@router.get("/api/events/pending-finalization", response_class=HTMLResponse)
@require_auth
async def pending_finalization_widget(request: Request):
    """Dashboard widget — past FTX/MCFTXs awaiting attendance confirmation."""
    user = request.session.get("user", {})
    roles = set(user.get("roles", []))

    # Only visible to Command/S3/S1
    if not (roles & {"command", "s3", "s1", "admin"}):
        return HTMLResponse("")

    now = _now_ct()
    async with database.async_session() as db:
        result = await db.execute(
            select(Event).where(
                Event.category.in_(["ftx", "mcftx"]),
                Event.date_start < now,
                Event.finalized_at == None,
            ).order_by(Event.date_start.desc()).limit(10)
        )
        events = result.scalars().all()

    if not events:
        return HTMLResponse("")

    html_parts = [
        '<div style="background:rgba(212,165,55,0.1);border:1px solid rgba(212,165,55,0.4);'
        'border-radius:8px;padding:16px;margin-bottom:24px;">'
        '<div style="font-family:\'Oswald\',sans-serif;font-size:0.8rem;color:#d4a537;'
        'text-transform:uppercase;letter-spacing:0.05em;margin-bottom:12px;">'
        f'⚠️ Awaiting Attendance Confirmation ({len(events)})</div>'
    ]

    for event in events:
        icon = _get_icon(event.category)
        all_day = (event.date_start.hour == 0 and event.date_start.minute == 0
                   and (not event.date_end or (event.date_end.hour == 0 and event.date_end.minute == 0)))
        date_str = _format_range(event.date_start, event.date_end, all_day)
        _bl = event.block_list
        block_str = (' · Block ' + ', '.join(str(b) for b in _bl)) if _bl else ''

        html_parts.append(f"""
        <a href="/events/{event.id}" style="text-decoration:none;color:inherit;">
        <div style="display:flex;align-items:center;gap:12px;padding:10px 12px;background:#0f3460;
                    border:1px solid rgba(212,165,55,0.3);border-radius:6px;margin-bottom:6px;
                    cursor:pointer;transition:border-color 0.2s;"
             onmouseover="this.style.borderColor='#d4a537'" onmouseout="this.style.borderColor='rgba(212,165,55,0.3)'">
            <div style="font-size:24px;">{icon}</div>
            <div style="flex:1;">
                <div style="font-weight:600;font-size:14px;">{event.title}</div>
                <div style="font-size:12px;color:#aaa;">{date_str}{block_str}</div>
            </div>
            <div style="font-size:12px;color:#d4a537;font-weight:600;">Confirm →</div>
        </div>
        </a>""")

    html_parts.append("</div>")
    return HTMLResponse("".join(html_parts))


# ─── WARNO Banner (Dashboard) ───────────────────────────────────────────────

@router.get("/api/events/warno-banner", response_class=HTMLResponse)
@require_auth
async def warno_banner(request: Request):
    """Render WARNO banner for the next FTX/MCFTX with an issued (or auto-issuing) WARNO."""
    user = request.session.get("user", {})
    now = _now_ct()

    async with database.async_session() as db:
        # Auto-issue any WARNOs whose scheduled time has passed
        pending_warnos = await db.execute(
            select(Event).where(
                Event.category.in_(["ftx", "mcftx"]),
                Event.date_start > now,
                Event.warno_scheduled_at != None,
                Event.warno_scheduled_at <= now,
                Event.warno_issued_at == None,
            )
        )
        for event in pending_warnos.scalars().all():
            # _activate_warno atomically claims warno_issued_at (idempotent) —
            # do NOT pre-set it here or two concurrent banner loads both send.
            await _activate_warno(db, event)
        await db.commit()

        # Find next FTX/MCFTX with an issued WARNO
        result = await db.execute(
            select(Event).where(
                Event.category.in_(["ftx", "mcftx"]),
                Event.date_start > now,
                Event.warno_issued_at != None,
            ).order_by(Event.date_start)
        )
        event = result.scalars().first()

        if not event:
            return HTMLResponse("")  # No active WARNO — empty banner area

        # Get RSVP counts
        counts_result = await db.execute(
            select(
                EventRSVP.status,
                func.count(EventRSVP.id)
            ).where(EventRSVP.event_id == event.id)
            .group_by(EventRSVP.status)
        )
        counts = dict(counts_result.all())
        attending = counts.get("attending", 0)
        declined = counts.get("declined", 0)
        pending = counts.get("pending", 0)

        # Get user's RSVP status
        member_result = await db.execute(
            select(Member.id).where(Member.nc_username == user.get("username", ""))
        )
        member_row = member_result.first()
        my_rsvp = "pending"
        my_responded = ""
        my_meal_plan = False
        if member_row:
            rsvp_result = await db.execute(
                select(EventRSVP).where(
                    and_(EventRSVP.event_id == event.id, EventRSVP.member_id == member_row[0])
                )
            )
            rsvp = rsvp_result.scalar_one_or_none()
            if rsvp:
                my_rsvp = rsvp.status
                my_meal_plan = bool(rsvp.meal_plan)
                if rsvp.responded_at:
                    local_responded = _to_cdt(rsvp.responded_at)
                    my_responded = local_responded.strftime("RSVP'd %b %d at %H%M %Z")

        from app.services.meals import meal_offer
        meal_price_txt, meal_menu_txt = await meal_offer(db, event)

    # Calculate days until event
    delta_days = (event.date_start.date() - _now_ct().date()).days

    # OPORD countdown
    opord_html = ""
    if event.opord_target_date and not event.opord_issued_at:
        opord_delta = event.opord_target_date - now
        if opord_delta.total_seconds() > 0:
            od = opord_delta.days
            oh = opord_delta.seconds // 3600
            opord_html = f"""
            <div style="text-align:right;">
                <div style="font-size:11px;color:#888;text-transform:uppercase;letter-spacing:0.05em;">OPORD Drops In</div>
                <div style="font-family:'Oswald',sans-serif;font-size:1.4rem;font-weight:700;color:#e0e0e0;">{od}d {oh}h</div>
            </div>"""
    elif event.opord_issued_at:
        opord_html = """
        <div style="text-align:right;">
            <span style="background:#2e7d32;color:#fff;padding:4px 10px;border-radius:4px;font-size:12px;font-weight:600;">📋 OPORD PUBLISHED</span>
        </div>"""

    # Stage label
    if event.fragord_issued_at:
        stage_label = "📝 FRAGORD ISSUED"
        stage_color = "#ef6c00"
    elif event.opord_issued_at:
        stage_label = "📋 OPERATIONS ORDER"
        stage_color = "#2e7d32"
    else:
        stage_label = "⚡ WARNING ORDER"
        stage_color = "#d4a537"

    # Event date range
    all_day = event.date_start.hour == 0 and event.date_start.minute == 0
    date_display = _format_range(event.date_start, event.date_end, all_day)

    # Category label
    cat_label = CATEGORY_LABELS().get(event.category, event.category)
    cat_icon = _get_icon(event.category)

    # RSVP buttons
    attending_cls = "background:#2e7d32;color:#fff;border-color:#2e7d32;" if my_rsvp == "attending" else ""
    declined_cls = "color:#e74c3c;border-color:#e74c3c;" if my_rsvp == "declined" else ""

    rsvp_buttons = ""
    if event.rsvp_enabled:
        rsvp_locked = bool(event.rsvp_deadline and now > event.rsvp_deadline)
        if rsvp_locked:
            rsvp_buttons = '<div style="font-size:12px;color:#ef5350;">🔒 RSVP closed</div>'
        else:
            meal_radios = ""
            if event.meal_planning_enabled:
                import html as _html
                meal_radios = f"""
                    <span style="font-size:12px;color:#888;margin-right:6px;">🍽️ Meal (${_html.escape(meal_price_txt)} — {_html.escape(meal_menu_txt)}):</span>
                    <label style="font-size:12px;color:#bbb;cursor:pointer;"><input type="radio" name="meal_plan" value="in" {'checked' if my_meal_plan else ''} style="accent-color:#4caf50;"> In</label>
                    <label style="font-size:12px;color:#bbb;cursor:pointer;margin-left:6px;"><input type="radio" name="meal_plan" value="out" {'checked' if my_rsvp == "attending" and not my_meal_plan else ''} style="accent-color:#888;"> Out</label>"""
            rsvp_buttons = f"""
            <div id="warno-rsvp" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <form onclick="event.stopPropagation();" hx-post="/api/events/{event.id}/rsvp" hx-swap="none" hx-on::after-request="htmx.ajax('GET','/api/events/warno-banner','#warno-banner-area')" style="display:inline;">
                    <input type="hidden" name="status" value="attending">{meal_radios}
                    <button type="submit" onclick="event.stopPropagation();" style="padding:6px 16px;border-radius:4px;font-weight:600;font-size:13px;cursor:pointer;border:2px solid #2e7d32;background:transparent;color:#2e7d32;{attending_cls}">
                        ✓ Attending
                    </button>
                </form>
                <form onclick="event.stopPropagation();" hx-post="/api/events/{event.id}/rsvp" hx-swap="none" hx-on::after-request="htmx.ajax('GET','/api/events/warno-banner','#warno-banner-area')" style="display:inline;">
                    <input type="hidden" name="status" value="declined">
                    <button type="submit" onclick="event.stopPropagation();" style="padding:6px 16px;border-radius:4px;font-weight:600;font-size:13px;cursor:pointer;border:2px solid #666;background:transparent;color:#888;{declined_cls}">
                        ✗ Decline
                    </button>
                </form>
                <span style="font-size:12px;color:#888;">{my_responded}</span>
            </div>"""

    return HTMLResponse(f"""
    <div onclick="location.href='/events/{event.id}'" style="text-decoration:none;color:inherit;display:block;">
    <div style="background:linear-gradient(135deg, rgba(15,52,96,0.9), rgba(26,26,46,0.95));border:2px solid {stage_color};border-radius:10px;padding:20px 24px;margin-bottom:24px;position:relative;overflow:hidden;cursor:pointer;transition:border-color 0.2s;" onmouseover="this.style.borderColor='#fff'" onmouseout="this.style.borderColor='{stage_color}'">
        <div style="position:absolute;top:0;left:0;right:0;height:3px;background:{stage_color};"></div>
        <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:12px;">
            <div>
                <span style="font-family:'Oswald',sans-serif;font-size:0.8rem;font-weight:700;letter-spacing:0.12em;color:{stage_color};text-transform:uppercase;">{stage_label}</span>
                <div style="font-family:'Oswald',sans-serif;font-size:1.5rem;font-weight:700;color:#fff;margin-top:4px;">
                    {event.title}
                    <span style="background:#2e7d32;color:#fff;font-size:12px;padding:2px 8px;border-radius:10px;margin-left:8px;font-family:'Inter',sans-serif;font-weight:600;">{delta_days}d</span>
                </div>
            </div>
            {opord_html}
        </div>
        <div style="display:flex;gap:24px;flex-wrap:wrap;margin-top:16px;">
            <div>
                <div style="font-size:11px;color:#888;text-transform:uppercase;letter-spacing:0.05em;">Category</div>
                <div style="font-size:14px;color:#e0e0e0;font-weight:500;">{cat_icon} {cat_label}</div>
            </div>
            <div>
                <div style="font-size:11px;color:#888;text-transform:uppercase;letter-spacing:0.05em;">Dates</div>
                <div style="font-size:14px;color:#e0e0e0;font-weight:500;">{date_display}</div>
            </div>
            <div>
                <div style="font-size:11px;color:#888;text-transform:uppercase;letter-spacing:0.05em;">Location</div>
                <div style="font-size:14px;color:#e0e0e0;font-weight:500;">{event.location or 'TBD'}</div>
            </div>
            <div>
                <div style="font-size:11px;color:#888;text-transform:uppercase;letter-spacing:0.05em;">WARNO Released</div>
                <div style="font-size:14px;color:#e0e0e0;font-weight:500;">{event.warno_issued_at.strftime('%b %d, %Y') if event.warno_issued_at else 'N/A'}</div>
            </div>
        </div>
        <div style="margin-top:16px;padding-top:12px;border-top:1px solid rgba(255,255,255,0.1);">
            {rsvp_buttons}
            <div style="font-size:13px;color:#aaa;margin-top:8px;">
                <strong style="color:#e0e0e0;">{attending}</strong> attending · {declined} declined · {pending} pending
            </div>
        </div>
    </div>
    </div>
    """)


# ─── WARNO Issue / Schedule Controls ────────────────────────────────────────

@router.post("/api/events/{event_id}/issue-warno", response_class=HTMLResponse)
@require_auth
@require_role("command", "s3", "admin")
async def issue_warno(request: Request, event_id: int):
    """Immediately issue a WARNO for an event."""
    now = datetime.utcnow()
    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        # _activate_warno atomically claims warno_issued_at (idempotent guard) so
        # a manual push can't double-send with the scheduled-WARNO banner auto-issuer.
        user = get_current_user(request)
        issuer = (user or {}).get("username") or "unknown"
        await _activate_warno(db, event, issued_by=issuer)
        await db.commit()

    return HTMLResponse(
        '<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        '⚡ WARNO issued. RSVP enabled, announcements posted, emails sent.</div>'
        '<script>setTimeout(()=>window.location.reload(),1500)</script>'
    )


@router.post("/api/events/{event_id}/schedule-warno", response_class=HTMLResponse)
@require_auth
@require_role("command", "s3", "admin")
async def schedule_warno(request: Request, event_id: int):
    """Set or update the WARNO scheduled issuance date."""
    form = await request.form()
    sched_date = form.get("warno_date", "").strip()
    sched_time = form.get("warno_time", "").strip()

    if not sched_date:
        return HTMLResponse(
            '<div style="padding:8px;background:#b71c1c;color:#fff;border-radius:6px;font-size:13px;">Date required.</div>'
        )

    try:
        scheduled = _parse_mil_datetime(sched_date, sched_time)
    except ValueError:
        return HTMLResponse(
            '<div style="padding:8px;background:#b71c1c;color:#fff;border-radius:6px;font-size:13px;">Invalid date/time.</div>'
        )

    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        event.warno_scheduled_at = scheduled
        event.updated_at = datetime.utcnow()
        await db.commit()

    return HTMLResponse(
        f'<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        f'📅 WARNO scheduled for {_fmt_ct_stored(scheduled).strftime("%d %b %Y · %H%M %Z")}.</div>'
        f'<script>setTimeout(()=>window.location.reload(),1500)</script>'
    )


@router.post("/api/events/{event_id}/issue-opord", response_class=HTMLResponse)
@require_auth
@require_role("command", "s3", "admin")
async def issue_opord(request: Request, event_id: int, background_tasks: BackgroundTasks):
    """Publish OPORD: set timestamp, email attending members, cross-post to Talk, portal notification."""
    now = datetime.utcnow()
    user = get_current_user(request)
    issuer = (user or {}).get("username") or "unknown"
    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)

        # Same idempotency guard as the AAR publish path (2026-09-16). This
        # route also emails attendees, cross-posts to Talk and writes a
        # notification per member, and it had no check either — so a
        # double-click here would double-email the unit exactly the way the
        # FTX AAR did. Issuing an OPORD is a one-shot action, so a repeat is
        # reported and ignored rather than downgraded to a save.
        if event.opord_issued_at is not None:
            return HTMLResponse(
                '<div style="padding:8px 12px;background:rgba(212,165,55,0.15);'
                'color:#d4a537;border-radius:6px;">ℹ️ OPORD was already issued for '
                'this event. Nothing was re-sent.</div>'
            )

        event.opord_issued_at = now
        event.opord_issued_by = issuer
        event.updated_at = now

        # Get attending members
        attending_result = await db.execute(
            select(Member).join(EventRSVP, EventRSVP.member_id == Member.id).where(
                and_(
                    EventRSVP.event_id == event_id,
                    EventRSVP.status == "attending",
                )
            )
        )
        attending_members = attending_result.scalars().all()

        # Format event date
        local_dt = _fmt_ct_stored(event.date_start)
        date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0") + f" @ {local_dt.strftime('%H%M')} {local_dt.strftime('%Z')}"

        # Build SMEAC HTML for email
        smeac_html = ""
        smeac_paras = [
            ("1. SITUATION", event.opord_situation),
            ("2. MISSION", event.opord_mission),
            ("3. EXECUTION", event.opord_execution),
            ("4. ADMIN & LOGISTICS", event.opord_admin_logistics),
            ("5. COMMAND & SIGNAL", event.opord_command_signal),
        ]
        for label, content in smeac_paras:
            if content:
                escaped = content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                smeac_html += f'<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">{label}</h3><p style="color:#333;font-size:14px;line-height:1.6;">{escaped}</p>'

        # Frequency info
        freq_html = ""
        if event.freq_convoy_primary or event.freq_fob_primary:
            freq_html = '<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">RADIO FREQUENCIES</h3><p style="font-size:14px;">'
            if event.freq_convoy_primary:
                freq_html += f'Convoy: <strong>{event.freq_convoy_primary}</strong>'
                if event.freq_convoy_alternate:
                    freq_html += f' / {event.freq_convoy_alternate}'
                freq_html += '<br>'
            if event.freq_fob_primary:
                freq_html += f'FOB: <strong>{event.freq_fob_primary}</strong>'
                if event.freq_fob_alternate:
                    freq_html += f' / {event.freq_fob_alternate}'
            freq_html += '</p>'

        # Rally info
        maps_html = _site_maps_html(event)
        rally_html = ""
        if event.rally_point:
            rally_html = f'<p style="font-size:14px;"><strong>Rally Point:</strong> {event.rally_point}'
            if event.rally_point_time:
                rally_html += f' @ {event.rally_point_time}'
            rally_html += '</p>'

        # Full event details (Quill HTML from the event description) — the "rest
        # of the FTX info" that isn't the 5-paragraph SMEAC.
        desc_html = event.description or ""

        html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #1a1a2e; line-height: 1.6; max-width: 650px; margin: 0 auto;">
<div style="background: #1a1a2e; padding: 20px; text-align: center;">
    <table style="margin: 0 auto;" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align: middle; padding-right: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/crest.png" alt="13th Legion" height="70">
        </td>
        <td style="vertical-align: middle; text-align: center;">
            <h1 style="color: #d4a537; margin: 0; font-size: 28px;">13TH LEGION</h1>
            <p style="color: #ccc; margin: 5px 0 0;">Texas State Militia — Dallas / Fort Worth</p>
        </td>
        <td style="vertical-align: middle; padding-left: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/tsm-seal.png" alt="TSM" height="70">
        </td>
    </tr></table>
</div>
<div style="padding: 20px;">
<h2 style="color: #2e7d32;">📋 OPERATIONS ORDER — {event.title}</h2>
<p><strong>Date:</strong> {date_str}<br>
<strong>Location:</strong> {event.location or 'TBD'}</p>
{desc_html}
{rally_html}
{freq_html}
{maps_html}
{smeac_html}
<p style="margin-top: 20px;"><strong>Full details on the Portal:</strong><br>
<a href="{PORTAL_BASE}/events/{event.id}" style="color: #6fa8dc;">{PORTAL_BASE}/events/{event.id}</a></p>
<p style="margin-top: 20px;">
    <em>Nunquam Non Paratus,</em><br>
    <strong>S3 — Operations & Training</strong><br>
    13th Legion, Texas State Militia
</p>
</div>
<div style="background: #1a1a2e; padding: 10px; text-align: center; font-size: 11px; color: #888;">
    13th Legion · Texas State Militia · DFW
</div>
</body></html>"""

        # Extract recipient emails before session closes (ORM objects detach in background)
        recipient_emails = [m.email for m in attending_members if m.email]
        email_count = len(recipient_emails)
        event_title = event.title
        event_id_val = event.id
        event_location = event.location or "TBD"

        # Cross-post to T1 · Announcements
        try:
            settings = get_settings()
            talk_msg = (
                f"📋 **OPORD PUBLISHED — {event_title}**\n\n"
                f"📅 {date_str}\n"
                f"\ud83d\udccd {event_location}\n"
            )
            if event.rally_point:
                talk_msg += f"\ud83c\udfc1 Rally: {event.rally_point}"
                if event.rally_point_time:
                    talk_msg += f" @ {event.rally_point_time}"
                talk_msg += "\n"
            talk_msg += _site_maps_text(event)
            talk_msg += f"\nFull OPORD on the Portal:\n🔗 {PORTAL_BASE}/events/{event_id_val}"
            async with httpx.AsyncClient(timeout=15) as client:
                await client.post(
                    f"{settings.nc_url}/ocs/v2.php/apps/spreed/api/v1/chat/{WARNO_TALK_ROOM()}",
                    headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                    auth=(NC_TALK_USER, NC_TALK_PASS),
                    data={"message": talk_msg},
                )
        except Exception:
            pass

        # Portal notification
        try:
            from app.routes.notifications import create_notification_for_all
            await create_notification_for_all(
                db, "event", f"📋 OPORD — {event_title}",
                body=f"{date_str} · Operations Order published",
                link=f"/events/{event_id}",
                icon="📋"
            )
        except Exception:
            pass

        await db.commit()

    # Background task: send emails over a single SMTP connection (shared service).
    _opord_subj = f"\U0001f4cb OPORD \u2014 {event_title}{_subject_date_suffix(event.date_start, event.date_end)}"

    def _send_opord_emails():
        from app.integrations import email as email_service
        sent, failed = email_service.send_bulk([
            email_service.EmailMessage(to=addr, subject=_opord_subj, html=html_body)
            for addr in recipient_emails
        ])
        import logging
        logging.getLogger(__name__).info(
            f"OPORD email blast complete: {sent} sent, {failed} failed — {event_title}")

    background_tasks.add_task(_send_opord_emails)

    return HTMLResponse(
        '<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        f'\U0001f4cb OPORD published. Emailing {email_count} attending member{"s" if email_count != 1 else ""} in background, posted to Announcements.</div>'
        '<script>setTimeout(()=>window.location.reload(),1500)</script>'
    )


def _frago_email_html(event, frago_number: int, subject: str, body: str, date_str: str) -> str:
    """13th Legion FRAGO email, matching the WARNO/OPORD house style."""
    def esc(s):
        return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    body_html = body
    rally_html = ""
    if event.rally_point:
        rally_html = f'<p style="font-size:14px;"><strong>Rally Point:</strong> {esc(event.rally_point)}'
        if event.rally_point_time:
            rally_html += f' @ {esc(event.rally_point_time)}'
        rally_html += '</p>'

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #1a1a2e; line-height: 1.6; max-width: 650px; margin: 0 auto;">
<div style="background: #1a1a2e; padding: 20px; text-align: center;">
    <table style="margin: 0 auto;" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align: middle; padding-right: 15px;">
            <img src="{WEBSITE_BASE}/assets/img/crest.png" alt="13th Legion" height="70">
        </td>
        <td style="vertical-align: middle; text-align: center;">
            <h1 style="color: #d4a537; margin: 0; font-size: 28px;">13TH LEGION</h1>
            <p style="color: #ccc; margin: 5px 0 0;">Texas State Militia — Dallas / Fort Worth</p>
        </td>
    </tr></table>
</div>
<div style="padding: 20px;">
    <div style="background:#ef6c00;color:#fff;padding:10px 16px;border-radius:6px;font-weight:700;font-size:18px;">
        📝 FRAGO {frago_number} — {esc(event.title)}
    </div>
    <p style="color:#666;margin:12px 0 0;"><strong>{esc(date_str)}</strong><br>
       📍 {esc(event.location or 'TBD')}</p>
    <h2 style="color:#d4a537;margin:20px 0 4px;font-size:16px;">{esc(subject)}</h2>
    <div style="background:#f5f5f5;border-left:4px solid #ef6c00;padding:12px 16px;border-radius:4px;">
        <div style="color:#333;font-size:14px;line-height:1.6;margin:0;">{body_html}</div>
    </div>
    {rally_html}
    <p style="font-size:14px;">This is a change to a previously issued order. All other
       instructions from the WARNO/OPORD remain in effect.</p>
    <p style="font-size:14px;">
        🔗 <a href="{PORTAL_BASE}/events/{event.id}">View the full event on the Portal</a>
    </p>
</div>
<div style="background: #1a1a2e; padding: 10px; text-align: center; font-size: 11px; color: #888;">
    13th Legion · Texas State Militia · DFW
</div>
</body></html>"""


@router.post("/api/events/{event_id}/issue-fragord", response_class=HTMLResponse)
@require_auth
@require_role("command", "s3", "admin")
async def issue_fragord(
    request: Request,
    event_id: int,
    background_tasks: BackgroundTasks,
    subject: str = Form(""),
    body: str = Form(""),
):
    """Issue a numbered FRAGO: persist it, then actually distribute it.

    FRAGOs are unlimited per event -- each call creates the next numbered order.
    The number is claimed under a row lock on the parent event so two concurrent
    issues cannot collide on the same number.

    This used to set `event.fragord_issued_at` and nothing else, which meant
    issuing a FRAGO told nobody anything. It now mirrors what WARNO/OPORD do:
    email the attending roster, cross-post to T1 · Announcements, and raise a
    portal notification -- and it reports what actually happened rather than
    unconditionally claiming success.
    """
    import logging
    _frago_log = logging.getLogger("events.frago")

    user = get_current_user(request)
    issuer = (user or {}).get("username") or "unknown"

    subject = (subject or "").strip()
    body = _clean_description(body or "")
    if not subject or not _html_to_plain_text(body):
        # The entire point of a FRAGO is communicating what changed. Refusing an
        # empty one is the fix for "I issued a FRAGO and it did absolutely nothing".
        return HTMLResponse(
            '<div style="padding:12px;background:#b71c1c;color:#fff;border-radius:6px;">'
            '⚠️ A FRAGO needs both a subject and a description of what changed. '
            'Nothing was issued and nobody was notified.</div>',
            status_code=400,
        )
    if len(subject) > 160:
        subject = subject[:157] + "..."

    now = datetime.utcnow()

    async with database.async_session() as db:
        # Lock the parent event row so the per-event FRAGO number is claimed exactly once.
        result = await db.execute(select(Event).where(Event.id == event_id).with_for_update())
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)

        max_num = (await db.execute(
            select(func.coalesce(func.max(EventFrago.number), 0)).where(EventFrago.event_id == event_id)
        )).scalar() or 0
        number = int(max_num) + 1

        frago = EventFrago(
            event_id=event_id,
            number=number,
            subject=subject,
            body=body,
            issued_by=issuer,
            issued_at=now,
        )
        db.add(frago)

        # Mirror onto the legacy column so the existing pipeline chip keeps working.
        event.fragord_issued_at = now
        event.updated_at = now
        await db.flush()
        frago_id = frago.id

        # Recipients: same set OPORD uses -- the people actually going.
        attending_result = await db.execute(
            select(Member).join(EventRSVP, EventRSVP.member_id == Member.id).where(
                and_(EventRSVP.event_id == event_id, EventRSVP.status == "attending")
            )
        )
        attending_members = attending_result.scalars().all()
        recipient_emails = [m.email for m in attending_members if m.email]
        email_count = len(recipient_emails)

        local_dt = _fmt_ct_stored(event.date_start)
        date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0") + f" @ {local_dt.strftime('%H%M')} {local_dt.strftime('%Z')}"
        event_title = event.title
        html_body = _frago_email_html(event, number, subject, body, date_str)
        subj_line = f"\U0001f4dd FRAGO {number} — {event_title}{_subject_date_suffix(event.date_start, event.date_end)}"

        # FRAGOs are attendee-only: no T1 - Announcements cross-post.
        talk_ok = False

        notified_ok = False
        try:
            from app.routes.notifications import create_notification
            for m in attending_members:
                await create_notification(
                    db, m.id, "event", f"\U0001f4dd FRAGO {number} — {event_title}",
                    body=subject,
                    link=f"/events/{event_id}",
                    icon="\U0001f4dd",
                )
            notified_ok = True
        except Exception as e:
            _frago_log.error("FRAGO %s/%s portal notification failed: %s", event_id, number, e, exc_info=True)

        frago.talk_posted = False
        frago.notified = notified_ok
        await db.commit()

    def _send_frago_emails():
        """Send over one SMTP connection, then record what actually happened."""
        import asyncio
        from app.integrations import email as email_service
        sent = failed = 0
        try:
            sent, failed = email_service.send_bulk([
                email_service.EmailMessage(to=addr, subject=subj_line, html=html_body)
                for addr in recipient_emails
            ])
        except Exception as e:
            failed = len(recipient_emails)
            _frago_log.error("FRAGO %s/%s email blast raised: %s", event_id, number, e, exc_info=True)
        _frago_log.info(
            "FRAGO %s email blast complete: %s sent, %s failed — %s",
            number, sent, failed, event_title,
        )

        async def _record():
            async with database.async_session() as db2:
                row = (await db2.execute(
                    select(EventFrago).where(EventFrago.id == frago_id)
                )).scalar_one_or_none()
                if row:
                    row.email_count = sent
                    row.email_failed = failed
                    await db2.commit()
        try:
            asyncio.run(_record())
        except Exception as e:
            _frago_log.error("FRAGO %s/%s could not record email result: %s", event_id, number, e)

    if recipient_emails:
        background_tasks.add_task(_send_frago_emails)

    # Report what actually happened, not a blanket success.
    bits = []
    if email_count:
        bits.append(f'emailing {email_count} attending member{"s" if email_count != 1 else ""}')
    else:
        bits.append('no attending members with an email on file — <strong>no email sent</strong>')
    bits.append('portal notification sent' if notified_ok else '<strong>portal notification FAILED</strong>')
    all_ok = bool(email_count) and notified_ok
    bg = "#1b5e20" if all_ok else "#e65100"

    return HTMLResponse(
        f'<div style="padding:12px;background:{bg};color:#fff;border-radius:6px;">'
        f'📝 FRAGO {number} issued — {"; ".join(bits)}.</div>'
        '<script>setTimeout(()=>window.location.reload(),2500)</script>'
    )


# ─── PP-074a: Post-FTX Attendance Confirmation ──────────────────────────────

@router.post("/api/events/{event_id}/attendance/{rsvp_id}", response_class=HTMLResponse)
@require_role("command", "s3", "s1", "admin")
async def toggle_attendance(request: Request, event_id: int, rsvp_id: int):
    """Toggle official attendance. Present = attended OR ops check-in.

    Unchecking clears both flags so Finalize cannot copy the check-in back.
    Checking a no-show sets attended only (they never scanned).
    """
    async with database.async_session() as db:
        result = await db.execute(
            select(EventRSVP).where(
                and_(EventRSVP.id == rsvp_id, EventRSVP.event_id == event_id)
            )
        )
        rsvp = result.scalar_one_or_none()
        if not rsvp:
            return HTMLResponse("RSVP not found", status_code=404)

        ev_result = await db.execute(select(Event).where(Event.id == event_id))
        event = ev_result.scalar_one_or_none()
        if event and event.finalized_at:
            return HTMLResponse(
                '<div style="color:#ef5350;font-size:13px;">🔒 Event is finalized — attendance locked.</div>'
            )

        if attendance_svc.is_present(rsvp):
            await attendance_svc.revoke_rsvp_attendance(db, event, rsvp)
        else:
            rsvp.attended = True
            if rsvp.no_show:
                rsvp.no_show = False
            rsvp.updated_at = datetime.utcnow()
        await db.commit()

        return await _attendance_roster_response(request, db, event_id)


@router.post("/api/events/{event_id}/no-show/{rsvp_id}", response_class=HTMLResponse)
@require_role("command", "s3", "s1", "admin")
async def toggle_no_show(request: Request, event_id: int, rsvp_id: int):
    """Toggle the explicit no-show flag on a member's RSVP.

    Marking no-show clears check-in + attendance (they never showed); clearing
    it just removes the flag (they revert to 'expected, not confirmed').
    """
    async with database.async_session() as db:
        result = await db.execute(
            select(EventRSVP).where(
                and_(EventRSVP.id == rsvp_id, EventRSVP.event_id == event_id)
            )
        )
        rsvp = result.scalar_one_or_none()
        if not rsvp:
            return HTMLResponse("RSVP not found", status_code=404)

        ev_result = await db.execute(select(Event).where(Event.id == event_id))
        event = ev_result.scalar_one_or_none()
        if event and event.finalized_at:
            return HTMLResponse(
                '<div style="color:#ef5350;font-size:13px;">🔒 Event is finalized — attendance locked.</div>'
            )

        if attendance_svc.is_no_show(rsvp):
            await attendance_svc.clear_no_show(rsvp)
        else:
            await attendance_svc.mark_no_show(db, event, rsvp)
        await db.commit()

        return await _attendance_roster_response(request, db, event_id)


@router.post("/api/events/{event_id}/walk-in", response_class=HTMLResponse)
@require_role("command", "s3", "s1", "admin")
async def add_walk_in(request: Request, event_id: int):
    """Add a walk-in member to the event roster."""
    form = await request.form()
    member_id = form.get("member_id")
    if not member_id:
        return HTMLResponse("No member selected", status_code=400)

    async with database.async_session() as db:
        # Check event exists and is not finalized
        ev_result = await db.execute(select(Event).where(Event.id == event_id))
        event = ev_result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        if event.finalized_at:
            return HTMLResponse(
                '<div style="color:#ef5350;font-size:13px;">🔒 Event is finalized.</div>'
            )

        # Check not already on roster
        existing = await db.execute(
            select(EventRSVP).where(
                and_(EventRSVP.event_id == event_id, EventRSVP.member_id == int(member_id))
            )
        )
        if existing.scalar_one_or_none():
            return HTMLResponse(
                '<div style="color:#f39c12;font-size:13px;">Already on roster.</div>'
            )

        rsvp = EventRSVP(
            event_id=event_id,
            member_id=int(member_id),
            status="attending",
            attended=True,
            responded_at=datetime.utcnow(),
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(rsvp)
        await db.flush()

        # Get member name
        m_result = await db.execute(select(Member).where(Member.id == int(member_id)))
        member = m_result.scalar_one_or_none()
        name = member.display_name if member else f"Member #{member_id}"
        rsvp_id = rsvp.id

        await db.commit()

    return HTMLResponse(f"""
    <div style="color:#27ae60;font-size:13px;margin-bottom:8px;">✅ {name} added as walk-in</div>
    <div id="att-row-{rsvp_id}" style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid rgba(255,255,255,0.06);">
        <button hx-post="/api/events/{event_id}/attendance/{rsvp_id}"
                hx-target="#att-row-{rsvp_id}" hx-swap="outerHTML"
                style="background:none;border:none;font-size:20px;cursor:pointer;color:#27ae60;padding:0;line-height:1;">☑</button>
        <span style="color:#e0e0e0;font-size:14px;">{name}</span>
    </div>
    <script>setTimeout(()=>window.location.reload(),1500)</script>""")


# ─── PP-074a: Attendance Roster Partial ──────────────────────────────────────

async def _attendance_roster_response(request: Request, db, event_id: int):
    """Render the confirmation checklist, seeded from ops-console check-in."""
    ev_result = await db.execute(select(Event).where(Event.id == event_id))
    event = ev_result.scalar_one_or_none()
    if not event:
        return HTMLResponse("Event not found", status_code=404)

    roster_result = await db.execute(
        select(EventRSVP, Member).join(Member, EventRSVP.member_id == Member.id).where(
            EventRSVP.event_id == event_id
        ).order_by(Member.last_name)
    )
    roster_rows = roster_result.all()

    present, no_shows, expected, other = [], [], [], []
    for rsvp, member in roster_rows:
        if attendance_svc.is_present(rsvp):
            present.append((rsvp, member))
        elif attendance_svc.is_no_show(rsvp):
            no_shows.append((rsvp, member))
        elif rsvp.status == "attending":
            expected.append((rsvp, member))
        else:
            other.append((rsvp, member))

    rostered_ids = {r.member_id for r, _ in roster_rows}
    available_result = await db.execute(
        select(Member).where(
            and_(
                Member.status.in_(["active", "recruit"]),
                ~Member.id.in_(rostered_ids) if rostered_ids else True,
            )
        ).order_by(Member.last_name)
    )
    available = available_result.scalars().all()

    return templates.TemplateResponse("partials/attendance_roster.html", {
        "request": request,
        "event": event,
        "present": present,
        "no_shows": no_shows,
        "expected": expected,
        "other": other,
        "available": available,
    })


@router.get("/api/events/{event_id}/attendance-roster", response_class=HTMLResponse)
@require_role("command", "s3", "s1", "admin")
async def attendance_roster(request: Request, event_id: int):
    """Return the attendance confirmation checklist partial."""
    async with database.async_session() as db:
        return await _attendance_roster_response(request, db, event_id)


# ─── PP-074b: Event Finalization ─────────────────────────────────────────────

@router.post("/api/events/{event_id}/finalize", response_class=HTMLResponse)
@require_role("command", "s3", "s1", "admin")
async def finalize_event(request: Request, event_id: int):
    """Finalize event — set complete, record finalization, auto-credit TRADOC."""
    user = request.session.get("user", {})
    user_roles = set(user.get("roles", []))

    if not (user_roles & {"command", "s3", "s1", "admin"}):
        return HTMLResponse(
            '<div style="color:#ef5350;font-size:13px;">❌ Only Command, S3, or S1 can finalize events.</div>'
        )

    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        if event.finalized_at:
            return HTMLResponse(
                '<div style="color:#f39c12;font-size:13px;">Already finalized.</div>'
            )

        now = datetime.utcnow()
        username = user.get("username", "unknown")

        # Set finalization
        event.status = "complete"
        event.finalized_at = now
        event.finalized_by = username
        event.updated_at = now

        # PP-074d: Auto-mark checked-in members as attended
        checkin_result = await db.execute(
            select(EventRSVP).where(
                and_(
                    EventRSVP.event_id == event_id,
                    EventRSVP.checked_in == True,
                    EventRSVP.attended == False,
                )
            )
        )
        checked_in_rsvps = checkin_result.scalars().all()
        for rsvp in checked_in_rsvps:
            rsvp.attended = True
            rsvp.updated_at = now

        # PP-074c: Auto-credit TRADOC
        # FTX/MCFTX always auto-credit (Block 0 + any selected blocks).
        # online_training events auto-credit ONLY when they carry an explicit
        # block_list (e.g. the New Member Orientation series tagged with the
        # In-Processing block) — this lets RSVP+finalize credit NMO without
        # crediting the general Tuesday-night training series (no blocks). PP-290.
        credit_summary = ""
        if event.category in ("ftx", "mcftx"):
            credit_summary = await _auto_credit_tradoc(db, event)
        elif event.category == "online_training" and event.block_list:
            credit_summary = await _auto_credit_tradoc(db, event)

        # Auto-award Mission Leader ribbon to each vexillation commander
        # (praepositus) on FTX/MCFTX finalization.
        ml_summary = ""
        if event.category in ("ftx", "mcftx"):
            ml_summary = await _auto_award_mission_leader(db, event)

        # Auto-award Volunteer Service ribbon to confirmed attendees when a
        # volunteering event is finalized (PP-424).
        vol_summary = ""
        if event.category == "volunteering":
            vol_summary = await _auto_award_volunteer_service(db, event)

        await db.commit()

    summary_bits = [s for s in (credit_summary, ml_summary, vol_summary) if s]
    summary = " " + " ".join(summary_bits) if summary_bits else ""
    return HTMLResponse(
        f'<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
        f'✅ Event finalized by {username}.'
        f'{summary}'
        f'</div>'
        f'<script>setTimeout(()=>window.location.reload(),1500)</script>'
    )


# ─── Unfinalize Event (Command/S1 only) ─────────────────────────────────────

@router.post("/api/events/{event_id}/unfinalize", response_class=HTMLResponse)
@require_role("command", "s1", "admin")
async def unfinalize_event(request: Request, event_id: int):
    """Reopen a finalized event so attendance can be edited. Command/S1 only."""
    user = request.session.get("user", {})
    user_roles = set(user.get("roles", []))

    if not (user_roles & {"command", "s1", "admin"}):
        return HTMLResponse(
            '<div style="color:#ef5350;font-size:13px;">❌ Only Command or S1 can reopen finalized events.</div>'
        )

    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)
        if not event.finalized_at:
            return HTMLResponse(
                '<div style="color:#f39c12;font-size:13px;">Event is not finalized.</div>'
            )

        username = user.get("username", "unknown")

        # Clear finalization. Also pull back the Mission Leader grants this
        # finalize wrote, or the next finalize treats the same stint as a new one.
        if event.category in ("ftx", "mcftx"):
            await _reverse_mission_leader(db, event)
        if event.category == "volunteering":
            await _reverse_volunteer_service(db, event)

        event.finalized_at = None
        event.finalized_by = None
        event.status = "active"
        event.updated_at = datetime.utcnow()

        await db.commit()

    return HTMLResponse(
        f'<div style="padding:12px;background:#e65100;color:#fff;border-radius:6px;">'
        f'🔓 Event reopened by {username}. Attendance roster is now editable.'
        f'</div>'
        f'<script>setTimeout(()=>window.location.reload(),1500)</script>'
    )


# ─── PP-074c / PP-225: Auto-Credit TRADOC on Finalization ───────────────────
# Block→subject mapping is now sourced from the TRADOC table (TradocItem),
# which is the single source of truth (managed at /training/tradoc). We always
# credit the field-standing-tasks block items plus every block selected on the event.
# Only NON-archived, NON-optional (required) subjects are auto-credited; the
# optional/advanced subjects (e.g. Advanced/Expert Land Nav) require a manual
# sign-off.


async def _items_for_blocks(db, block_numbers, include_block0=True) -> list[int]:
    """Return required (non-optional, non-archived) TradocItem IDs for the
    given block numbers, sourced live from the TRADOC table.

    The field-standing-tasks block (FOB Setup, Guard Duty, Stand-To) is
    included by default for field events, but callers can opt out
    (include_block0=False) for non-field events like New Member Orientation
    where crediting field tasks would be incorrect. PP-290."""
    wanted = {FIELD_TASKS_BLOCK} if include_block0 else set()
    for b in (block_numbers or []):
        wanted.add(int(b))
    if not wanted:
        return []
    rows = await db.execute(
        select(TradocItem.id).where(
            and_(
                TradocItem.block.in_(list(wanted)),
                TradocItem.archived == False,
                TradocItem.optional == False,
            )
        )
    )
    return [r[0] for r in rows.all()]


async def _auto_credit_tradoc(db, event: Event) -> str:
    """Auto-credit TRADOC items for all attendees. Returns summary string."""
    # Determine items to credit — DB-driven across ALL selected blocks.
    # The field-standing-tasks block is only credited for actual field
    # events (ftx/mcftx); non-field events like NMO credit only their own
    # selected block(s). PP-290.
    is_field = event.category in ("ftx", "mcftx")
    items_to_credit = await _items_for_blocks(
        db, event.block_list, include_block0=is_field
    )

    # Get attendees
    attendees_result = await db.execute(
        select(EventRSVP.member_id).where(
            and_(EventRSVP.event_id == event.id, EventRSVP.attended == True)
        )
    )
    attendee_ids = [r[0] for r in attendees_result.all()]

    if not attendee_ids:
        return "No attendees to credit."

    # Get existing tradoc records for these members+items
    existing_result = await db.execute(
        select(MemberTradoc.member_id, MemberTradoc.item_id).where(
            and_(
                MemberTradoc.member_id.in_(attendee_ids),
                MemberTradoc.item_id.in_(items_to_credit),
            )
        )
    )
    existing = {(r[0], r[1]) for r in existing_result.all()}

    credited = 0
    members_credited = set()
    ftx_date = event.date_start.date() if hasattr(event.date_start, 'date') else event.date_start

    for mid in attendee_ids:
        for item_id in items_to_credit:
            if (mid, item_id) in existing:
                continue
            db.add(MemberTradoc(
                member_id=mid,
                item_id=item_id,
                signed_off_by="auto",
                ftx_date=ftx_date,
                notes=f"Auto-credited: {event.title}",
            ))
            credited += 1
            members_credited.add(mid)

    # Update ftx_count and last_ftx for attendees. Compute counts + last-dates
    # for ALL attendees in two grouped queries instead of 3-4 queries per
    # attendee (was ~160 round-trips for a 40-person FTX; the old loop also
    # ran a dead, discarded select(Member) per member).
    counts = dict((await db.execute(
        select(EventRSVP.member_id, func.count(EventRSVP.id))
        .join(Event)
        .where(
            and_(
                EventRSVP.member_id.in_(attendee_ids),
                EventRSVP.attended == True,
                Event.category.in_(["ftx", "mcftx"]),
            )
        )
        .group_by(EventRSVP.member_id)
    )).all())

    lasts = dict((await db.execute(
        select(EventRSVP.member_id, func.max(Event.date_start))
        .join(Event)
        .where(
            and_(
                EventRSVP.member_id.in_(attendee_ids),
                EventRSVP.attended == True,
                Event.category.in_(["ftx", "mcftx"]),
            )
        )
        .group_by(EventRSVP.member_id)
    )).all())

    now = datetime.utcnow()
    for mid in attendee_ids:
        cnt = counts.get(mid, 0) or 0
        last_dt = lasts.get(mid)
        last_date = last_dt.date() if last_dt and hasattr(last_dt, 'date') else last_dt
        await db.execute(
            update(Member).where(Member.id == mid).values(
                ftx_count=cnt,
                last_ftx=last_date,
                last_contact=now,
                updated_at=now,
            )
        )

    return f"Credited {credited} items across {len(members_credited)} members."


async def _auto_award_mission_leader(db, event: Event) -> str:
    """Auto-award the Mission Leader ribbon to each vexillation commander
    (praepositus) when an FTX/MCFTX is finalized.

    One ribbon per commander, with a +1 device per additional stint (the
    mission_leader catalog row has device_increment=3, max_devices=0 = unlimited).
    """
    vex_result = await db.execute(
        select(EventVexillation.commander_id).where(
            and_(
                EventVexillation.event_id == event.id,
                EventVexillation.commander_id.isnot(None),
            )
        )
    )
    commander_ids = [r[0] for r in vex_result.all()]
    if not commander_ids:
        return "No vexillation commanders to award."

    # De-dupe (a member can't command two vexillations in one event, but be safe).
    commander_ids = list(dict.fromkeys(commander_ids))

    awarded = 0
    already = 0
    now = datetime.utcnow()
    for cid in commander_ids:
        grant = (await db.execute(
            select(MissionLeaderGrant).where(
                and_(
                    MissionLeaderGrant.event_id == event.id,
                    MissionLeaderGrant.member_id == cid,
                )
            )
        )).scalar_one_or_none()
        if grant:
            already += 1
            continue
        existing = (await db.execute(
            select(MemberRibbon).where(
                and_(
                    MemberRibbon.member_id == cid,
                    MemberRibbon.ribbon_code == "mission_leader",
                )
            )
        )).scalar_one_or_none()
        cite = f"Vexillation commander — {event.title}"
        if existing:
            # Additional mission led -> increment device count. Leave awarded_at
            # and the earlier citation alone so a later stint does not erase them.
            existing.device_count = (existing.device_count or 0) + 1
            ribbon = existing
            index = existing.device_count
        else:
            ribbon = MemberRibbon(
                member_id=cid,
                ribbon_code="mission_leader",
                device_count=0,
                awarded_at=now,
                awarded_by="auto",
                reason=cite,
                source="auto",
            )
            db.add(ribbon)
            index = 0
        from app.services.ribbon_citations import record_citation
        await record_citation(db, ribbon, index, cite, "auto", now)
        db.add(MissionLeaderGrant(event_id=event.id, member_id=cid))
        awarded += 1

    if awarded == 0 and already:
        return f"Mission Leader already recorded for {already} commander{'s' if already != 1 else ''}."
    return f"Auto-awarded Mission Leader to {awarded} commander{'s' if awarded != 1 else ''}."


async def _reverse_mission_leader(db, event: Event) -> None:
    """Undo Mission Leader grants this event wrote, and nothing else.

    A ribbon that was only the base auto-award (device_count 0, source auto,
    no grants left) is deleted. Anything else — a later stint, or a manual
    grant we incremented — loses exactly one device.
    """
    grants = (await db.execute(
        select(MissionLeaderGrant).where(MissionLeaderGrant.event_id == event.id)
    )).scalars().all()
    for grant in grants:
        ribbon = (await db.execute(
            select(MemberRibbon).where(
                and_(
                    MemberRibbon.member_id == grant.member_id,
                    MemberRibbon.ribbon_code == "mission_leader",
                )
            )
        )).scalar_one_or_none()
        await db.delete(grant)
        await db.flush()
        if ribbon is None:
            continue
        remaining = (await db.execute(
            select(func.count(MissionLeaderGrant.id)).where(
                MissionLeaderGrant.member_id == grant.member_id
            )
        )).scalar_one()
        if remaining == 0 and ribbon.source == "auto" and (ribbon.device_count or 0) == 0:
            await db.delete(ribbon)
        else:
            from app.models.ribbons import RibbonCitation
            dropped = (await db.execute(
                select(RibbonCitation).where(
                    RibbonCitation.member_ribbon_id == ribbon.id,
                    RibbonCitation.award_index == (ribbon.device_count or 0),
                )
            )).scalar_one_or_none()
            if dropped:
                await db.delete(dropped)
            ribbon.device_count = max(0, (ribbon.device_count or 0) - 1)


async def _auto_award_volunteer_service(db, event: Event) -> str:
    """Auto-award the Volunteer Service ribbon to every confirmed attendee
    when a volunteering event is finalized (PP-424).

    One ribbon per member, +1 device per additional volunteer event (the
    volunteer catalog row has device_increment=5, max_devices=0 = unlimited).
    Guests are excluded automatically — only member RSVPs carry a member_id.
    """
    rsvp_result = await db.execute(
        select(EventRSVP.member_id).where(
            and_(EventRSVP.event_id == event.id, EventRSVP.attended == True)
        )
    )
    attendee_ids = [r[0] for r in rsvp_result.all()]

    now = datetime.utcnow()
    awarded = 0
    already = 0
    for mid in attendee_ids:
        grant = (await db.execute(
            select(VolunteerServiceGrant).where(
                and_(
                    VolunteerServiceGrant.event_id == event.id,
                    VolunteerServiceGrant.member_id == mid,
                )
            )
        )).scalar_one_or_none()
        if grant:
            already += 1
            continue
        existing = (await db.execute(
            select(MemberRibbon).where(
                and_(
                    MemberRibbon.member_id == mid,
                    MemberRibbon.ribbon_code == "volunteer",
                )
            )
        )).scalar_one_or_none()
        cite = f"Volunteer event — {event.title}"
        if existing:
            # Additional volunteer event -> increment device count. Leave
            # awarded_at and the earlier citation alone.
            existing.device_count = (existing.device_count or 0) + 1
            ribbon = existing
            index = existing.device_count
        else:
            ribbon = MemberRibbon(
                member_id=mid,
                ribbon_code="volunteer",
                device_count=0,
                awarded_at=now,
                awarded_by="auto",
                reason=cite,
                source="auto",
            )
            db.add(ribbon)
            index = 0
        from app.services.ribbon_citations import record_citation
        await record_citation(db, ribbon, index, cite, "auto", now)
        db.add(VolunteerServiceGrant(event_id=event.id, member_id=mid))
        awarded += 1

    if already and not awarded:
        return f"Volunteer Service already awarded to {already} member{'s' if already != 1 else ''}."
    if not awarded:
        return "No confirmed attendees to award."
    base = f"Auto-awarded Volunteer Service to {awarded} member{'s' if awarded != 1 else ''}."
    if already:
        base += f" Skipped {already} already granted."
    return base


async def _reverse_volunteer_service(db, event: Event) -> None:
    """Undo Volunteer Service grants this event wrote, and nothing else.

    A ribbon that was only the base auto-award (device_count 0, source auto,
    no grants left) is deleted. Anything else — a later event, or a manual
    grant we incremented — loses exactly one device.
    """
    grants = (await db.execute(
        select(VolunteerServiceGrant).where(VolunteerServiceGrant.event_id == event.id)
    )).scalars().all()
    for grant in grants:
        ribbon = (await db.execute(
            select(MemberRibbon).where(
                and_(
                    MemberRibbon.member_id == grant.member_id,
                    MemberRibbon.ribbon_code == "volunteer",
                )
            )
        )).scalar_one_or_none()
        await db.delete(grant)
        await db.flush()
        if ribbon is None:
            continue
        remaining = (await db.execute(
            select(func.count(VolunteerServiceGrant.id)).where(
                VolunteerServiceGrant.member_id == grant.member_id
            )
        )).scalar_one()
        if remaining == 0 and ribbon.source == "auto" and (ribbon.device_count or 0) == 0:
            await db.delete(ribbon)
        else:
            from app.models.ribbons import RibbonCitation
            dropped = (await db.execute(
                select(RibbonCitation).where(
                    RibbonCitation.member_ribbon_id == ribbon.id,
                    RibbonCitation.award_index == (ribbon.device_count or 0),
                )
            )).scalar_one_or_none()
            if dropped:
                await db.delete(dropped)
            ribbon.device_count = max(0, (ribbon.device_count or 0) - 1)


# ─── After Action Review (PP-125) ────────────────────────────────────────────

@router.post("/api/events/{event_id}/aar", response_class=HTMLResponse)
@require_role("command", "leader", "s3", "admin")
async def save_aar(request: Request, event_id: int):
    """Save or publish the After Action Review for a finalized FTX."""

    user = get_current_user(request)
    username = user.get("username", "unknown")
    form = await request.form()
    action = form.get("action", "save")

    commander_intent = (form.get("commander_intent") or "").strip()
    mission_summary = (form.get("mission_summary") or "").strip()

    async with database.async_session() as db:
        event = await db.get(Event, event_id)
        if not event or not event.finalized_at:
            return HTMLResponse('<div style="color:#ef5350;font-size:13px;">❌ Event must be finalized before AAR.</div>')

        # Idempotency guard (2026-09-16). Publishing twice re-ran the ENTIRE
        # fan-out in _aar_bg(): an email to every active member and recruit, a
        # Talk cross-post, and one notification per member. There was no check
        # that aar_published_at was already set, so a double-submit duplicated
        # everything. SGT Deaton's FTX AAR fired twice ~6s apart: 125 members
        # each got two emails and two notifications, and T1 Announcements got
        # two identical posts (comments 50213/50214).
        #
        # A repeat publish now saves the edits and skips the fan-out, rather
        # than erroring — editing an already-published AAR is legitimate, but
        # re-notifying the whole unit for it is not.
        republished = action == "publish" and event.aar_published_at is not None
        if republished:
            action = "save"

        # Save narrative fields
        event.aar_commander_intent = commander_intent or None
        event.aar_mission_summary = mission_summary or None
        event.updated_at = datetime.utcnow()

        # Delete existing AAR items and re-create from form
        await db.execute(
            EventAARItem.__table__.delete().where(EventAARItem.event_id == event_id)
        )

        for cat in ("right", "wrong", "improve"):
            for i in range(1, 6):
                text = (form.get(f"{cat}_{i}") or "").strip()
                if text:
                    db.add(EventAARItem(
                        event_id=event_id,
                        category=cat,
                        ordinal=i,
                        text=text,
                        created_by=username,
                    ))

        if action == "publish":
            now = datetime.utcnow()
            event.aar_published_at = now
            event.aar_published_by = username

            # Snapshot data for background tasks before commit.
            # AAR emails go to ALL active members (patched + recruits), not just FTX
            # attendees — same recipient model as WARNO (fixes the recruit-exclusion bug).
            recipients_result = await db.execute(
                select(Member).where(
                    Member.status.in_(["active", "recruit"])
                )
            )
            _attending_emails = [(m.email, m.first_name, m.last_name) for m in recipients_result.scalars().all() if m.email]

            aar_result = await db.execute(
                select(EventAARItem).where(EventAARItem.event_id == event_id).order_by(EventAARItem.ordinal)
            )
            _aar_snapshot = [(it.category, it.ordinal, it.text) for it in aar_result.scalars().all()]
            _evt_title = event.title
            _evt_location = event.location or 'TBD'
            _evt_eid = event.id
            local_dt = _fmt_ct_stored(event.date_start)
            _date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0")

        await db.commit()

    if action == "publish":
        import asyncio
        _ci = commander_intent
        _ms = mission_summary

        async def _aar_bg():
            """Background: email, Talk cross-post, notification."""
            _items_html = ""
            for cat, label, color in [("right", "WHAT WENT RIGHT", "#4caf50"), ("wrong", "WHAT WENT WRONG", "#ef5350"), ("improve", "AREAS FOR IMPROVEMENT", "#42a5f5")]:
                ci = [(o, t) for c, o, t in _aar_snapshot if c == cat]
                if ci:
                    _items_html += f'<h3 style="color:{color};margin:16px 0 6px;font-size:14px;">{label}</h3><ol style="margin:0;padding-left:20px;">'
                    for _, txt in sorted(ci):
                        esc = txt.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                        _items_html += f'<li style="color:#333;font-size:14px;line-height:1.6;margin-bottom:4px;">{esc}</li>'
                    _items_html += '</ol>'
            _intent_html = ""
            if _ci:
                esc = _ci.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                _intent_html = f'<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">COMMANDER\'S INTENT</h3><p style="color:#333;font-size:14px;line-height:1.6;">{esc}</p>'
            _summary_html = ""
            if _ms:
                esc = _ms.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                _summary_html = f'<h3 style="color:#d4a537;margin:16px 0 4px;font-size:14px;">WHAT ACTUALLY HAPPENED</h3><p style="color:#333;font-size:14px;line-height:1.6;">{esc}</p>'
            html_body = f'<!DOCTYPE html><html><head><meta charset="utf-8"></head><body style="font-family:Arial,sans-serif;font-size:14px;color:#1a1a2e;line-height:1.6;max-width:650px;margin:0 auto;"><div style="background:#1a1a2e;padding:20px;text-align:center;"><table style="margin:0 auto;" cellpadding="0" cellspacing="0"><tr><td style="vertical-align:middle;padding-right:15px;"><img src="{WEBSITE_BASE}/assets/img/crest.png" alt="13th Legion" height="70"></td><td style="vertical-align:middle;text-align:center;"><h1 style="color:#d4a537;margin:0;font-size:28px;">13TH LEGION</h1><p style="color:#ccc;margin:5px 0 0;">Texas State Militia \u2014 Dallas / Fort Worth</p></td><td style="vertical-align:middle;padding-left:15px;"><img src="{WEBSITE_BASE}/assets/img/tsm-seal.png" alt="TSM" height="70"></td></tr></table></div><div style="padding:20px;"><h2 style="color:#1a1a2e;">\U0001f4cb AFTER ACTION REVIEW \u2014 {_evt_title}</h2><p><strong>Date:</strong> {_date_str}<br><strong>Location:</strong> {_evt_location}</p>{_intent_html}{_summary_html}{_items_html}<p style="margin-top:20px;"><strong>Full details on the Portal:</strong><br><a href="{PORTAL_BASE}/events/{_evt_eid}" style="color:#6fa8dc;">{PORTAL_BASE}/events/{_evt_eid}</a></p><p style="margin-top:20px;"><em>Nunquam Non Paratus,</em><br><strong>S3 \u2014 Operations & Training</strong><br>13th Legion, Texas State Militia</p></div><div style="background:#1a1a2e;padding:10px;text-align:center;font-size:11px;color:#888;">13th Legion \u00b7 Texas State Militia \u00b7 DFW</div></body></html>'
            from app.integrations import email as _email_service
            _aar_subj = f"\U0001f4cb AAR \u2014 {_evt_title}{_subject_date_suffix(event.date_start, event.date_end)}"
            # The bulk SMTP send is blocking; run it in a worker thread so the
            # event loop (and every other request) is not frozen for the ~125
            # recipients. The OPORD/WARNO paths get this for free via
            # background_tasks.add_task(sync_fn); the AAR path runs on the loop
            # via ensure_future, so offload explicitly (2026-10-13 freeze).
            await asyncio.to_thread(
                _email_service.send_bulk,
                [
                    _email_service.EmailMessage(to=email, subject=_aar_subj, html=html_body)
                    for email, _, _ in _attending_emails if email
                ],
            )
            try:
                settings = get_settings()
                talk_msg = f"\U0001f4cb **AFTER ACTION REVIEW \u2014 {_evt_title}**\n\n\U0001f4c5 {_date_str}\n"
                if _ci:
                    talk_msg += f"\n**Commander's Intent:** {_ci[:200]}{'...' if len(_ci) > 200 else ''}\n"
                rc = len([1 for c, _, _ in _aar_snapshot if c == 'right'])
                wc = len([1 for c, _, _ in _aar_snapshot if c == 'wrong'])
                ic = len([1 for c, _, _ in _aar_snapshot if c == 'improve'])
                if rc: talk_msg += f"\n\u2705 **What Went Right:** {rc} items"
                if wc: talk_msg += f"\n\u274c **What Went Wrong:** {wc} items"
                if ic: talk_msg += f"\n\U0001f527 **Improve:** {ic} items"
                talk_msg += f"\n\nFull AAR on the Portal:\n\U0001f517 {PORTAL_BASE}/events/{_evt_eid}"
                async with httpx.AsyncClient(timeout=15) as client:
                    await client.post(
                        f"{settings.nc_url}/ocs/v2.php/apps/spreed/api/v1/chat/{WARNO_TALK_ROOM()}",
                        headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                        auth=(NC_TALK_USER, NC_TALK_PASS),
                        data={"message": talk_msg},
                    )
            except Exception:
                pass
            try:
                from app.routes.notifications import create_notification_for_all
                async with database.async_session() as ndb:
                    await create_notification_for_all(
                        ndb, "event", f"\U0001f4cb AAR \u2014 {_evt_title}",
                        body=f"{_date_str} \u00b7 After Action Review published",
                        link=f"/events/{_evt_eid}",
                        icon="\U0001f4cb"
                    )
            except Exception:
                pass

        asyncio.ensure_future(_aar_bg())

        return HTMLResponse(
            '<div style="padding:12px;background:#1b5e20;color:#fff;border-radius:6px;">'
            '\U0001f4cb AAR published. Emails sending in background.</div>'
            '<script>setTimeout(()=>window.location.reload(),1500)</script>'
        )
    elif republished:
        return HTMLResponse(
            '<div style="padding:8px 12px;background:rgba(212,165,55,0.15);color:#d4a537;border-radius:6px;">'
            '💾 Changes saved. This AAR was already published — the unit was '
            'not emailed or notified again.</div>'
        )
    else:
        return HTMLResponse(
            '<div style="padding:8px 12px;background:rgba(212,165,55,0.15);color:#d4a537;border-radius:6px;">'
            '💾 AAR draft saved.</div>'
        )


# ─── OPORD PDF Export ────────────────────────────────────────────────────────

@router.get("/api/events/{event_id}/opord/pdf")
@require_auth
async def export_opord_pdf(request: Request, event_id: int):
    """Export the OPORD as a branded PDF for offline/print use."""
    from fpdf import FPDF
    from starlette.responses import Response
    from app.models.schedule import EventScheduleBlock
    import textwrap, io, os

    def _safe(text):
        """Sanitize text for latin-1 Helvetica: replace unsupported chars."""
        if not text:
            return text or ""
        return text.encode("latin-1", "replace").decode("latin-1")

    user = request.session.get("user", {})

    async with database.async_session() as db:
        result = await db.execute(select(Event).where(Event.id == event_id))
        event = result.scalar_one_or_none()
        if not event:
            return HTMLResponse("Event not found", status_code=404)

        # Access check: attending members + command/s3/admin
        roles = user.get("roles", [])
        is_leadership = any(r in roles for r in ("command", "s3", "admin"))
        if not is_leadership:
            member_result = await db.execute(
                select(Member.id).where(Member.nc_username == user.get("username", ""))
            )
            member_row = member_result.first()
            if not member_row:
                return HTMLResponse("Access denied", status_code=403)
            rsvp_result = await db.execute(
                select(EventRSVP.status).where(
                    and_(EventRSVP.event_id == event_id, EventRSVP.member_id == member_row[0])
                )
            )
            rsvp_row = rsvp_result.first()
            if not rsvp_row or rsvp_row[0] != "attending":
                return HTMLResponse("Access denied", status_code=403)

        # Get schedule blocks
        schedule_result = await db.execute(
            select(EventScheduleBlock)
            .where(EventScheduleBlock.event_id == event_id)
            .order_by(EventScheduleBlock.day_number, EventScheduleBlock.sort_order, EventScheduleBlock.start_time)
        )
        schedule_blocks = schedule_result.scalars().all()

        # Get attending roster
        roster_result = await db.execute(
            select(Member).join(EventRSVP, EventRSVP.member_id == Member.id).where(
                and_(EventRSVP.event_id == event_id, EventRSVP.status == "attending")
            ).order_by(Member.last_name)
        )
        attending_members = roster_result.scalars().all()

        # Format dates
        local_dt = _fmt_ct_stored(event.date_start)
        date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0")
        time_str = local_dt.strftime("%H%M %Z")

        # Capture all data before session closes
        title = event.title
        location = event.location or "TBD"
        rally = event.rally_point
        rally_time = event.rally_point_time
        freq_convoy_pri = event.freq_convoy_primary
        freq_convoy_alt = event.freq_convoy_alternate
        freq_fob_pri = event.freq_fob_primary
        freq_fob_alt = event.freq_fob_alternate
        smeac = [
            ("1. SITUATION", event.opord_situation),
            ("2. MISSION", event.opord_mission),
            ("3. EXECUTION", event.opord_execution),
            ("4. ADMIN & LOGISTICS", event.opord_admin_logistics),
            ("5. COMMAND & SIGNAL", event.opord_command_signal),
        ]
        opord_issued = _to_cdt(event.opord_issued_at).strftime("%d %b %Y %H%M") + " CT" if event.opord_issued_at else None

        # Build instructor lookup for schedule blocks
        sched_instr_ids = {b.instructor_id for b in schedule_blocks if b.instructor_id}
        sched_instr_map = {}
        if sched_instr_ids:
            instr_r = await db.execute(
                select(Member).where(Member.id.in_(sched_instr_ids))
            )
            for m in instr_r.scalars().all():
                abbr = _ranks.abbr_map().get(m.rank_grade, "")
                sched_instr_map[m.id] = f"{abbr} {m.last_name}".strip()

        # Copy schedule data
        sched_data = []
        for b in schedule_blocks:
            sched_data.append({
                "day": b.day_number,
                "start": b.start_time,
                "end": b.end_time,
                "title": b.title,
                "type": b.activity_type,
                "notes": b.notes,
                "instructor": sched_instr_map.get(b.instructor_id, ""),
            })

        # Copy roster data
        roster_data = []
        for m in attending_members:
            rank = _ranks.abbr_map().get(m.rank_grade, "")
            roster_data.append(f"{rank} {m.last_name}, {m.first_name}".strip())

    # ── Build PDF ──────────────────────────────────────────────────────────

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()

    # Header bar
    pdf.set_fill_color(26, 26, 46)
    pdf.rect(0, 0, 210, 34, 'F')

    img_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'img')
    crest_path = os.path.join(img_dir, 'crest.png')
    seal_path = os.path.join(img_dir, 'tsm-seal.png')

    if os.path.exists(crest_path):
        pdf.image(crest_path, x=20, y=3, h=28)
    if os.path.exists(seal_path):
        pdf.image(seal_path, x=170, y=3, h=28)

    pdf.set_font('Helvetica', 'B', 18)
    pdf.set_text_color(212, 165, 55)
    pdf.set_y(8)
    pdf.cell(0, 10, _safe('13TH LEGION'), align='C', new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 9)
    pdf.set_text_color(180, 180, 180)
    pdf.cell(0, 5, _safe('Texas State Militia  |  Dallas / Fort Worth'), align='C', new_x='LMARGIN', new_y='NEXT')

    pdf.set_y(38)
    pdf.set_text_color(0, 0, 0)

    # Document title
    pdf.set_font('Helvetica', 'B', 16)
    pdf.cell(0, 10, _safe('OPERATIONS ORDER'), new_x='LMARGIN', new_y='NEXT')

    pdf.set_font('Helvetica', 'B', 12)
    pdf.cell(0, 7, _safe(title), new_x='LMARGIN', new_y='NEXT')

    # Meta line
    pdf.set_font('Helvetica', '', 10)
    pdf.set_text_color(80, 80, 80)
    pdf.cell(0, 6, _safe(f'Date: {date_str} @ {time_str}  |  Location: {location}'), new_x='LMARGIN', new_y='NEXT')
    if opord_issued:
        pdf.cell(0, 6, _safe(f'Published: {opord_issued}'), new_x='LMARGIN', new_y='NEXT')

    # Rally point
    if rally:
        rally_str = f'Rally Point: {rally}'
        if rally_time:
            rally_str += f' @ {rally_time}'
        pdf.cell(0, 6, _safe(rally_str), new_x='LMARGIN', new_y='NEXT')

    # Frequencies
    freq_parts = []
    if freq_convoy_pri:
        s = f'Convoy: {freq_convoy_pri}'
        if freq_convoy_alt:
            s += f' / {freq_convoy_alt}'
        freq_parts.append(s)
    if freq_fob_pri:
        s = f'FOB: {freq_fob_pri}'
        if freq_fob_alt:
            s += f' / {freq_fob_alt}'
        freq_parts.append(s)
    if freq_parts:
        pdf.cell(0, 6, _safe('Frequencies: ' + '  |  '.join(freq_parts)), new_x='LMARGIN', new_y='NEXT')

    pdf.ln(4)

    # Divider
    pdf.set_draw_color(212, 165, 55)
    pdf.set_line_width(0.5)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(6)

    # Helper for text sections
    def _section(heading, content):
        pdf.set_font('Helvetica', 'B', 11)
        pdf.set_text_color(170, 130, 20)
        pdf.cell(0, 7, _safe(heading), new_x='LMARGIN', new_y='NEXT')
        pdf.set_font('Helvetica', '', 10)
        pdf.set_text_color(40, 40, 40)
        for line in content.split('\n'):
            wrapped = textwrap.wrap(line, width=90) or ['']
            for wl in wrapped:
                pdf.cell(0, 5.5, _safe(wl), new_x='LMARGIN', new_y='NEXT')
        pdf.ln(4)

    # SMEAC paragraphs
    for label, content in smeac:
        if content:
            _section(label, content)

    # Training Schedule
    if sched_data:
        pdf.set_draw_color(212, 165, 55)
        pdf.line(10, pdf.get_y(), 200, pdf.get_y())
        pdf.ln(6)

        pdf.set_font('Helvetica', 'B', 13)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 8, _safe('TRAINING SCHEDULE'), new_x='LMARGIN', new_y='NEXT')
        pdf.ln(2)

        # Group by day
        days = {}
        for b in sched_data:
            days.setdefault(b["day"], []).append(b)

        multi_day = len(days) > 1
        for day_num in sorted(days.keys()):
            if multi_day:
                pdf.set_font('Helvetica', 'B', 11)
                pdf.set_text_color(170, 130, 20)
                pdf.cell(0, 7, _safe(f'Day {day_num}'), new_x='LMARGIN', new_y='NEXT')

            for b in days[day_num]:
                start_t = b["start"] or ""
                end_t = b["end"] or ""
                if len(start_t) >= 4:
                    time_label = f'{start_t[:2]}:{start_t[2:4]}'
                else:
                    time_label = start_t
                if end_t and len(end_t) >= 4:
                    time_label += f'-{end_t[:2]}:{end_t[2:4]}'

                pdf.set_font('Helvetica', 'B', 10)
                pdf.set_text_color(80, 80, 80)
                pdf.cell(28, 5.5, _safe(time_label))
                pdf.set_font('Helvetica', '', 10)
                pdf.set_text_color(40, 40, 40)
                title_line = b["title"]
                if b.get("instructor"):
                    title_line += f'  ({b["instructor"]})'
                pdf.cell(0, 5.5, _safe(title_line or ""), new_x='LMARGIN', new_y='NEXT')
                if b["notes"]:
                    pdf.set_font('Helvetica', 'I', 9)
                    pdf.set_text_color(120, 120, 120)
                    for line in b["notes"].split('\n'):
                        wrapped = textwrap.wrap(line, width=80) or ['']
                        for wl in wrapped:
                            pdf.cell(28, 5)
                            pdf.cell(0, 5, _safe(wl), new_x='LMARGIN', new_y='NEXT')
            pdf.ln(2)

    # Attending Roster
    if roster_data:
        pdf.set_draw_color(212, 165, 55)
        pdf.line(10, pdf.get_y(), 200, pdf.get_y())
        pdf.ln(6)

        pdf.set_font('Helvetica', 'B', 13)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 8, _safe(f'ATTENDING ROSTER ({len(roster_data)})'), new_x='LMARGIN', new_y='NEXT')
        pdf.ln(2)

        pdf.set_font('Helvetica', '', 10)
        pdf.set_text_color(40, 40, 40)

        for name in roster_data:
            pdf.cell(0, 5.5, _safe(f'  -  {name}'), new_x='LMARGIN', new_y='NEXT')

        pdf.ln(6)

    # Footer
    pdf.set_draw_color(212, 165, 55)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(4)
    pdf.set_font('Helvetica', 'I', 9)
    pdf.set_text_color(120, 120, 120)
    pdf.cell(0, 5, _safe('Nunquam Non Paratus'), new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 8)
    pdf.cell(0, 5, _safe('S3 Operations & Training  |  13th Legion, Texas State Militia'), new_x='LMARGIN', new_y='NEXT')
    pdf.cell(0, 5, _safe(f'{PORTAL_BASE}/events/{event_id}'), new_x='LMARGIN', new_y='NEXT')

    buf = io.BytesIO()
    pdf.output(buf)
    buf.seek(0)

    safe_title = title.replace(' ', '_').replace('/', '-')[:40]
    filename = f'OPORD_{safe_title}_{date_str.replace(" ", "_")}.pdf'

    return Response(
        content=buf.read(),
        media_type='application/pdf',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )



# ─── AAR PDF Export (PP-133) ──────────────────────────────────────────────

@router.get("/api/events/{event_id}/aar/pdf")
@require_auth
async def export_aar_pdf(request: Request, event_id: int):
    """Export the published AAR as a branded PDF."""
    from fpdf import FPDF
    from starlette.responses import Response
    import textwrap, io, os

    async with database.async_session() as db:
        event = await db.get(Event, event_id)
        if not event or not event.aar_published_at:
            return HTMLResponse('<div style="color:#ef5350;">AAR not published yet.</div>', status_code=404)

        aar_result = await db.execute(
            select(EventAARItem).where(EventAARItem.event_id == event_id).order_by(EventAARItem.ordinal)
        )
        aar_items = aar_result.scalars().all()

        local_dt = _fmt_ct_stored(event.date_start)
        date_str = local_dt.strftime("%d %b %Y").upper().lstrip("0")
        pub_dt = _to_cdt(event.aar_published_at)
        pub_str = pub_dt.strftime("%d %b %Y %H%M") + " CT"

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()

    # Header bar with logos
    pdf.set_fill_color(26, 26, 46)
    pdf.rect(0, 0, 210, 34, 'F')

    img_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'img')
    crest_path = os.path.join(img_dir, 'crest.png')
    seal_path = os.path.join(img_dir, 'tsm-seal.png')

    if os.path.exists(crest_path):
        pdf.image(crest_path, x=20, y=3, h=28)
    if os.path.exists(seal_path):
        pdf.image(seal_path, x=170, y=3, h=28)

    pdf.set_font('Helvetica', 'B', 18)
    pdf.set_text_color(212, 165, 55)
    pdf.set_y(8)
    pdf.cell(0, 10, '13TH LEGION', align='C', new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 9)
    pdf.set_text_color(180, 180, 180)
    pdf.cell(0, 5, 'Texas State Militia  |  Dallas / Fort Worth', align='C', new_x='LMARGIN', new_y='NEXT')

    pdf.set_y(38)
    pdf.set_text_color(0, 0, 0)

    # Title
    pdf.set_font('Helvetica', 'B', 16)
    pdf.cell(0, 10, 'AFTER ACTION REVIEW', new_x='LMARGIN', new_y='NEXT')

    pdf.set_font('Helvetica', 'B', 12)
    pdf.cell(0, 7, event.title, new_x='LMARGIN', new_y='NEXT')

    pdf.set_font('Helvetica', '', 10)
    pdf.set_text_color(80, 80, 80)
    pdf.cell(0, 6, f'Date: {date_str}  |  Location: {event.location or "TBD"}', new_x='LMARGIN', new_y='NEXT')
    pdf.cell(0, 6, f'Published: {pub_str} by {event.aar_published_by}', new_x='LMARGIN', new_y='NEXT')
    pdf.ln(4)

    # Divider
    pdf.set_draw_color(212, 165, 55)
    pdf.set_line_width(0.5)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(6)

    def _section(title, content, r=0, g=0, b=0):
        pdf.set_font('Helvetica', 'B', 11)
        pdf.set_text_color(r, g, b)
        pdf.cell(0, 7, title, new_x='LMARGIN', new_y='NEXT')
        pdf.set_font('Helvetica', '', 10)
        pdf.set_text_color(40, 40, 40)
        for line in content.split('\n'):
            wrapped = textwrap.wrap(line, width=90) or ['']
            for wl in wrapped:
                pdf.cell(0, 5.5, wl, new_x='LMARGIN', new_y='NEXT')
        pdf.ln(4)

    def _list_section(title, items, r=0, g=0, b=0):
        pdf.set_font('Helvetica', 'B', 11)
        pdf.set_text_color(r, g, b)
        pdf.cell(0, 7, title, new_x='LMARGIN', new_y='NEXT')
        pdf.set_font('Helvetica', '', 10)
        pdf.set_text_color(40, 40, 40)
        for i, item in enumerate(sorted(items, key=lambda x: x.ordinal), 1):
            wrapped = textwrap.wrap(f'{i}. {item.text}', width=85) or [f'{i}.']
            for j, wl in enumerate(wrapped):
                pdf.cell(0, 5.5, ('   ' if j > 0 else '') + wl, new_x='LMARGIN', new_y='NEXT')
        pdf.ln(4)

    if event.aar_commander_intent:
        _section("COMMANDER'S INTENT", event.aar_commander_intent, 170, 130, 20)

    if event.aar_mission_summary:
        _section('WHAT ACTUALLY HAPPENED', event.aar_mission_summary, 170, 130, 20)

    right = [it for it in aar_items if it.category == 'right']
    wrong = [it for it in aar_items if it.category == 'wrong']
    improve = [it for it in aar_items if it.category == 'improve']

    if right:
        _list_section('WHAT WENT RIGHT', right, 46, 125, 50)
    if wrong:
        _list_section('WHAT WENT WRONG', wrong, 198, 40, 40)
    if improve:
        _list_section('AREAS FOR IMPROVEMENT', improve, 66, 165, 245)

    # Footer
    pdf.ln(6)
    pdf.set_draw_color(212, 165, 55)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(4)
    pdf.set_font('Helvetica', 'I', 9)
    pdf.set_text_color(120, 120, 120)
    pdf.cell(0, 5, 'Nunquam Non Paratus', new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 8)
    pdf.cell(0, 5, f'S3 Operations & Training  |  13th Legion, Texas State Militia', new_x='LMARGIN', new_y='NEXT')
    pdf.cell(0, 5, f'{PORTAL_BASE}/events/{event_id}', new_x='LMARGIN', new_y='NEXT')

    buf = io.BytesIO()
    pdf.output(buf)
    buf.seek(0)

    safe_title = event.title.replace(' ', '_').replace('/', '-')[:40]
    filename = f'AAR_{safe_title}_{date_str.replace(" ", "_")}.pdf'

    return Response(
        content=buf.read(),
        media_type='application/pdf',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )
