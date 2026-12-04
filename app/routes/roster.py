"""Roster directory — PP-023. RBAC-filtered views."""

from datetime import date, datetime

from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession
import httpx

from app.auth import require_auth, get_current_user
from app.database import get_db
from app.models.member import Member
from config import get_settings

router = APIRouter(prefix="/roster", tags=["roster"])
templates = Jinja2Templates(directory="app/templates")

from zoneinfo import ZoneInfo
_tz_central = ZoneInfo("America/Chicago")
_tz_utc = ZoneInfo("UTC")

def _timestamp_fmt(epoch_secs):
    try:
        utc_dt = datetime.fromtimestamp(int(epoch_secs), tz=_tz_utc)
        local_dt = utc_dt.astimezone(_tz_central)
        tz_abbr = local_dt.strftime("%Z")  # CST or CDT
        return local_dt.strftime(f"%d %b %Y %H%M {tz_abbr}")
    except Exception:
        return "Unknown"
templates.env.filters["timestamp_fmt"] = _timestamp_fmt

# RANK_ORDER now sourced from the ranks service (was a drifted local copy
# missing E-8M, W-3..W-5). Use _ranks.order_map().

from app.constants import TEAM_ORDER
from app.services import ranks as _ranks

# Portal role → NC group name → team name mapping for filtering
ROLE_TO_TEAM = {
    "team_hq": "Headquarters",
    "team_alpha": "Aquila",  # North zone renamed Alpha→Aquila 2026-07-21 (NC group still team_alpha)
    "team_bravo": "Bravo",
    "team_charlie": "Charlie",
    "team_delta": "Delta",
    "team_echo": "Echo",
    "team_foxtrot": "Foxtrot",
}

# S-shop billet substrings to match
ROLE_TO_SHOP = {
    "s1": "S1",
    "s2": "S2",
    "s3": "S3",
    "s4": "S4",
    "s5": "S5",
    "s6": "S6",
}

# Roles that can see the full roster
FULL_ROSTER_ROLES = {"admin", "command", "leader", "officer", "nco", "s1"}

# Cache NC usernames (refreshed each request for now — could cache w/ TTL later)
import time as _time
_nc_cache: dict = {"data": {}, "ts": 0}
_NC_CACHE_TTL = 300  # 5 minutes

async def _fetch_nc_users() -> dict:
    if _time.time() - _nc_cache["ts"] < _NC_CACHE_TTL and _nc_cache["data"]:
        return _nc_cache["data"]
    """Fetch all NC usernames + last login via the provisioning API.
    
    Returns dict of {username: last_login_epoch_ms} for accounts that exist.
    """
    settings = get_settings()
    try:
        async with httpx.AsyncClient() as client:
            # Get user list
            r = await client.get(
                f"{settings.nc_url}/ocs/v2.php/cloud/users",
                auth=(settings.nc_api_user, settings.nc_api_password),
                headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                timeout=10,
            )
            r.raise_for_status()
            data = r.json().get("ocs", {}).get("data", {})
            users = data.get("users", []) if isinstance(data, dict) else data

            # Fetch last login for each user (batch)
            result = {}
            for username in users:
                try:
                    ur = await client.get(
                        f"{settings.nc_url}/ocs/v2.php/cloud/users/{username}",
                        auth=(settings.nc_api_user, settings.nc_api_password),
                        headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                        timeout=5,
                    )
                    ur.raise_for_status()
                    udata = ur.json().get("ocs", {}).get("data", {})
                    result[username] = udata.get("lastLogin", 0)
                except Exception:
                    result[username] = 0
            _nc_cache["data"] = result
            _nc_cache["ts"] = _time.time()
            return result
    except Exception:
        return {}


def _get_user_team(roles: set) -> str | None:
    """Extract the user's team from their portal roles."""
    for role, team in ROLE_TO_TEAM.items():
        if role in roles:
            return team
    return None


def _get_user_shops(roles: set) -> list[str]:
    """Extract shop prefixes the user belongs to."""
    shops = []
    for role, prefix in ROLE_TO_SHOP.items():
        if role in roles:
            shops.append(prefix)
    return shops


