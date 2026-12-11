"""Promotions Dashboard — Time-in-Grade weighted roster for Command/S1."""

import logging
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app.auth import require_auth, get_current_user
from app.constants import COMMAND_ROLES, S1_ROLES
from app.services import ranks as _ranks
from app import database
from app.models.member import Member
from app.models.rank_history import RankHistory
from app.models.promotion_stage import PromotionStage, OFFICER_GRADES
from app.models.events import Event, EventRSVP
from app.models.training import MemberTradoc, TradocItem

log = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

# ─── Rank ordering (low → high) ──────────────────────────────────────────────
# Sourced from the ranks service (DB-backed SSoT). Accessed via functions so
# each request reads the live table (falls back to constants if empty).

def _rank_order() -> list[str]:
    return _ranks.ordered_grades()


def _rank_index() -> dict[str, int]:
    return _ranks.index_map()


def _allowed_rank_changes(current_rank: str) -> list[tuple[str, str]]:
    """Return list of (grade, display_label) the member could be changed to (all ranks except current)."""
    abbr = _ranks.abbr_map(); title = _ranks.title_map()
    choices = []
    for r in _rank_order():
        if r == current_rank:
            continue
        choices.append((r, f"{abbr.get(r, r)} — {title.get(r, '')}"))
    return choices


def _has_access(user: dict) -> bool:
    roles = set(user.get("roles", []))
    return bool(roles & (COMMAND_ROLES | S1_ROLES))


def _derive_action_type(from_rank: Optional[str], to_rank: str) -> str:
    """Classify a staged rank change.

    - 'patch'     : recruit graduation (E-1 -> anything but E-1)
    - 'demotion'  : target ranks below current
    - 'promotion' : everything else (incl. enlisted-rank-up and officer commission)
    """
    if from_rank == "E-1" and to_rank != "E-1":
        return "patch"
    from_idx = _rank_index().get(from_rank, -1)
    to_idx = _rank_index().get(to_rank, -1)
    if to_idx < from_idx:
        return "demotion"
    return "promotion"


def _action_label(action_type: str) -> str:
    return {"promotion": "Promotion", "patch": "Patch", "demotion": "Demotion"}.get(
        action_type, action_type.title()
    )


def _parse_target_date(raw: Optional[str]) -> Optional[date]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _format_tig(days: int) -> str:
    """Human-readable time-in-grade from day count."""
    if days < 0:
        return "—"
    years = days // 365
    remaining = days % 365
    months = remaining // 30
    d = remaining % 30
    parts = []
    if years:
        parts.append(f"{years}y")
    if months:
        parts.append(f"{months}m")
    parts.append(f"{d}d")
    return " ".join(parts)


