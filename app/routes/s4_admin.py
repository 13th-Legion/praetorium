"""S4 Logistics dashboard — meals, expenses, purchasing, donations, inventory.

Five feature areas per the approved spec (`projects/s4-dashboard.md`), each its
own page (hub at `/api/s4`):

  * /api/s4/meals       — Meals & Headcount (per-FTX meal plan)
  * /api/s4/expenses    — Expense Reimbursement (formalized queue)
  * /api/s4/purchases   — Purchase Requests
  * /api/s4/donations   — Equipment Donations (submission open to ALL members)
  * /api/s4/inventory   — Supply Inventory + possession log

RBAC:
  * Expenses + donations **submission** is open to any member (a member must be
    able to submit a receipt or offer gear without holding an S4 billet).
  * Members see only their own expense submissions; S4/Command see the full
    queue.
  * Approvals (expense, purchase, donation) and inventory mutations are
    Command + admin + the S4 *shop head* only (`_can_approve`).
  * Meals + purchases + inventory pages are S4/Command/admin only.

Receipts are stored in Nextcloud under the S4 group folder
(`13th Legion Shared/[S-4] Logistics/Receipts/`) via the service account, same
pattern as training-claim archival.
"""

from __future__ import annotations

import io
import logging
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

import httpx
import qrcode
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.auth import get_current_user, is_guest, require_auth
from app.clock import now_ct
from app.services.meals import (
    MEAL_SLOTS,
    checked_slots,
    effective_price,
    is_long_ftx,
    set_standard_price,
    standard_price,
)
from app.constants import S4_CONDITIONS, S4_INVENTORY_CATEGORIES
from app.database import get_db
from app.models.events import Event, EventRSVP
from app.models.member import Member
from app.models.s4_logistics import (
    S4Checkout,
    S4EquipmentDonation,
    S4Expense,
    S4InventoryItem,
    S4MealPlan,
    S4PurchaseRequest,
)
from app.settings import NC_SVC_PASS, NC_SVC_USER
from config import get_settings

log = logging.getLogger(__name__)
templates = Jinja2Templates(directory="app/templates")

router = APIRouter(prefix="/api/s4", tags=["s4-admin"])

# Anyone who can see the S4 dashboard may submit. Mutations that spend money or
# move property are gated tighter in _can_approve.
S4_ROLES = {"command", "admin", "s4"}

# Nextcloud group-folder base for receipt storage.
NC_S4_BASE = f"/remote.php/dav/files/{NC_SVC_USER}/13th%20Legion%20Shared/%5bS-4%5d%20Logistics"

FTX_CATEGORIES = ("ftx", "mcftx")
MAX_RECEIPT_BYTES = 10 * 1024 * 1024  # 10MB
RECEIPT_MIMES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
}


def _money(raw: str) -> Decimal:
    """Parse a positive currency amount to cents. Rejects floats' binary dust."""
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise ValueError
    if not amount.is_finite() or amount <= 0:
        raise ValueError
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _sniff_receipt(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"hevc"):
        return "image/heic"
    return None


def _can_view(user: dict) -> bool:
    if not user or is_guest(user):
        return False
    return bool(set(user.get("roles", [])) & S4_ROLES)


async def _current_member(request: Request, db: AsyncSession) -> Member | None:
    user = get_current_user(request)
    if not user:
        return None
    uname = user.get("username")
    res = await db.execute(select(Member).where(Member.nc_username == uname))
    return res.scalar_one_or_none()


def _is_s4_head(member: Member | None) -> bool:
    """True if the member's billets carry 'S4: … (Lead)'."""
    if not member or not member.primary_billet:
        return False
    for part in member.primary_billet.split(","):
        part = part.strip()
        if re.match(r"S4\s*:", part) and "(Lead)" in part:
            return True
    return False


def _can_approve(user: dict, member: Member | None) -> bool:
    if not user or is_guest(user):
        return False
    roles = set(user.get("roles", []))
    if roles & {"command", "admin"}:
        return True
    return _is_s4_head(member)


def _denied() -> Response:
    return HTMLResponse("<h2>Access Denied</h2>", status_code=403)