@router.get("")
@require_auth
async def roster_list(request: Request, db: AsyncSession = Depends(get_db)):
    """Roster view — full for leadership, team+shop scoped for everyone else."""
    user = get_current_user(request)
    user_roles = set(user.get("roles", []))

    can_see_full = bool(user_roles & FULL_ROSTER_ROLES)
    can_see_pii = bool(user_roles & {"admin", "command", "leader", "officer", "nco", "s1"})

    # Roster tabs: active (default), inactive, blacklist
    show_tab = request.query_params.get("show", "active")
    if show_tab not in ("active", "inactive", "blacklist"):
        show_tab = "active"

    # Build query based on tab
    if show_tab == "inactive" and can_see_full:
        query = select(Member).where(Member.status.in_(["inactive", "separated"]))
    elif show_tab == "blacklist" and can_see_full:
        query = select(Member).where(Member.status == "blacklisted")
    else:
        show_tab = "active"
        query = select(Member).where(Member.status.in_(["active", "recruit"]))

    if can_see_full:
        # Leadership sees everything
        view_scope = "full"
        page_title = "Personnel Roster"
    else:
        # Everyone else sees their team + anyone in their shop(s)
        user_team = _get_user_team(user_roles)
        user_shops = _get_user_shops(user_roles)

        filters = []
        scope_parts = []

        if user_team:
            filters.append(Member.team == user_team)
            scope_parts.append(f"{user_team} team")

        for shop_prefix in user_shops:
            filters.append(Member.primary_billet.ilike(f"%{shop_prefix}%"))
            scope_parts.append(f"{shop_prefix} shop")

        # Always include self
        filters.append(Member.nc_username == user["username"])

        if filters:
            query = query.where(or_(*filters))

        view_scope = " and ".join(scope_parts) if scope_parts else "assigned personnel"
        page_title = "My Roster"

    result = await db.execute(query)
    members = result.scalars().all()

    # View mode: "team" (geo teams, default), "element" (HQ + fireteams org chart), or "shops" (S-shops)
    view_mode = request.query_params.get("view", "element")
    if view_mode not in ("team", "element", "shops"):
        view_mode = "element"

    # Leadership sort priority within each team
    def _leader_priority(title: str, is_element_view: bool = False) -> int:
        t = (title or "").lower()
        if is_element_view:
            # Element view: command staff at top of HQ section
            if "commanding officer" in t: return 0
            if "executive officer" in t: return 1
            if "first sergeant" in t: return 2
            if "platoon sergeant" in t or "training nco" in t: return 3
        # Team view (and element fireteam sections): TL/ATL first, then by rank
        if "team leader" in t and "assistant" not in t: return 10
        if "assistant team leader" in t: return 11
        return 50

    def _sort_key(m, team_name=""):
        title = (m.leadership_title or "").strip()
        rank_val = _ranks.order_map().get(m.rank_grade or "E-1", 0)
        is_element = view_mode == "element" and team_name == "Headquarters"
        prio = _leader_priority(title, is_element_view=is_element)
        return (prio, -rank_val)

    # Group by team and sort
    teams = {}
    for m in members:
        team = m.team or "Unassigned"
        if team not in teams:
            teams[team] = []
        teams[team].append(m)

    # In "element" view, pull HQ members into a separate Headquarters section
    hq_members = []
    if view_mode == "element":
        hq_members = [m for m in members if getattr(m, "is_hq", False)]
        hq_members.sort(key=lambda m: _sort_key(m, "Headquarters"))
        # Remove HQ members from their geo teams so they don't appear twice
        for team_name in list(teams.keys()):
            teams[team_name] = [m for m in teams[team_name] if not getattr(m, "is_hq", False)]
            if not teams[team_name]:
                del teams[team_name]

    from app.services import teams as _teams
    _all_team_meta = await _teams.all_teams(include_archived=True)
    _team_order = {t.name: t.sort_order for t in _all_team_meta}
    sorted_teams = sorted(teams.items(), key=lambda t: _team_order.get(t[0], 99))

    for team_name, team_members in sorted_teams:
        team_members.sort(key=lambda m, tn=team_name: _sort_key(m, tn))

    # Build shop grouping for "shops" view
    shops_data = []
    if view_mode == "shops":
        # Shop definitions: (prefix, full name, emoji, reports_to)
        SHOP_DEFS = [
            ("S1", "S1 — Administration", "📋", "SFC Eastman (Dizz)"),
            ("S2", "S2 — Intelligence & Security", "🔍", "1LT Kavadas (Cav)"),
            ("S3", "S3 — Training & Ops", "🎯", "N/A (XO is S3)"),
            ("S4", "S4 — Logistics", "📦", "1SG Camp (Kenobi)"),
            ("S5", "S5 — Medical", "🏥", "SFC Eastman (Dizz)"),
            ("S6", "S6 — Communications", "📡", "SFC Eastman (Dizz)"),
        ]

        for prefix, shop_name, emoji, reports_to in SHOP_DEFS:
            shop_lead = None
            shop_members = []
            for m in members:
                billet = m.primary_billet or ""
                # Check each comma-separated billet individually
                individual_billets = [b.strip() for b in billet.split(",")]
                is_in_shop = any(b.startswith(prefix + ":") for b in individual_billets)
                if not is_in_shop:
                    continue
                is_lead = any(b.startswith(prefix + ":") and "(Lead)" in b for b in individual_billets)
                if is_lead:
                    shop_lead = m
                else:
                    shop_members.append(m)

            # If lead was also found as a member, remove duplicate
            if shop_lead and shop_lead in shop_members:
                shop_members.remove(shop_lead)

            # Sort members by rank descending
            shop_members.sort(key=lambda m: -_ranks.order_map().get(m.rank_grade or "E-1", 0))

            shops_data.append({
                "prefix": prefix,
                "name": shop_name,
                "emoji": emoji,
                "reports_to": reports_to,
                "lead": shop_lead,
                "members": shop_members,
                "total": (1 if shop_lead else 0) + len(shop_members),
            })

    # NC last-login data removed from roster template — skip the expensive API calls
    nc_users = {}
    nc_accounts = set()

    # TIS helper function for template
    def tis(join_date):
        if not join_date:
            return "—"
        today = date.today()
        months = (today.year - join_date.year) * 12 + (today.month - join_date.month)
        years = months // 12
        rem = months % 12
        if years > 0:
            return f"{years}y {rem}m"
        return f"{rem}m"

    # Determine which teams the user can rename (for edit icon)
    renameable_teams = set()
    if can_see_full:
        # Command/S1 can rename any team
        renameable_teams = {t[0] for t in sorted_teams if t[0] != "Headquarters"}
    else:
        # Check if user is a TL — find their member record
        username = user.get("username")
        if username:
            tl_result = await db.execute(
                select(Member.team).where(
                    Member.nc_username == username,
                    Member.leadership_title == "Team Leader",
                )
            )
            tl_row = tl_result.scalar_one_or_none()
            if tl_row:
                renameable_teams = {tl_row}

    team_emojis = {t.name: (t.emoji or "⚔️") for t in _all_team_meta}
    return templates.TemplateResponse("pages/roster.html", {
        "request": request,
        "user": user,
        "teams": sorted_teams,
        "team_emojis": team_emojis,
        "hq_members": hq_members,
        "view_mode": view_mode,
        "rank_abbr": _ranks.abbr_map(),
        "can_see_pii": can_see_pii,
        "can_see_full": can_see_full,
        "total": len(members),
        "view_scope": view_scope,
        "page_title": page_title,
        "nc_accounts": nc_accounts,
        "nc_users": nc_users,
        "tis": tis,
        "show_tab": show_tab,
        "renameable_teams": renameable_teams,
        "shops_data": shops_data,
    })


