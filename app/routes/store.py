"""Public merch storefront landing page for the 13th Legion.

Links out to the external store (StickerMule by default). The store URL is a
settings_store string so it can be swapped without a code change. Public-facing
like /donate (no auth); the template is standalone (not base.html) so visitors
who aren't logged in get a clean card, and logged-in members still reach it
from the nav.
"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.services import settings_store as _settings_store

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


@router.get("/store", response_class=HTMLResponse)
async def store_page(request: Request):
    """Public landing page linking to the external merch storefront."""
    return templates.TemplateResponse("pages/store.html", {
        "request": request,
        "store_url": _settings_store.store_url(),
        "store_name": "Taberna Legionis XIII",
    })