@router.get("/api/s1/promotions", response_class=HTMLResponse)
@require_auth
async def promotions_dashboard(request: Request):
    """Render the Promotions dashboard."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    today = date.today()

    async with database.async_session() as db:
        # Get all active + recruit members
        result = await db.execute(
            select(Member).where(
                Member.status.in_(("active", "recruit")),
                Member.rank_grade.isnot(None),
            )
        )
        members = result.scalars().all()

        # Get most recent rank_history entry per member for last promotion date
        rh_result = await db.execute(
            select(RankHistory)
        )
        all_history = rh_result.scalars().all()

        # Active staged rows (planned for an upcoming formation)
        stage_result = await db.execute(
            select(PromotionStage).where(PromotionStage.status == "staged")
        )
        staged_objs = stage_result.scalars().all()
        member_lookup = {m.id: m for m in members}

        # Upcoming FTX + attending RSVPs (for the "FTX RSVP only" filter)
        ftx = (await db.execute(
            select(Event).where(
                Event.category == "ftx",
                Event.date_start >= today,
                Event.status == "active",
            ).order_by(Event.date_start).limit(1)
        )).scalar_one_or_none()
        attending_ids = set()
        if ftx:
            attending_ids = set((await db.execute(
                select(EventRSVP.member_id).where(EventRSVP.event_id == ftx.id, EventRSVP.status == "attending")
            )).scalars().all())

        # TRADOC progress: required = non-optional, non-archived items
        req_items = (await db.execute(
            select(TradocItem.id, TradocItem.block, TradocItem.block_name, TradocItem.name)
            .where(TradocItem.optional.is_(False), TradocItem.archived.is_(False))
            .order_by(TradocItem.block, TradocItem.sort_order)
        )).all()
        required_ids = {r[0] for r in req_items}
        tradoc_total = len(required_ids)
        # Ordered block structure (for per-block progress visuals)
        tradoc_blocks = []
        _cur = None
        for iid, block, bname, iname in req_items:
            label = bname or f"Block {block}"
            if _cur is None or _cur["name"] != label:
                _cur = {"name": label, "items": []}
                tradoc_blocks.append(_cur)
            _cur["items"].append({"id": iid, "name": iname})
        # Done items per member (set of item ids)
        done_by_member = {}
        if required_ids:
            for mid, iid in (await db.execute(
                select(MemberTradoc.member_id, MemberTradoc.item_id)
                .where(MemberTradoc.item_id.in_(required_ids))
            )).all():
                done_by_member.setdefault(mid, set()).add(iid)

        # Promotion-point totals per member (lifetime + since last promotion)
        from app.services.ribbon_points import compute_member_points
        points_by_member: dict[int, tuple[int, int]] = {}
        for m in members:
            try:
                pb = await compute_member_points(db, m.id, m.join_date)
                points_by_member[m.id] = (pb.lifetime, pb.since_last_promotion)
            except Exception:
                points_by_member[m.id] = (0, 0)

    # Build lookup: member_id → most recent promotion date
    last_promo: dict[int, date] = {}
    for rh in all_history:
        eff = rh.effective_date.date() if isinstance(rh.effective_date, datetime) else rh.effective_date
        if rh.member_id not in last_promo or eff > last_promo[rh.member_id]:
            last_promo[rh.member_id] = eff

    rows = []
    for m in members:
        promo_date = last_promo.get(m.id)
        # Fall back to patch_date if no promotion history
        if not promo_date:
            promo_date = m.patch_date

        if promo_date:
            tig_days = (today - promo_date).days
        else:
            tig_days = -1  # unknown

        # Non-promotable check
        non_promotable = False
        np_reason = None
        if m.non_promotable_until and m.non_promotable_until >= today:
            non_promotable = True
            np_reason = m.non_promotable_reason or "Non-promotable hold"

        rows.append({
            "id": m.id,
            "rank_grade": m.rank_grade,
            "rank_abbr": _ranks.abbr_map().get(m.rank_grade, m.rank_grade or "—"),
            "rank_index": _rank_index().get(m.rank_grade, 99),
            "last_name": m.last_name or "",
            "first_name": m.first_name or "",
            "callsign": m.callsign or "—",
            "promo_date": promo_date,
            "promo_date_str": promo_date.strftime("%Y-%m-%d") if promo_date else "—",
            "tig_days": tig_days,
            "tig_display": _format_tig(tig_days) if tig_days >= 0 else "Unknown",
            "non_promotable": non_promotable,
            "np_reason": np_reason,
            "allowed_ranks": _allowed_rank_changes(m.rank_grade),
            "points_lifetime": points_by_member.get(m.id, (0, 0))[0],
            "points_since_promo": points_by_member.get(m.id, (0, 0))[1],
            "status": m.status,
            "is_recruit": m.patch_date is None,
            "join_date_str": m.join_date.strftime("%Y-%m-%d") if m.join_date else "—",
            "ftx_count": m.ftx_count or 0,
            "tradoc_done": len(done_by_member.get(m.id, set())),
            "tradoc_total": tradoc_total,
            "tradoc": [
                {
                    "name": blk["name"],
                    "done": sum(1 for it in blk["items"] if it["id"] in done_by_member.get(m.id, set())),
                    "total": len(blk["items"]),
                    "items": [{"name": it["name"], "done": it["id"] in done_by_member.get(m.id, set())} for it in blk["items"]],
                }
                for blk in tradoc_blocks
            ],
            "rsvp_attending": m.id in attending_ids,
        })

    # Default sort: highest TIG first
    rows.sort(key=lambda r: (-r["tig_days"], r["rank_index"], r["last_name"]))

    # Build staged-panel rows (member may have left active/recruit set — resolve lazily)
    staged_member_ids = {s.member_id for s in staged_objs}
    missing_ids = staged_member_ids - set(member_lookup.keys())
    if missing_ids:
        async with database.async_session() as db2:
            extra = await db2.execute(
                select(Member).where(Member.id.in_(missing_ids))
            )
            for m in extra.scalars().all():
                member_lookup[m.id] = m

    staged_rows = []
    for s in staged_objs:
        m = member_lookup.get(s.member_id)
        staged_rows.append({
            "id": s.id,
            "member_id": s.member_id,
            "last_name": (m.last_name if m else "") or "",
            "first_name": (m.first_name if m else "") or "",
            "callsign": (m.callsign if m else None) or "—",
            "from_rank": s.from_rank,
            "from_abbr": _ranks.abbr_map().get(s.from_rank, s.from_rank or "—"),
            "to_rank": s.to_rank,
            "to_abbr": _ranks.abbr_map().get(s.to_rank, s.to_rank),
            "action_type": s.action_type,
            "action_label": _action_label(s.action_type),
            "is_officer": s.is_officer,
            "target_date": s.target_date,
            "target_date_str": s.target_date.strftime("%Y-%m-%d") if s.target_date else "—",
            "notes": s.notes or "",
            "allowed_ranks": _allowed_rank_changes(s.from_rank or ""),
        })
    # Lowest rank first, then ascend — formation order, not manual placement.
    staged_rows.sort(key=lambda r: (
        _rank_index().get(r["to_rank"], 99), r["last_name"], r["first_name"]
    ))

    # Optional filter: show only members RSVP'd attending to the upcoming FTX
    filter_ftx = request.query_params.get("ftx") == "1"
    if filter_ftx:
        rows = [r for r in rows if r["rsvp_attending"]]

    recruit_rows = [r for r in rows if r["is_recruit"]]
    patched_rows = [r for r in rows if not r["is_recruit"]]

    return templates.TemplateResponse("pages/promotions.html", {
        "request": request,
        "user": user,
        "rows": rows,
        "recruit_rows": recruit_rows,
        "patched_rows": patched_rows,
        "staged_rows": staged_rows,
        "today": today,
        "ftx": ftx,
        "ftx_title": ftx.title if ftx else None,
        "ftx_date": ftx.date_start.strftime("%a %b %d") if ftx else None,
        "filter_ftx": filter_ftx,
    })


@router.post("/api/s1/promotions/promote", response_class=HTMLResponse)
@require_auth
async def promote_member(request: Request):
    """Execute a promotion."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    form = await request.form()
    member_id = int(form.get("member_id", 0))
    new_rank = form.get("new_rank", "").strip()

    if not member_id or not new_rank:
        raise HTTPException(400, "Missing member_id or new_rank")

    if new_rank not in _rank_index():
        raise HTTPException(400, f"Invalid rank: {new_rank}")

    async with database.async_session() as db:
        result = await db.execute(select(Member).where(Member.id == member_id))
        member = result.scalar_one_or_none()
        if not member:
            raise HTTPException(404, "Member not found")

        old_rank = member.rank_grade

        today = date.today()
        old_idx = _rank_index().get(old_rank, -1)
        new_idx = _rank_index().get(new_rank, -1)
        is_promotion = new_idx > old_idx
        action_word = "Promoted" if is_promotion else "Demoted"

        # Check non-promotable hold (only blocks promotions, not demotions)
        if is_promotion and member.non_promotable_until and member.non_promotable_until >= today:
            raise HTTPException(400, f"Member is non-promotable until {member.non_promotable_until}")

        # Execute rank change
        member.rank_grade = new_rank

        # Auto-patch: E-1 → E-2+ sets patch_date and status
        if old_rank == "E-1" and new_rank != "E-1":
            if not member.patch_date:
                member.patch_date = today
            if member.status == "recruit":
                member.status = "active"

        # Log to rank_history
        db.add(RankHistory(
            member_id=member_id,
            old_rank=old_rank,
            new_rank=new_rank,
            changed_by=user.get("username", "unknown"),
            notes=f"{action_word} via Promotions Dashboard",
            effective_date=datetime.utcnow(),
        ))

        # Sync NC rank group and display name
        if member.nc_username:
            from app.routes.member_edit import _sync_rank_group, _sync_nc_displayname
            await _sync_rank_group(member.nc_username, new_rank)
            await _sync_nc_displayname(member.nc_username, member.display_name)

        await db.commit()

        log.info(f"{action_word} {member.first_name} {member.last_name} from {old_rank} → {new_rank} by {user.get('username')}")

    new_abbr = _ranks.abbr_map().get(new_rank, new_rank)
    old_abbr = _ranks.abbr_map().get(old_rank, old_rank)
    action_label = "promoted" if _rank_index().get(new_rank, -1) > _rank_index().get(old_rank, -1) else "changed"

    return HTMLResponse(
        content=f'<div id="promo-toast" class="toast success">✅ {old_abbr} {member.last_name} {action_label} to {new_abbr}</div>',
        headers={"HX-Trigger": "promotionDone"},
    )