@router.get("/map")
@require_auth
async def member_map(request: Request, db: AsyncSession = Depends(get_db)):
    """Geographic team map — Leaders, Command, S1 only."""
    user = get_current_user(request)
    roles = set(user.get("roles", []))
    allowed = {"command", "admin", "s1", "leader"}
    if not (roles & allowed):
        raise HTTPException(status_code=403, detail="Map access restricted to leadership")
        
    result = await db.execute(select(Member).where(Member.latitude.isnot(None)))
    all_members = result.scalars().all()
    
    from app.geo import calc_bearing
    
    active_data = []
    inactive_data = []
    
    for m in all_members:
        bearing = calc_bearing(m.latitude, m.longitude)
        # Check if HQ
        is_hq = getattr(m, "is_hq", False)
        
        md = {
            "id": m.id,
            "name": f"{m.first_name} {m.last_name}",
            "status": m.status,
            "lat": m.latitude,
            "lon": m.longitude,
            "zip": m.zip_code or "",
            "bearing": round(bearing, 1),
            "hq": is_hq,
            "team": m.team or "None",
            "patched": bool(m.patch_date),
            "patch_date": m.patch_date.strftime("%b %Y") if m.patch_date else None,
            "separation_date": m.separation_date.strftime("%b %d, %Y") if m.separation_date else None,
        }
        
        if m.status in ("active", "recruit"):
            active_data.append(md)
        else:
            inactive_data.append(md)
            
    map_data = {
        "center": {"lat": 32.7512, "lon": -97.0457},
        "members": active_data,
        "inactive": inactive_data
    }

    # DB-backed team display config (colors + ordered geo list) so the map
    # honors renames without a code edit.
    from app.services import teams as _teams
    _all = await _teams.all_teams()
    team_colors = {t.name: (t.color or "#666") for t in _all}
    team_colors["None"] = "#666"
    geo_list = [t.name for t in sorted(
        [x for x in _all if x.geo_zone_index is not None],
        key=lambda x: x.geo_zone_index,
    )]

    return templates.TemplateResponse("pages/map.html", {
        "request": request, 
        "user": user,
        "map_data": map_data,
        "team_colors": team_colors,
        "geo_list": geo_list,
    })