async def _get_event_or_none(db: AsyncSession, event_id: int) -> Event | None:
    return (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()


def _display_name(m: Member) -> str:
    """'SGT Wall (Blackout)'-style short name."""
    from app.services import ranks as _ranks
    abbr = _ranks.abbr_map().get(m.rank_grade, m.rank_grade or "")
    base = f"{abbr} {m.last_name}".strip()
    if m.callsign:
        base += f" ({m.callsign})"
    return base


async def _names_for(db: AsyncSession, member_ids: set[int]) -> dict[int, str]:
    """Member id → display name map (one query, avoid N+1 in templates)."""
    member_ids.discard(None)
    names: dict[int, str] = {}
    if member_ids:
        for m in (await db.execute(select(Member).where(Member.id.in_(member_ids)))).scalars().all():
            names[m.id] = _display_name(m)
    return names


async def _ftx_events(db: AsyncSession, upcoming_only: bool = False) -> list[Event]:
    stmt = select(Event).where(Event.category.in_(FTX_CATEGORIES))
    if upcoming_only:
        # Meal planning is a forward-looking activity — don't list years of
        # historical FTXs. date_start is naive Central, not UTC.
        stmt = stmt.where(Event.date_start >= now_ct())
    return (await db.execute(stmt.order_by(Event.date_start))).scalars().all()


async def _active_members(db: AsyncSession) -> list[Member]:
    return (await db.execute(
        select(Member).where(Member.status == "active").order_by(Member.last_name, Member.first_name)
    )).scalars().all()


async def _notify_approvers(db: AsyncSession, title: str, body: str, link: str):
    from app.routes.notifications import create_notification
    rows = (await db.execute(select(Member).where(Member.status == "active"))).scalars().all()
    notified: set[int] = set()
    for m in rows:
        roles = set((m.portal_roles or "").split(",")) if m.portal_roles else set()
        is_command = bool(roles & {"command", "admin"})
        if (is_command or _is_s4_head(m)) and m.id not in notified:
            notified.add(m.id)
            await create_notification(db, m.id, "shop", f"📦 {title}", body=body, link=link, icon="📦")
    await db.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Hub
# ─────────────────────────────────────────────────────────────────────────────

@router.get("", response_class=HTMLResponse)
@require_auth
async def s4_hub(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)

    # ── At-a-glance metrics (single grouped aggregates) ────────────────────
    exp_agg = (await db.execute(select(
        func.count(S4Expense.id),
        func.coalesce(func.sum(S4Expense.amount), 0.0),
    ))).one()
    exp_pending = (await db.execute(select(
        func.count(S4Expense.id),
        func.coalesce(func.sum(S4Expense.amount), 0.0),
    ).where(S4Expense.status == "pending"))).one()
    exp_approved = (await db.execute(select(
        func.count(S4Expense.id),
        func.coalesce(func.sum(S4Expense.amount), 0.0),
    ).where(S4Expense.status == "approved"))).one()
    exp_reimbursed = (await db.execute(select(
        func.coalesce(func.sum(S4Expense.amount), 0.0),
    ).where(S4Expense.status == "reimbursed"))).scalar_one()

    pr_pending = (await db.execute(select(
        func.count(S4PurchaseRequest.id),
        func.coalesce(func.sum(S4PurchaseRequest.estimated_cost), 0.0),
    ).where(S4PurchaseRequest.status == "pending"))).one()
    pr_open = (await db.execute(select(
        func.count(S4PurchaseRequest.id),
        func.coalesce(func.sum(S4PurchaseRequest.estimated_cost), 0.0),
    ).where(S4PurchaseRequest.status.in_(["approved", "purchased"])))).one()

    dn_pending = (await db.execute(select(
        func.count(S4EquipmentDonation.id),
    ).where(S4EquipmentDonation.status == "submitted"))).scalar_one()

    inv_total = (await db.execute(select(func.count(S4InventoryItem.id)))).scalar_one()
    inv_out = (await db.execute(select(
        func.count(S4InventoryItem.id),
    ).where(S4InventoryItem.status == "checked_out"))).scalar_one()

    # Next FTX is the soonest one that has not started, not the furthest date.
    next_ftx = (await db.execute(
        select(Event).where(
            Event.category.in_(FTX_CATEGORIES),
            Event.date_start >= now_ct(),
            Event.status.notin_(["cancelled"]),
        ).order_by(Event.date_start.asc()).limit(1)
    )).scalar_one_or_none()
    next_headcount = 0
    if next_ftx:
        head = (await db.execute(
            select(
                func.count(EventRSVP.id),
                func.coalesce(func.sum(EventRSVP.guest_count), 0),
            ).where(EventRSVP.event_id == next_ftx.id, EventRSVP.status == "attending")
        )).one()
        next_headcount = int(head[0] or 0) + int(head[1] or 0)

    metrics = {
        "expense_total": exp_agg[0],
        "expense_total_amount": float(exp_agg[1]),
        "expense_pending_count": exp_pending[0],
        "expense_pending_amount": float(exp_pending[1]),
        "expense_approved_count": exp_approved[0],
        "expense_approved_amount": float(exp_approved[1]),
        "expense_reimbursed_amount": float(exp_reimbursed),
        "purchase_pending_count": pr_pending[0],
        "purchase_pending_amount": float(pr_pending[1]),
        "purchase_open_count": pr_open[0],
        "purchase_open_amount": float(pr_open[1]),
        "donation_pending_count": dn_pending,
        "inventory_total": inv_total,
        "inventory_out": inv_out,
        "next_ftx_title": next_ftx.title if next_ftx else None,
        "next_headcount": next_headcount,
    }

    return templates.TemplateResponse("pages/s4_hub.html", {
        "request": request,
        "user": user,
        "can_approve": _can_approve(user, member),
        "metrics": metrics,
    })


# ─────────────────────────────────────────────────────────────────────────────
# 1. Meals & Headcount
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/meals", response_class=HTMLResponse)
@require_auth
async def meals_page(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)

    history = request.query_params.get("history") == "1"
    if history:
        _now = now_ct()
        events = [e for e in await _ftx_events(db, upcoming_only=False) if e.date_start < _now]
    else:
        events = await _ftx_events(db, upcoming_only=True)
    plans = {p.event_id: p for p in (await db.execute(select(S4MealPlan))).scalars().all()}
    headcounts: dict[int, int] = {}
    meal_headcounts: dict[int, int] = {}
    meal_roster: dict[int, list] = {}
    for ev in events:
        rows = (await db.execute(
            select(EventRSVP).where(EventRSVP.event_id == ev.id, EventRSVP.status == "attending")
        )).scalars().all()
        headcounts[ev.id] = sum(1 for _ in rows) + sum(r.guest_count or 0 for r in rows)
        # Meal plan: only opted-in attending members owe the $15 (guests are not
        # billed a separate meal fee — they're covered by the member's opt-in).
        meal_opted = [r for r in rows if r.meal_plan]
        meal_headcounts[ev.id] = len(meal_opted)
        meal_roster[ev.id] = [
            {"member_id": r.member_id, "meal_paid": bool(r.meal_paid),
             "meal_payment_method": r.meal_payment_method or "",
             "meal_paid_at": r.meal_paid_at}
            for r in meal_opted
        ]

    members = await _active_members(db)
    names = {m.id: _display_name(m) for m in members}
    # Non-active members (recruits) can RSVP + opt into meals; resolve their
    # names too instead of rendering "Member <id>".
    _roster_ids = {r["member_id"] for roster in meal_roster.values() for r in roster}
    names.update(await _names_for(db, _roster_ids))
    checks = {ev.id: checked_slots(plans.get(ev.id), ev.date_start) for ev in events}
    prices = {ev.id: effective_price(ev) for ev in events}

    return templates.TemplateResponse("pages/s4_meals.html", {
        "request": request,
        "user": user,
        "can_approve": _can_approve(user, member),
        "events": events,
        "history": history,
        "plans": plans,
        "headcounts": headcounts,
        "meal_headcounts": meal_headcounts,
        "meal_roster": meal_roster,
        "members": members,
        "names": names,
        "meal_slots": MEAL_SLOTS,
        "checks": checks,
        "prices": prices,
        "standard_price": standard_price(),
        "long_ids": {ev.id for ev in events if is_long_ftx(ev.date_start)},
    })


@router.post("/meals/standard-price")
@require_auth
async def save_standard_meal_price(request: Request, db: AsyncSession = Depends(get_db)):
    """Unit-wide meal price. A blank per-FTX override uses this."""
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    form = await request.form()
    try:
        amount = _money((form.get("price") or "").strip())
    except ValueError:
        return HTMLResponse("<div style='color:#ef5350;'>Enter a price greater than zero.</div>", status_code=400)
    await set_standard_price(db, amount)
    await db.commit()
    return RedirectResponse(url="/api/s4/meals", status_code=302)


@router.post("/meals/{event_id}")
@require_auth
async def save_meal_plan(request: Request, event_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()

    event = await _get_event_or_none(db, event_id)
    if not event:
        return HTMLResponse("<h2>Event not found</h2>", status_code=404)

    form = await request.form()
    plan = (await db.execute(
        select(S4MealPlan).where(S4MealPlan.event_id == event_id)
    )).scalar_one_or_none()
    if plan is None:
        plan = S4MealPlan(event_id=event_id)
        db.add(plan)

    for field, _label, _short in MEAL_SLOTS:
        setattr(plan, field, form.get(field) == "on")
    raw_price = (form.get("price_override") or "").strip()
    if raw_price:
        try:
            event.meal_price_override = _money(raw_price)
        except ValueError:
            return HTMLResponse("<div style='color:#ef5350;'>Price override must be greater than zero, or blank to use the standard.</div>", status_code=400)
    else:
        event.meal_price_override = None
    plan.menu_notes = (form.get("menu_notes") or "").strip() or None
    cook = (form.get("cook") or "").strip()
    buyer = (form.get("buyer") or "").strip()
    plan.cook_id = int(cook) if cook.isdigit() else None
    plan.buyer_id = int(buyer) if buyer.isdigit() else None

    await db.commit()
    return RedirectResponse(url="/api/s4/meals", status_code=302)


@router.post("/meals/{event_id}/toggle-meal-planning")
@require_auth
async def toggle_meal_planning(request: Request, event_id: int, db: AsyncSession = Depends(get_db)):
    """Enable/disable meal planning for an FTX/MCFTX event.

    Some events (e.g. a one-day urban evasion in downtown FW) have no meal
    plan. Toggling off flips Event.meal_planning_enabled, which the RSVP flow
    reads so attending members aren't forced into a meal opt-in.
    """
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()

    event = await _get_event_or_none(db, event_id)
    if not event:
        return HTMLResponse("<h2>Event not found</h2>", status_code=404)

    event.meal_planning_enabled = not event.meal_planning_enabled
    await db.commit()
    return RedirectResponse(url="/api/s4/meals", status_code=302)


@router.post("/meals/{event_id}/mark-paid")
@require_auth
async def mark_meal_paid(request: Request, event_id: int, db: AsyncSession = Depends(get_db)):
    """Mark a member's meal-plan payment as paid (manual: venmo/cash; PayPal auto)."""
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()

    form = await request.form()
    member_id = (form.get("member_id") or "").strip()
    method = (form.get("method") or "").strip() or "cash"
    if method not in ("paypal", "venmo", "cash"):
        method = "cash"
    if not member_id.isdigit():
        return HTMLResponse("<div style='color:#ef5350;'>Invalid member.</div>", status_code=400)

    rsvp = (await db.execute(
        select(EventRSVP).where(
            EventRSVP.event_id == event_id, EventRSVP.member_id == int(member_id)
        )
    )).scalar_one_or_none()
    if not rsvp:
        return HTMLResponse("<div style='color:#ef5350;'>No RSVP found.</div>", status_code=404)

    rsvp.meal_paid = True
    rsvp.meal_payment_method = method
    rsvp.meal_paid_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse(url="/api/s4/meals", status_code=302)


@router.post("/meals/{event_id}/mark-unpaid")
@require_auth
async def mark_meal_unpaid(request: Request, event_id: int, db: AsyncSession = Depends(get_db)):
    """Clear a member's meal-plan payment (mistaken mark)."""
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()

    form = await request.form()
    member_id = (form.get("member_id") or "").strip()
    if not member_id.isdigit():
        return HTMLResponse("<div style='color:#ef5350;'>Invalid member.</div>", status_code=400)

    rsvp = (await db.execute(
        select(EventRSVP).where(
            EventRSVP.event_id == event_id, EventRSVP.member_id == int(member_id)
        )
    )).scalar_one_or_none()
    if not rsvp:
        return HTMLResponse("<div style='color:#ef5350;'>No RSVP found.</div>", status_code=404)

    rsvp.meal_paid = False
    rsvp.meal_payment_method = None
    rsvp.meal_paid_at = None
    await db.commit()
    return RedirectResponse(url="/api/s4/meals", status_code=302)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Expense Reimbursement
# ─────────────────────────────────────────────────────────────────────────────

async def _store_receipt(ext: str, data: bytes) -> str | None:
    """Upload a receipt to NC S4 folder; returns the WebDAV path or None.

    ``ext`` is the sniffed MIME's extension, never the uploaded filename.
    """
    settings = get_settings()
    date_str = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    path = f"{NC_S4_BASE}/Receipts/{date_str}_{uuid4().hex[:8]}{ext}"
    async with httpx.AsyncClient(timeout=20) as client:
        folder = f"{NC_S4_BASE}/Receipts"
        await client.request("MKCOL", f"{settings.nc_url}{folder}/", auth=(NC_SVC_USER, NC_SVC_PASS))
        resp = await client.put(f"{settings.nc_url}{path}", content=data, auth=(NC_SVC_USER, NC_SVC_PASS))
        if resp.status_code in (201, 204):
            return path
        log.warning("S4 receipt upload returned %s", resp.status_code)
        return None


@router.get("/expenses", response_class=HTMLResponse)
@require_auth
async def expenses_page(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    can_manage = _can_view(user) or _can_approve(user, member)

    # Non-approvers never load the rest of the queue into the process.
    expense_stmt = select(S4Expense).order_by(desc(S4Expense.created_at))
    if not can_manage:
        expense_stmt = expense_stmt.where(S4Expense.member_id == (member.id if member else -1))
    expenses = (await db.execute(expense_stmt)).scalars().all()

    events = await _ftx_events(db)
    ids = {e.member_id for e in expenses} | {e.reimbursed_by_id for e in expenses}
    names = await _names_for(db, ids)

    return templates.TemplateResponse("pages/s4_expenses.html", {
        "request": request,
        "user": user,
        "member": member,
        "can_manage": can_manage,
        "can_approve": _can_approve(user, member),
        "expenses": expenses,
        "events": events,
        "names": names,
    })


@router.post("/expenses")
@require_auth
async def submit_expense(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not member:
        return _denied()

    form = await request.form()
    title = (form.get("title") or "").strip()
    amount_raw = (form.get("amount") or "").strip()
    event_raw = (form.get("event_id") or "").strip()
    description = (form.get("description") or "").strip() or None

    def _err(msg: str):
        return HTMLResponse(f'<div class="s4-flash s4-err">{msg}</div>', status_code=400)

    if not title:
        return _err("A title is required.")
    try:
        amount = _money(amount_raw)
    except ValueError:
        return _err("Enter a valid amount.")

    exp = S4Expense(
        member_id=member.id,
        event_id=int(event_raw) if event_raw.isdigit() else None,
        title=title,
        description=description,
        amount=amount,
        status="pending",
    )

    file = form.get("receipt")
    if isinstance(file, UploadFile) and getattr(file, "filename", None):
        data = await file.read(MAX_RECEIPT_BYTES + 1)
        if len(data) > MAX_RECEIPT_BYTES:
            return _err("Receipt exceeds the 10MB limit.")
        if data:
            sniffed = _sniff_receipt(data)
            ext = RECEIPT_MIMES.get(sniffed or "")
            if not ext:
                return _err("Receipt must be a PDF or an image (PNG, JPEG, WebP, HEIC).")
            path = await _store_receipt(ext, data)
            if not path:
                return _err("Could not store the receipt.")
            exp.receipt_url = path

    db.add(exp)
    await db.commit()
    await db.refresh(exp)

    await _notify_approvers(db, "Expense submitted",
                            f"{_display_name(member)} submitted \"{title}\" (${amount:.2f}).",
                            "/api/s4/expenses")

    return RedirectResponse(url="/api/s4/expenses", status_code=302)


@router.post("/expenses/{expense_id}/approve")
@require_auth
async def approve_expense(request: Request, expense_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    exp = (await db.execute(select(S4Expense).where(S4Expense.id == expense_id))).scalar_one_or_none()
    if not exp:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    exp.status = "approved"
    await db.commit()
    return RedirectResponse(url="/api/s4/expenses", status_code=302)


@router.post("/expenses/{expense_id}/reimburse")
@require_auth
async def reimburse_expense(request: Request, expense_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    exp = (await db.execute(select(S4Expense).where(S4Expense.id == expense_id))).scalar_one_or_none()
    if not exp:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    exp.status = "reimbursed"
    exp.reimbursed_at = datetime.utcnow()
    exp.reimbursed_by_id = member.id
    await db.commit()
    return RedirectResponse(url="/api/s4/expenses", status_code=302)


@router.post("/expenses/{expense_id}/reject")
@require_auth
async def reject_expense(request: Request, expense_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    exp = (await db.execute(select(S4Expense).where(S4Expense.id == expense_id))).scalar_one_or_none()
    if not exp:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    exp.status = "rejected"
    await db.commit()
    return RedirectResponse(url="/api/s4/expenses", status_code=302)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Purchase Requests
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/purchases", response_class=HTMLResponse)
@require_auth
async def purchases_page(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    purchases = (await db.execute(
        select(S4PurchaseRequest).order_by(desc(S4PurchaseRequest.created_at))
    )).scalars().all()
    ids = {p.requester_id for p in purchases} | {p.approved_by_id for p in purchases}
    names = await _names_for(db, ids)
    return templates.TemplateResponse("pages/s4_purchases.html", {
        "request": request,
        "user": user,
        "can_approve": _can_approve(user, member),
        "purchases": purchases,
        "names": names,
    })


@router.post("/purchases")
@require_auth
async def submit_purchase(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    if not member:
        return _denied()

    form = await request.form()
    item_name = (form.get("item_name") or "").strip()
    cost_raw = (form.get("estimated_cost") or "").strip()
    qty_raw = (form.get("quantity") or "1").strip()
    justification = (form.get("justification") or "").strip()

    def _err(msg: str):
        return HTMLResponse(f'<div class="s4-flash s4-err">{msg}</div>', status_code=400)

    if not item_name or not justification:
        return _err("Item name and justification are required.")
    try:
        cost = _money(cost_raw)
        qty = int(qty_raw)
        if qty < 1:
            raise ValueError
    except ValueError:
        return _err("Enter a valid cost and quantity.")

    pr = S4PurchaseRequest(
        requester_id=member.id,
        item_name=item_name,
        url=(form.get("url") or "").strip() or None,
        estimated_cost=cost,
        quantity=qty,
        justification=justification,
        status="pending",
    )
    db.add(pr)
    await db.commit()
    await db.refresh(pr)

    await _notify_approvers(db, "Purchase request",
                            f"{_display_name(member)} requested {qty}× {item_name} (${cost:.2f}).",
                            "/api/s4/purchases")

    return RedirectResponse(url="/api/s4/purchases", status_code=302)


@router.post("/purchases/{pr_id}/approve")
@require_auth
async def approve_purchase(request: Request, pr_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    pr = (await db.execute(select(S4PurchaseRequest).where(S4PurchaseRequest.id == pr_id))).scalar_one_or_none()
    if not pr:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    pr.status = "approved"
    pr.approved_by_id = member.id
    pr.approved_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse(url="/api/s4/purchases", status_code=302)


@router.post("/purchases/{pr_id}/deny")
@require_auth
async def deny_purchase(request: Request, pr_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    pr = (await db.execute(select(S4PurchaseRequest).where(S4PurchaseRequest.id == pr_id))).scalar_one_or_none()
    if not pr:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    form = await request.form()
    pr.status = "denied"
    pr.denial_reason = (form.get("denial_reason") or "").strip() or None
    await db.commit()
    return RedirectResponse(url="/api/s4/purchases", status_code=302)


@router.post("/purchases/{pr_id}/advance")
@require_auth
async def advance_purchase(request: Request, pr_id: int, db: AsyncSession = Depends(get_db)):
    """Advance an approved purchase: purchased → received (and into inventory if named)."""
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    pr = (await db.execute(select(S4PurchaseRequest).where(S4PurchaseRequest.id == pr_id))).scalar_one_or_none()
    if not pr:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    if pr.status == "approved":
        pr.status = "purchased"
        pr.purchased_at = datetime.utcnow()
    elif pr.status == "purchased":
        pr.status = "received"
        pr.received_at = datetime.utcnow()
        db.add(S4InventoryItem(
            name=pr.item_name, category="Purchased", description=pr.justification,
            source_type="purchase", source_purchase_id=pr.id, status="available",
        ))
    await db.commit()
    return RedirectResponse(url="/api/s4/purchases", status_code=302)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Equipment Donations
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/donations", response_class=HTMLResponse)
@require_auth
async def donations_page(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    can_manage = _can_view(user) or _can_approve(user, member)

    all_donations = (await db.execute(
        select(S4EquipmentDonation).order_by(desc(S4EquipmentDonation.created_at))
    )).scalars().all()
    my_donations = [d for d in all_donations if d.donor_id == (member.id if member else -1)]

    ids = {d.donor_id for d in all_donations} | {d.reviewed_by_id for d in all_donations}
    names = await _names_for(db, ids)

    return templates.TemplateResponse("pages/s4_donations.html", {
        "request": request,
        "user": user,
        "member": member,
        "can_manage": can_manage,
        "can_approve": _can_approve(user, member),
        "donations": all_donations if can_manage else my_donations,
        "names": names,
    })


@router.post("/donations")
@require_auth
async def submit_donation(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not member:
        return _denied()

    form = await request.form()
    item_name = (form.get("item_name") or "").strip()
    condition = (form.get("condition") or "Good").strip()
    qty_raw = (form.get("quantity") or "1").strip()

    def _err(msg: str):
        return HTMLResponse(f'<div class="s4-flash s4-err">{msg}</div>', status_code=400)

    if not item_name:
        return _err("Item name is required.")
    try:
        qty = int(qty_raw)
        if qty < 1:
            raise ValueError
    except ValueError:
        return _err("Enter a valid quantity.")

    dn = S4EquipmentDonation(
        donor_id=member.id,
        item_name=item_name,
        description=(form.get("description") or "").strip() or None,
        condition=condition,
        quantity=qty,
        status="submitted",
    )
    db.add(dn)
    await db.commit()
    await db.refresh(dn)

    await _notify_approvers(db, "Equipment donation",
                            f"{_display_name(member)} offered {qty}× {item_name} ({condition}).",
                            "/api/s4/donations")

    return RedirectResponse(url="/api/s4/donations", status_code=302)


@router.post("/donations/{dn_id}/accept")
@require_auth
async def accept_donation(request: Request, dn_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    dn = (await db.execute(select(S4EquipmentDonation).where(S4EquipmentDonation.id == dn_id))).scalar_one_or_none()
    if not dn:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    dn.status = "accepted_pending_dropoff"
    dn.reviewed_by_id = member.id
    dn.reviewed_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse(url="/api/s4/donations", status_code=302)


@router.post("/donations/{dn_id}/received")
@require_auth
async def receive_donation(request: Request, dn_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    dn = (await db.execute(select(S4EquipmentDonation).where(S4EquipmentDonation.id == dn_id))).scalar_one_or_none()
    if not dn:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    dn.status = "received"
    dn.received_at = datetime.utcnow()
    db.add(S4InventoryItem(
        name=dn.item_name, category="Donated", description=dn.description,
        condition=dn.condition, source_type="donation", source_donation_id=dn.id,
        status="available",
    ))
    await db.commit()
    return RedirectResponse(url="/api/s4/donations", status_code=302)


@router.post("/donations/{dn_id}/reject")
@require_auth
async def reject_donation(request: Request, dn_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    dn = (await db.execute(select(S4EquipmentDonation).where(S4EquipmentDonation.id == dn_id))).scalar_one_or_none()
    if not dn:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    dn.status = "rejected"
    dn.reviewed_by_id = member.id
    dn.reviewed_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse(url="/api/s4/donations", status_code=302)


# ─────────────────────────────────────────────────────────────────────────────
# 5. Inventory + Possession Log
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/inventory", response_class=HTMLResponse)
@require_auth
async def inventory_page(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)

    inventory = (await db.execute(
        select(S4InventoryItem).order_by(S4InventoryItem.name)
    )).scalars().all()
    checkouts = (await db.execute(
        select(S4Checkout).order_by(desc(S4Checkout.checked_out_at))
    )).scalars().all()

    ids = {c.member_id for c in checkouts} | {c.checked_out_by_id for c in checkouts} | {c.checked_in_by_id for c in checkouts}
    names = await _names_for(db, ids)

    return templates.TemplateResponse("pages/s4_inventory.html", {
        "request": request,
        "user": user,
        "can_approve": _can_approve(user, member),
        "inventory": inventory,
        "checkouts": checkouts,
        "names": names,
        "categories": S4_INVENTORY_CATEGORIES,
        "conditions": S4_CONDITIONS,
    })


@router.post("/inventory")
@require_auth
async def add_inventory_item(request: Request, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()

    form = await request.form()
    name = (form.get("name") or "").strip()
    category = (form.get("category") or "").strip()
    condition = (form.get("condition") or "Good").strip()

    def _err(msg: str):
        return HTMLResponse(f'<div class="s4-flash s4-err">{msg}</div>', status_code=400)

    if not name:
        return _err("Name is required.")
    if category not in S4_INVENTORY_CATEGORIES:
        return _err("Select a valid category.")
    if condition not in S4_CONDITIONS:
        return _err("Select a valid condition.")

    item = S4InventoryItem(
        name=name,
        category=category,
        description=(form.get("description") or "").strip() or None,
        condition=condition,
        location=(form.get("location") or "").strip() or None,
        status="available",
    )
    db.add(item)
    await db.flush()  # assign id so we can derive the serial
    item.serial_number = f"13LG-{item.id:08d}"
    await db.commit()
    await db.refresh(item)
    return RedirectResponse(url="/api/s4/inventory", status_code=302)


@router.post("/inventory/{item_id}/edit")
@require_auth
async def edit_inventory_item(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    form = await request.form()
    item.name = (form.get("name") or item.name).strip() or item.name
    cat = (form.get("category") or "").strip()
    if cat in S4_INVENTORY_CATEGORIES:
        item.category = cat
    item.description = (form.get("description") or "").strip() or None
    # serial_number is autogenerated and immutable.
    cond = (form.get("condition") or "").strip()
    if cond in S4_CONDITIONS:
        item.condition = cond
    item.location = (form.get("location") or "").strip() or None
    await db.commit()
    return RedirectResponse(url="/api/s4/inventory", status_code=302)


@router.post("/inventory/{item_id}/retire")
@require_auth
async def retire_inventory_item(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    item.status = "retired"
    await db.commit()
    return RedirectResponse(url="/api/s4/inventory", status_code=302)


@router.get("/inventory/{item_id}/qr", response_class=Response)
@require_auth
async def inventory_qr(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    qr_url = f"{get_settings().app_url}/api/s4/inventory/{item_id}/checkout"
    img = qrcode.make(qr_url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return Response(content=buf.read(), media_type="image/png")


@router.get("/inventory/{item_id}/label", response_class=HTMLResponse)
@require_auth
async def inventory_label(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    """Printable label: item name, autogenerated serial, and its QR code."""
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    return templates.TemplateResponse("pages/s4_label.html", {
        "request": request,
        "user": user,
        "item": item,
    })


@router.get("/inventory/{item_id}/checkout", response_class=HTMLResponse)
@require_auth
async def checkout_page(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    """Mobile-friendly checkout/check-in page (what a scanned QR lands on)."""
    user = get_current_user(request)
    if not _can_view(user):
        return _denied()
    member = await _current_member(request, db)
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    open_co = (await db.execute(
        select(S4Checkout).where(
            S4Checkout.item_id == item_id, S4Checkout.checked_in_at.is_(None),
        ).order_by(desc(S4Checkout.checked_out_at))
    )).scalars().first()

    members = await _active_members(db)
    names = {m.id: _display_name(m) for m in members}

    return templates.TemplateResponse("pages/s4_checkout.html", {
        "request": request,
        "user": user,
        "member": member,
        "item": item,
        "open_checkout": open_co,
        "members": members,
        "names": names,
        "can_approve": _can_approve(user, member),
    })


@router.post("/inventory/{item_id}/checkout")
@require_auth
async def checkout_item(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)

    form = await request.form()
    holder_raw = (form.get("member_id") or "").strip()
    if not holder_raw.isdigit():
        return HTMLResponse('<div class="s4-flash s4-err">Select who is taking the item.</div>', status_code=400)
    holder_id = int(holder_raw)

    co = S4Checkout(
        item_id=item_id, member_id=holder_id,
        checked_out_by_id=member.id, checked_out_at=datetime.utcnow(),
    )
    db.add(co)
    item.status = "checked_out"
    await db.commit()
    return RedirectResponse(url=f"/api/s4/inventory/{item_id}/checkout", status_code=302)


@router.post("/inventory/{item_id}/checkin")
@require_auth
async def checkin_item(request: Request, item_id: int, db: AsyncSession = Depends(get_db)):
    user = get_current_user(request)
    member = await _current_member(request, db)
    if not _can_approve(user, member):
        return _denied()
    item = (await db.execute(select(S4InventoryItem).where(S4InventoryItem.id == item_id))).scalar_one_or_none()
    if not item:
        return HTMLResponse("<h2>Not found</h2>", status_code=404)
    open_co = (await db.execute(
        select(S4Checkout).where(
            S4Checkout.item_id == item_id, S4Checkout.checked_in_at.is_(None),
        ).order_by(desc(S4Checkout.checked_out_at))
    )).scalars().first()
    if open_co:
        form = await request.form()
        open_co.checked_in_at = datetime.utcnow()
        open_co.checked_in_by_id = member.id
        open_co.return_condition = (form.get("return_condition") or "").strip() or None
    item.status = "available"
    await db.commit()
    return RedirectResponse(url=f"/api/s4/inventory/{item_id}/checkout", status_code=302)