@router.post("/api/s1/promotions/batch-promote", response_class=HTMLResponse)
@require_auth
async def batch_promote(request: Request):
    """Execute multiple promotions at once."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    form = await request.form()
    # Expect pairs: member_ids[] and new_ranks[] (parallel arrays)
    raw_pairs = form.get("promotions", "").strip()
    if not raw_pairs:
        return HTMLResponse(
            '<div class="toast error">❌ No promotions selected.</div>'
        )

    import json
    try:
        pairs = json.loads(raw_pairs)
    except Exception:
        return HTMLResponse('<div class="toast error">❌ Invalid data.</div>')

    results = []
    errors = []
    today = date.today()
    username = user.get("username", "unknown")
    # Defer NC OCS writes until AFTER the DB commit. Doing them inside the loop
    # (before the single commit) meant a mid-loop failure rolled back every DB
    # rank change while NC already reflected the new rank for earlier members
    # — NC/DB drift. Accumulate here, sync post-commit (idempotent + retryable).
    nc_syncs = []  # list of (nc_username, new_rank, display_name)

    async with database.async_session() as db:
        for p in pairs:
            mid = int(p.get("member_id", 0))
            new_rank = p.get("new_rank", "").strip()
            if not mid or not new_rank or new_rank not in _rank_index():
                errors.append(f"Invalid entry: member {mid}")
                continue

            result = await db.execute(select(Member).where(Member.id == mid))
            member = result.scalar_one_or_none()
            if not member:
                errors.append(f"Member {mid} not found")
                continue

            old_rank = member.rank_grade
            old_idx = _rank_index().get(old_rank, -1)
            new_idx = _rank_index().get(new_rank, -1)
            is_promo = new_idx > old_idx

            if is_promo and member.non_promotable_until and member.non_promotable_until >= today:
                errors.append(f"{member.last_name}: non-promotable hold")
                continue

            member.rank_grade = new_rank

            # Auto-patch: E-1 → E-2+ sets patch_date and status
            if old_rank == "E-1" and new_rank != "E-1":
                if not member.patch_date:
                    member.patch_date = today
                if member.status == "recruit":
                    member.status = "active"

            action_word = "Promoted" if is_promo else "Demoted"
            db.add(RankHistory(
                member_id=mid,
                old_rank=old_rank,
                new_rank=new_rank,
                changed_by=username,
                notes=f"{action_word} via Batch Rank Change",
                effective_date=datetime.utcnow(),
            ))

            if member.nc_username:
                nc_syncs.append((member.nc_username, new_rank, member.display_name))

            results.append(f"{_ranks.abbr_map().get(old_rank, old_rank)} {member.last_name} → {_ranks.abbr_map().get(new_rank, new_rank)}")
            log.info(f"Batch {action_word.lower()} {member.first_name} {member.last_name} from {old_rank} → {new_rank} by {username}")

        await db.commit()

    # DB is durably committed — now push NC group/display-name changes. A
    # failure here logs but no longer corrupts the committed DB state.
    if nc_syncs:
        from app.routes.member_edit import _sync_rank_group, _sync_nc_displayname
        for nc_username, new_rank, display_name in nc_syncs:
            try:
                await _sync_rank_group(nc_username, new_rank)
                await _sync_nc_displayname(nc_username, display_name)
            except Exception as e:
                log.error(f"Post-commit NC sync failed for {nc_username}: {e}")

    parts = []
    if results:
        parts.append(f"✅ {len(results)} rank change(s): " + ", ".join(results))
    if errors:
        parts.append(f"⚠️ {len(errors)} error(s): " + ", ".join(errors))

    return HTMLResponse(
        content=f'<div id="promo-toast" class="toast success">{"<br>".join(parts)}</div>',
        headers={"HX-Trigger": "promotionDone"},
    )

# ─── Staged Promotions / Patching (FTX formation workflow) ───────────────────


async def _execute_promote(db, member: Member, new_rank: str, username: str, notes: str):
    """Execute the real rank change — mirrors promote_member() exactly.

    Sets rank_grade, auto-patches recruits (E-1 -> non-E-1), logs RankHistory,
    and syncs NC rank group + display name. Caller owns the db session/commit.
    """
    old_rank = member.rank_grade
    today = date.today()

    member.rank_grade = new_rank

    # Auto-patch: E-1 -> E-2+ sets patch_date and status
    if old_rank == "E-1" and new_rank != "E-1":
        if not member.patch_date:
            member.patch_date = today
        if member.status == "recruit":
            member.status = "active"

    db.add(RankHistory(
        member_id=member.id,
        old_rank=old_rank,
        new_rank=new_rank,
        changed_by=username,
        notes=notes,
        effective_date=datetime.utcnow(),
    ))

    if member.nc_username:
        from app.routes.member_edit import _sync_rank_group, _sync_nc_displayname
        await _sync_rank_group(member.nc_username, new_rank)
        await _sync_nc_displayname(member.nc_username, member.display_name)


@router.post("/api/s1/promotions/stage", response_class=HTMLResponse)
@require_auth
async def stage_promotion(request: Request):
    """Stage a planned rank change for an upcoming FTX/formation."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    form = await request.form()
    member_id = int(form.get("member_id", 0) or 0)
    to_rank = form.get("to_rank", "").strip()
    notes = (form.get("notes", "") or "").strip() or None
    target_date = _parse_target_date(form.get("target_date"))

    if not member_id or not to_rank:
        return HTMLResponse('<div class="toast error">❌ Missing member or target rank.</div>')
    if to_rank not in _rank_index():
        return HTMLResponse(f'<div class="toast error">❌ Invalid rank: {to_rank}</div>')

    today = date.today()
    username = user.get("username", "unknown")

    async with database.async_session() as db:
        result = await db.execute(select(Member).where(Member.id == member_id))
        member = result.scalar_one_or_none()
        if not member:
            return HTMLResponse('<div class="toast error">❌ Member not found.</div>')

        from_rank = member.rank_grade
        if to_rank == from_rank:
            return HTMLResponse('<div class="toast error">❌ Target rank matches current rank.</div>')

        action_type = _derive_action_type(from_rank, to_rank)
        is_officer = to_rank in OFFICER_GRADES

        # Block staging promotions for members on a non-promotable hold
        if action_type in ("promotion", "patch") and member.non_promotable_until and member.non_promotable_until >= today:
            return HTMLResponse(
                f'<div class="toast error">❌ {member.last_name} is non-promotable until {member.non_promotable_until}.</div>'
            )

        # Update existing active staged row instead of duplicating
        existing_q = await db.execute(
            select(PromotionStage).where(
                PromotionStage.member_id == member_id,
                PromotionStage.status == "staged",
            )
        )
        stage = existing_q.scalar_one_or_none()
        if stage:
            stage.from_rank = from_rank
            stage.to_rank = to_rank
            stage.action_type = action_type
            stage.is_officer = is_officer
            stage.target_date = target_date
            stage.notes = notes
            stage.staged_by = username
            stage.staged_at = datetime.utcnow()
            verb = "updated"
        else:
            db.add(PromotionStage(
                member_id=member_id,
                from_rank=from_rank,
                to_rank=to_rank,
                action_type=action_type,
                is_officer=is_officer,
                status="staged",
                target_date=target_date,
                notes=notes,
                staged_by=username,
                staged_at=datetime.utcnow(),
            ))
            verb = "staged"

        await db.commit()

    to_abbr = _ranks.abbr_map().get(to_rank, to_rank)
    from_abbr = _ranks.abbr_map().get(from_rank, from_rank or "—")
    label = _action_label(action_type)
    return HTMLResponse(
        content=f'<div id="promo-toast" class="toast success">📋 {label} {verb}: {from_abbr} {member.last_name} → {to_abbr}</div>',
        headers={"HX-Trigger": "promotionStaged"},
    )