# Platoon → squad (team) grouping for the platoon-level squad map. Two platoons
# to start (Cav, 2026-12-04). This is a code-level mapping for the map view; it
# moves to a DB field when platoons are formalized at the squad rollout.
PLATOON_DEFS = [
    ("1st Platoon", ["Aquila", "Bravo", "Charlie"]),
    ("2nd Platoon", ["Delta", "Echo", "Foxtrot"]),
]

_FIRETEAM_PALETTE = [
    "#e53935", "#8e24aa", "#3949ab", "#00897b", "#f9a825", "#6d4c41",
    "#43a047", "#00acc1", "#d81b60", "#7cb342", "#fb8c00", "#5e35b1",
]


def _haversine_km(m1: Member, m2: Member) -> float:
    import math as _math
    R = 6371000.0
    p1, p2 = _math.radians(m1.latitude), _math.radians(m2.latitude)
    dp = _math.radians(m2.latitude - m1.latitude)
    dl = _math.radians(m2.longitude - m1.longitude)
    h = _math.sin(dp / 2) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dl / 2) ** 2
    return 2 * R * _math.asin(_math.sqrt(h))


def _cluster_fireteams(members, max_size: int = 4):
    """Greedy agglomerative + 2-opt clustering into ≤max_size fireteams."""
    groups = [[m] for m in members]

    def _spread(g):
        if len(g) < 2:
            return 0.0
        return max(_haversine_km(a, b) for a in g for b in g if a is not b)

    # Greedy agglomerative pass.
    while True:
        best = None
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                if len(groups[i]) + len(groups[j]) > max_size:
                    continue
                d = min(_haversine_km(a, b) for a in groups[i] for b in groups[j])
                if best is None or d < best[2]:
                    best = (i, j, d)
        if best is None:
            break
        i, j, _ = best
        groups[i].extend(groups[j])
        groups.pop(j)

    # 2-opt swap pass: swap members between groups to shrink total spread.
    improved = True
    while improved:
        improved = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                gi, gj = groups[i], groups[j]
                for a in range(len(gi)):
                    for b in range(len(gj)):
                        cur = _spread(gi) + _spread(gj)
                        gi2 = gi[:a] + gi[a + 1:] + [gj[b]]
                        gj2 = gj[:b] + gj[b + 1:] + [gi[a]]
                        if _spread(gi2) + _spread(gj2) < cur - 1e-9:
                            gi[a], gj[b] = gj[b], gi[a]
                            improved = True
                            break
                    if improved:
                        break
                if improved:
                    break
            if improved:
                break
    return groups


