"""Public merch storefront landing page."""

from starlette.testclient import TestClient

from app.main import app


def test_store_page_renders():
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/store")
        assert r.status_code == 200
        body = r.text
        assert "Unit Store" in body
        assert "Taberna Legionis XIII" in body
        # Default store URL from settings_store fallback (no DB needed).
        assert "https://www.stickermule.com/legioxiii" in body