@router.post("/api/s1/promotions/stage/{stage_id}/remove", response_class=HTMLResponse)
@require_auth
async def remove_stage(request: Request, stage_id: int):
    """Cancel a staged row (the no-show / scrub case)."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    async with database.async_session() as db:
        result = await db.execute(select(PromotionStage).where(PromotionStage.id == stage_id))
        stage = result.scalar_one_or_none()
        if not stage:
            return HTMLResponse('<div class="toast error">❌ Staged entry not found.</div>')
        if stage.status != "staged":
            return HTMLResponse('<div class="toast error">❌ Entry already finalized/cancelled.</div>')
        stage.status = "cancelled"
        await db.commit()

    return HTMLResponse(
        content='<div id="promo-toast" class="toast success">🗑️ Removed from formation.</div>',
        headers={"HX-Trigger": "promotionStaged"},
    )


@router.post("/api/s1/promotions/stage/{stage_id}/edit", response_class=HTMLResponse)
@require_auth
async def edit_stage(request: Request, stage_id: int):
    """Change the target rank on a staged row (recomputes action_type/is_officer)."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    form = await request.form()
    to_rank = form.get("to_rank", "").strip()
    if not to_rank or to_rank not in _rank_index():
        return HTMLResponse(f'<div class="toast error">❌ Invalid rank: {to_rank}</div>')

    async with database.async_session() as db:
        result = await db.execute(select(PromotionStage).where(PromotionStage.id == stage_id))
        stage = result.scalar_one_or_none()
        if not stage:
            return HTMLResponse('<div class="toast error">❌ Staged entry not found.</div>')
        if stage.status != "staged":
            return HTMLResponse('<div class="toast error">❌ Entry already finalized/cancelled.</div>')

        stage.to_rank = to_rank
        stage.action_type = _derive_action_type(stage.from_rank, to_rank)
        stage.is_officer = to_rank in OFFICER_GRADES
        stage.staged_by = user.get("username", "unknown")
        stage.staged_at = datetime.utcnow()
        await db.commit()

    to_abbr = _ranks.abbr_map().get(to_rank, to_rank)
    return HTMLResponse(
        content=f'<div id="promo-toast" class="toast success">✏️ Updated target → {to_abbr}</div>',
        headers={"HX-Trigger": "promotionStaged"},
    )