def _build_squads(members) -> dict:
    """Cluster members into team→squad dicts with fireteams (shared by both map views)."""
    from collections import defaultdict
    abbr = _ranks.abbr_map()

    def _disp(m):
        rank = abbr.get(m.rank_grade, m.rank_grade or "")
        base = f"{rank} {m.last_name}".strip()
        if m.callsign:
            base += f" ({m.callsign})"
        return base

    by_team = defaultdict(list)
    for m in members:
        by_team[m.team or "None"].append(m)

    squads = {}
    color_idx = 0
    for team in sorted(by_team):
        ms = by_team[team]
        sl = next((m for m in ms if m.leadership_title == "Team Leader"), None)
        rest = [m for m in ms if m is not sl]

        # Manual fireteam overrides: members with `fireteam` set are pinned to
        # that number; the rest are auto-clustered into the remaining slots.
        pinned = [m for m in rest if m.fireteam is not None]
        unpinned = [m for m in rest if m.fireteam is None]
        ft_map = {}
        for m in pinned:
            ft_map.setdefault(m.fireteam, []).append(m)
        next_num = (max(ft_map) + 1) if pinned else 1
        for g in _cluster_fireteams(unpinned):
            ft_map[next_num] = g
            next_num += 1

        squad = {
            "team": team,
            "squad_leader": {"name": _disp(sl), "lat": sl.latitude, "lon": sl.longitude} if sl else None,
            "fireteams": [],
        }
        for num in sorted(ft_map):
            g = ft_map[num]
            color = _FIRETEAM_PALETTE[color_idx % len(_FIRETEAM_PALETTE)]
            color_idx += 1
            squad["fireteams"].append({
                "name": f"{team}-{num}",
                "color": color,
                "members": [{"name": _disp(m), "lat": m.latitude, "lon": m.longitude} for m in g],
            })
        squads[team] = squad
    return squads


async def _squad_map_common(db: AsyncSession) -> dict:
    """Shared data for the proposed + platoon squad maps."""
    from app.services import teams as _teams
    result = await db.execute(
        select(Member).where(
            Member.latitude.isnot(None),
            Member.status.in_(["active", "recruit"]),
        )
    )
    members = list(result.scalars().all())
    squads = _build_squads(members)
    _all = await _teams.all_teams()
    team_colors = {t.name: (t.color or "#666") for t in _all}
    team_colors["None"] = "#666"
    geo_list = [t.name for t in sorted(
        [x for x in _all if x.geo_zone_index is not None],
        key=lambda x: x.geo_zone_index,
    )]
    return {
        "squads": squads,
        "team_colors": team_colors,
        "geo_list": geo_list,
        "center": {"lat": 32.7512, "lon": -97.0457},
    }


@router.get("/map/proposed")
@require_auth
async def proposed_squad_map(request: Request, db: AsyncSession = Depends(get_db)):
    """Proposed squad/fireteam reorganization map — Command/Admin/S1/Leader only."""
    user = get_current_user(request)
    roles = set(user.get("roles", []))
    if not (roles & {"command", "admin", "s1", "leader"}):
        raise HTTPException(status_code=403, detail="Map access restricted to leadership")

    data = await _squad_map_common(db)
    return templates.TemplateResponse("pages/squad_map.html", {
        "request": request,
        "user": user,
        "squads": list(data["squads"].values()),
        "team_colors": data["team_colors"],
        "geo_list": data["geo_list"],
        "center": data["center"],
    })


@router.get("/map/squads")
@require_auth
async def squad_map(request: Request, db: AsyncSession = Depends(get_db)):
    """Platoon-level squad map (1st/2nd Platoon) — Command/Admin/S1/Leader only."""
    user = get_current_user(request)
    roles = set(user.get("roles", []))
    if not (roles & {"command", "admin", "s1", "leader"}):
        raise HTTPException(status_code=403, detail="Map access restricted to leadership")

    data = await _squad_map_common(db)
    squads = data["squads"]
    platoons = []
    for pname, team_names in PLATOON_DEFS:
        platoons.append({
            "name": pname,
            "squads": [squads[t] for t in team_names if t in squads],
        })
    mapped = {t for _, names in PLATOON_DEFS for t in names}
    extra_squads = [squads[t] for t in sorted(squads) if t not in mapped]

    return templates.TemplateResponse("pages/platoon_map.html", {
        "request": request,
        "user": user,
        "platoons": platoons,
        "extra_squads": extra_squads,
        "team_colors": data["team_colors"],
        "geo_list": data["geo_list"],
        "center": data["center"],
    })
