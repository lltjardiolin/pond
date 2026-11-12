import httpx

from uacc import main as uacc_main
from uacc.main import create_app


async def test_spa_index_is_no_cache_and_assets_keep_default_caching(settings, tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>spa</html>")
    (tmp_path / "assets" / "app-abc123.js").write_text("console.log(1)")
    monkeypatch.setattr(uacc_main, "FRONTEND", tmp_path.resolve())
    application = create_app(settings, start_background=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application),
                                 base_url="http://localhost:9140") as c:
        spa = await c.get("/some/client/route")
        assert spa.status_code == 200 and spa.text == "<html>spa</html>"
        assert spa.headers["cache-control"] == "no-cache"
        root = await c.get("/")
        assert root.headers["cache-control"] == "no-cache"
        asset = await c.get("/assets/app-abc123.js")
        assert asset.status_code == 200
        assert "cache-control" not in asset.headers