@router.post("/api/s1/promotions/finalize", response_class=HTMLResponse)
@require_auth
async def finalize_staged(request: Request):
    """Execute all status='staged' rows (optionally filtered by target_date).

    Runs the exact promote logic (rank_grade, auto-patch, RankHistory, NC sync)
    for each, marks the stage row finalized. Skips + reports non-promotable or
    missing members.
    """
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    form = await request.form()
    target_date = _parse_target_date(form.get("target_date"))

    today = date.today()
    username = user.get("username", "unknown")
    successes = []
    errors = []

    async with database.async_session() as db:
        q = select(PromotionStage).where(PromotionStage.status == "staged")
        if target_date is not None:
            q = q.where(PromotionStage.target_date == target_date)
        result = await db.execute(q)
        stages = result.scalars().all()

        if not stages:
            return HTMLResponse('<div class="toast error">❌ No staged rank changes to finalize.</div>')

        for stage in stages:
            m_result = await db.execute(select(Member).where(Member.id == stage.member_id))
            member = m_result.scalar_one_or_none()
            if not member:
                errors.append(f"member #{stage.member_id} missing")
                continue

            # Re-check non-promotable hold at finalize time (only for promotions/patches)
            if stage.action_type in ("promotion", "patch") and member.non_promotable_until and member.non_promotable_until >= today:
                errors.append(f"{member.last_name}: non-promotable hold")
                continue

            try:
                await _execute_promote(
                    db, member, stage.to_rank, username,
                    notes=f"{_action_label(stage.action_type)} finalized at formation",
                )
            except Exception as exc:  # noqa: BLE001
                log.exception("Finalize failed for stage %s", stage.id)
                errors.append(f"{member.last_name}: {exc}")
                continue

            stage.status = "finalized"
            stage.finalized_by = username
            stage.finalized_at = datetime.utcnow()
            successes.append(
                f"{_ranks.abbr_map().get(stage.from_rank, stage.from_rank or '—')} {member.last_name} → {_ranks.abbr_map().get(stage.to_rank, stage.to_rank)}"
            )
            log.info("Finalized stage %s: %s %s -> %s by %s",
                     stage.id, member.last_name, stage.from_rank, stage.to_rank, username)

        await db.commit()

    parts = []
    if successes:
        parts.append(f"✅ {len(successes)} finalized: " + ", ".join(successes))
    if errors:
        parts.append(f"⚠️ {len(errors)} skipped: " + ", ".join(errors))

    return HTMLResponse(
        content=f'<div id="promo-toast" class="toast success">{"<br>".join(parts)}</div>',
        headers={"HX-Trigger": "promotionDone"},
    )


