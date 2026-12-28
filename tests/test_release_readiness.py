import httpx
import pytest
from fastapi.testclient import TestClient

from cinebridge.app import create_app, extract_shortcut_candidates
from cinebridge.connectors import DoubanSource
from cinebridge.core import acquire_instance_lock


def test_cross_platform_instance_lock_blocks_second_holder(tmp_path):
    lock_path = tmp_path / "worker.lock"
    fh1 = acquire_instance_lock(lock_path)
    try:
        with pytest.raises(RuntimeError, match="单进程"):
            acquire_instance_lock(lock_path)
    finally:
        fh1.close()
    fh2 = acquire_instance_lock(lock_path)
    fh2.close()


def test_douban_large_account_truncates_gracefully_when_enabled():
    def handle(r):
        url = str(r.url)
        page_idx = 1 if "start=15" in url else (2 if "start=30" in url else 0)
        sid = page_idx + 1
        return httpx.Response(
            200,
            text=(
                f'<html><h1>影迷想看的电影(999)</h1><div class="grid-view">'
                f'<div class="item"><li class="title"><a href="https://movie.douban.com/subject/{sid}/">'
                f"Film {sid}</a></li></div></div>"
                f'<span class="next"><a href="?start={(page_idx + 1) * 15}">后页</a></span></html>'
            ),
        )

    src = DoubanSource(
        httpx.Client(transport=httpx.MockTransport(handle)),
        sleep=lambda _: None,
        allow_truncate=True,
    )
    items = src.fetch("cinephile", ["wish"], max_pages=2)
    assert [x["subject_id"] for x in items] == ["1", "2"]
    assert src.snapshot["visibility_gap"] is True
    assert src.snapshot["truncated"] is True


def test_demo_mode_allows_search_and_blocks_all_private_mutations(tmp_path):
    assert create_app(tmp_path / "gw_check", demo_mode=True).state.engine.default_gateway != ""
    app = create_app(tmp_path, demo_mode=True, use_default_source=False)
    app.state.store.cache_resource(
        {
            "title": "星际穿越",
            "name": "Interstellar.2014.2160p.UHD.BluRay.x265",
            "year": 2014,
            "resolution": 2160,
            "size": 25_000_000_000,
            "magnet": "magnet:?xt=urn:btih:" + "1a" * 20,
            "format": "magnet",
        },
        "import",
    )
    client = TestClient(app)

    r_home = client.get("/")
    csp = r_home.headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp

    st = client.get("/api/cue/state").json()
    assert st["demo_mode"] is True
    assert st["mode"] == "magnet"
    assert st["has_115"] is False

    sr = client.get("/api/search?q=星际穿越")
    assert sr.status_code == 200
    assert len(sr.json()["items"]) == 1
    rid = sr.json()["items"][0]["id"]

    rv = client.post(f"/api/resources/{rid}/resolve")
    assert rv.status_code == 200
    assert rv.json()["magnet"].startswith("magnet:?xt=urn:btih:")

    for method, path, payload in [
        ("POST", "/api/cue/douban", {"input": "ahbei", "enabled": True}),
        ("POST", "/api/cue/mode", {"mode": "115", "setup_done": True}),
        ("POST", "/api/115/qr/start", {"app": "alipaymini"}),
        ("POST", "/api/connections", {"name": "x", "kind": "json", "config": {"url": "https://a.com"}}),
        ("POST", "/api/tasks", {"resource_id": rid}),
    ]:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 403
        assert resp.json().get("demo_mode") is True


def test_shortcut_candidate_extraction_and_endpoint(tmp_path):
    ocr_screen = "19:42\n5G\n88%\n豆瓣电影\n《布达佩斯大饭店》\n2014 / 美国 / 剧情\n豆瓣评分 8.9\n想看\n看过"
    cands = extract_shortcut_candidates(text=ocr_screen)
    assert cands[0] == "布达佩斯大饭店"

    app = create_app(tmp_path, worker=False, use_default_source=False)
    app.state.store.cache_resource(
        {
            "title": "布达佩斯大饭店",
            "name": "布达佩斯大饭店.The.Grand.Budapest.Hotel.2014.2160p.HDR.中文字幕",
            "year": 2014,
            "resolution": 2160,
            "size": 18_000_000_000,
            "magnet": "magnet:?xt=urn:btih:" + "2b" * 20,
            "format": "magnet",
        },
        "import",
    )
    client = TestClient(app)

    r_json = client.post("/api/cue/shortcut", json={"text": ocr_screen})
    assert r_json.status_code == 200
    assert r_json.json()["action"] == "magnet"
    assert r_json.json()["magnet"].startswith("magnet:?xt=urn:btih:")

    r_txt = client.post(
        "/api/cue/shortcut?format=text",
        content=f"text={ocr_screen}".encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r_txt.status_code == 200
    assert "布达佩斯大饭店" in r_txt.text
    assert "magnet:?xt=urn:btih:" in r_txt.text

    dl = client.get("/api/cue/shortcut.shortcut")
    assert dl.status_code == 200
    assert dl.content[:4] == b"AEA1"