@router.get("/api/s1/promotions/export", response_class=HTMLResponse)
@require_auth
async def export_formation(request: Request):
    """Print-friendly formation sheet of all staged rows + conditional oath text."""
    user = get_current_user(request)
    if not _has_access(user):
        return HTMLResponse("<h2>Access Denied</h2>", status_code=403)

    async with database.async_session() as db:
        result = await db.execute(
            select(PromotionStage).where(PromotionStage.status == "staged")
        )
        stages = result.scalars().all()

        member_ids = {s.member_id for s in stages}
        members_by_id = {}
        if member_ids:
            m_result = await db.execute(select(Member).where(Member.id.in_(member_ids)))
            members_by_id = {m.id: m for m in m_result.scalars().all()}

    formation_dates = sorted({s.target_date for s in stages if s.target_date})
    if len(formation_dates) == 1:
        formation_date_str = formation_dates[0].strftime("%A, %B %d, %Y")
    elif formation_dates:
        formation_date_str = ", ".join(d.strftime("%Y-%m-%d") for d in formation_dates)
    else:
        formation_date_str = "TBD"

    rows = []
    show_enlisted_oath = False
    show_officer_oath = False
    for s in stages:
        m = members_by_id.get(s.member_id)
        rows.append({
            "last_name": (m.last_name if m else "") or "",
            "first_name": (m.first_name if m else "") or "",
            "callsign": (m.callsign if m else None) or "—",
            "from_abbr": _ranks.abbr_map().get(s.from_rank, s.from_rank or "—"),
            "to_abbr": _ranks.abbr_map().get(s.to_rank, s.to_rank),
            "to_title": _ranks.title_map().get(s.to_rank, ""),
            "to_rank": s.to_rank,
            "action_label": _action_label(s.action_type),
            "action_type": s.action_type,
            "is_officer": s.is_officer,
            "notes": s.notes or "",
        })
        if s.is_officer:
            show_officer_oath = True
        # Enlisted oath: any patch OR any enlisted (E-*/W-*) promotion
        if s.action_type == "patch":
            show_enlisted_oath = True
        elif (not s.is_officer) and (s.to_rank or "").split("-")[0] in ("E", "W"):
            show_enlisted_oath = True

    # Lowest rank first, then ascend — same order as the staged panel.
    rows.sort(key=lambda r: (
        _rank_index().get(r["to_rank"], 99), r["last_name"], r["first_name"]
    ))

    return templates.TemplateResponse("pages/promotion_formation.html", {
        "request": request,
        "user": user,
        "rows": rows,
        "formation_date_str": formation_date_str,
        "show_enlisted_oath": show_enlisted_oath,
        "show_officer_oath": show_officer_oath,
    })
