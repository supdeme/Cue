"""Regression tests for v2.1.1 Douban official RSS channel, CN DoH Fake-IP direct SNI, and anti-throttle guards."""

import time

import httpx
import pytest

from cinebridge import connectors
from cinebridge.connectors import DoubanRateLimitError, DoubanSource
from cinebridge.core import Store
from cinebridge.engine import Engine

SAMPLE_DOUBAN_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel>
  <title>木頭君 的收藏</title>
  <link>https://www.douban.com/people/woodjun/</link>
  <description><![CDATA[木頭君 的收藏]]></description>
  <item>
    <title>想看沙丘2 / Dune: Part Two</title>
    <link>https://movie.douban.com/subject/3541415/</link>
    <description><![CDATA[
      <table><tr><td><a href="https://movie.douban.com/subject/3541415/">
      <img src="https://img9.doubanio.com/view/photo/s_ratio_poster/public/p2905327559.jpg" alt="Dune 2"></a></td></tr></table>
    ]]></description>
    <pubDate>Thu, 31 Dec 2026 18:30:00 GMT</pubDate>
  </item>
  <item>
    <title>最近在看黑客军团 第四季</title>
    <link>https://movie.douban.com/subject/27605486/</link>
    <description><![CDATA[<img src="https://img3.doubanio.com/view/photo/s_ratio_poster/public/p2570790319.jpg">]]></description>
    <pubDate>Wed, 30 Dec 2026 02:00:00 GMT</pubDate>
  </item>
  <item>
    <title>看过我不是药神</title>
    <link>https://movie.douban.com/subject/26752088/</link>
    <description><![CDATA[]]></description>
    <pubDate>Tue, 29 Dec 2026 01:00:00 GMT</pubDate>
  </item>
  <item>
    <title>想读三体</title>
    <link>https://book.douban.com/subject/2567698/</link>
    <description><![CDATA[]]></description>
    <pubDate>Thu, 31 Dec 2026 12:00:00 GMT</pubDate>
  </item>
  <item>
    <title>最近在听Lights Out!</title>
    <link>https://music.douban.com/subject/2040741/</link>
    <description><![CDATA[]]></description>
    <pubDate>Thu, 31 Dec 2026 11:00:00 GMT</pubDate>
  </item>
</channel>
</rss>
"""


def test_douban_rss_parses_movies_filters_books_music_and_converts_shanghai_date():
    src = DoubanSource(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=SAMPLE_DOUBAN_RSS))))
    wish_only = src.fetch_rss("woodjun", ["wish"])
    assert src.nickname == "木頭君"
    assert src.rss_raw_count == 5
    assert len(wish_only) == 1
    item = wish_only[0]
    assert item["subject_id"] == "3541415"
    assert item["title"] == "沙丘2"
    assert item["douban_status"] == "wish"
    # 2026-12-31 18:30:00 GMT -> 2027-01-01 02:30:00 Asia/Shanghai
    assert item["marked_date"] == "2027-01-01"
    assert item["cover"] == "https://img9.doubanio.com/view/photo/m_ratio_poster/public/p2905327559.jpg"

    all_three = src.fetch_rss("woodjun", ["wish", "do", "collect"])
    assert [x["subject_id"] for x in all_three] == ["3541415", "27605486", "26752088"]


def test_douban_fake_ip_uses_cn_doh_real_ip_sni_instead_of_overseas_proxy(monkeypatch):
    monkeypatch.setattr(connectors, "_classify_resolved_ip", lambda host: "fake_ip")
    monkeypatch.setattr(connectors, "_resolve_cn_doh_ips", lambda host: ["140.143.177.206"])
    # Even if a local proxy exists, Fake-IP path must go directly to real CN IP with SNI first
    monkeypatch.setattr(
        connectors,
        "_discover_system_http_proxy",
        lambda allow_port_probe=False: (_ for _ in ()).throw(AssertionError("should not use overseas proxy when CN DoH succeeds")),
    )

    captured = {}

    def fake_stream(self, h_client, url, limit, extra_headers=None, extensions=None):
        captured["url"] = url
        captured["headers"] = extra_headers or {}
        captured["extensions"] = extensions or {}
        return SAMPLE_DOUBAN_RSS

    monkeypatch.setattr(DoubanSource, "_stream_douban_once", fake_stream)

    src = DoubanSource()
    try:
        items = src.fetch_rss("woodjun", ["wish"])
    finally:
        src.http.close()

    assert len(items) == 1
    assert captured["url"].startswith("https://140.143.177.206/feed/people/woodjun/interests")
    assert captured["headers"]["Host"] == "www.douban.com"
    assert captured["extensions"]["sni_hostname"] == "www.douban.com"


def test_first_bind_falls_back_to_official_rss_Safely_when_html_hits_sec_douban(tmp_path, monkeypatch):
    rss_xml_box = {"xml": SAMPLE_DOUBAN_RSS}
    html_blocked_box = {"blocked": True}
    calls = {"rss": 0, "html": 0}

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.douban.com" and "/feed/people/" in req.url.path:
            calls["rss"] += 1
            return httpx.Response(200, text=rss_xml_box["xml"])
        calls["html"] += 1
        if html_blocked_box["blocked"]:
            return httpx.Response(302, headers={"Location": "https://sec.douban.com/a?original-url=wish"})
        # Later HTML recovers and exposes an ancient 2018 historical item alongside the new item
        html = """
        <html><h1>木頭君想看的电影(3)</h1>
        <div class="grid-view">
          <div class="item">
            <li class="title"><a href="https://movie.douban.com/subject/9999999/">星际穿越</a></li>
            <span class="date">2099-01-02</span>
          </div>
          <div class="item">
            <li class="title"><a href="https://movie.douban.com/subject/3541415/">沙丘2</a></li>
            <span class="date">2027-01-01</span>
          </div>
          <div class="item">
            <li class="title"><a href="https://movie.douban.com/subject/1292052/">肖申克的救赎</a></li>
            <span class="date">2018-05-01</span>
          </div>
        </div></html>
        """
        return httpx.Response(200, text=html)

    orig_init = DoubanSource.__init__

    def patched_init(self, http=None, sleep=None, allow_truncate=False):
        orig_init(
            self,
            http=http or httpx.Client(transport=httpx.MockTransport(handle)),
            sleep=lambda _: None,
            allow_truncate=allow_truncate,
        )

    monkeypatch.setattr(DoubanSource, "__init__", patched_init)

    store = Store(tmp_path)
    engine = Engine(store)
    sub = store.save_subscription(
        {
            "name": "豆瓣想看",
            "user_id": "woodjun",
            "statuses": ["wish"],
            "enabled": True,
            "auto_download": True,
        }
    )

    # 1) Initial bind succeeds via official RSS despite movie.douban.com 302 sec.douban.com!
    engine.sync_with_fast_preview(sub["id"])
    saved = store.subscription(sub["id"])
    assert saved["initialized"] is True
    assert saved["visibility_guard"] is True
    assert saved["nickname"] == "木頭君"
    assert "RSS" in saved["message"]
    wl_1 = {x["subject_id"]: x["status"] for x in store.watchlist()}
    assert wl_1 == {"3541415": "baseline"}

    # 2) User marks a brand-new film on Douban; background 10-min auto poll fetches ONLY RSS (zero HTML hit when fresh)
    store.save_subscription(
        dict(store.subscription(sub["id"]), last_attempt=time.time() - 700, last_html_poll=time.time())
    )
    rss_xml_box["xml"] = SAMPLE_DOUBAN_RSS.replace(
        "<item>",
        """<item>
        <title>想看星际穿越</title>
        <link>https://movie.douban.com/subject/9999999/</link>
        <description><![CDATA[]]></description>
        <pubDate>Fri, 01 Jan 2099 04:00:00 GMT</pubDate>
      </item><item>""",
        1,
    )
    html_before = calls["html"]
    engine.sync(sub["id"], manual=False)
    assert calls["html"] == html_before  # 0 HTML requests during routine 10-min RSS poll!
    wl_2 = {x["subject_id"]: x["status"] for x in store.watchlist()}
    assert wl_2["9999999"] == "waiting"
    assert wl_2["3541415"] == "baseline"

    # 3) Later HTML unblocks and returns historical 2018 movie -> visibility_guard keeps old movie in baseline!
    html_blocked_box["blocked"] = False
    store.save_subscription(dict(store.subscription(sub["id"]), last_attempt=time.time() - 30))
    engine.sync(sub["id"], manual=True)
    wl_3 = {x["subject_id"]: x["status"] for x in store.watchlist()}
    assert wl_3["1292052"] == "baseline"
    assert wl_3["9999999"] == "waiting"


def test_douban_security_hint_gives_clear_direct_and_browser_instructions():
    src = DoubanSource(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(302, headers={"Location": "https://sec.douban.com/a"})
            )
        )
    )
    with pytest.raises(DoubanRateLimitError) as exc_info:
        src.fetch("woodjun", ["wish"])
    msg = str(exc_info.value)
    assert "安全验证" in msg
    assert "DIRECT" in msg
    assert "movie.douban.com" in msg


def test_windows_js_mime_registry_pollution_still_serves_executable_javascript(tmp_path):
    import mimetypes

    from fastapi.testclient import TestClient

    from cinebridge.app import create_app

    # Simulate polluted Windows HKEY_CLASSES_ROOT\.js\Content Type = text/plain
    mimetypes.add_type("text/plain", ".js", strict=True)
    try:
        client = TestClient(create_app(tmp_path, worker=False))
        r_app = client.get("/static/app.js?v=2.1.1")
        assert r_app.status_code == 200
        assert r_app.headers["content-type"].startswith("application/javascript")
        assert r_app.headers["x-content-type-options"] == "nosniff"

        r_auth = client.get("/static/auth.js")
        assert r_auth.status_code == 200
        assert r_auth.headers["content-type"].startswith("application/javascript")

        r_css = client.get("/static/style.css?v=2.1.1")
        assert r_css.status_code == 200
        assert r_css.headers["content-type"].startswith("text/css")
    finally:
        mimetypes.add_type("application/javascript", ".js", strict=True)


def test_fnos_ios_app_lan_reverse_proxy_allowed_while_cross_site_csrf_blocked(tmp_path):
    from fastapi.testclient import TestClient

    from cinebridge.app import create_app

    app = create_app(tmp_path, worker=False)
    client = TestClient(app, client=("127.0.0.1", 54321))

    # 1) fnOS local nginx rewrites Host -> 127.0.0.1:8766 while fnOS iOS App WebView sends LAN IP Origin + X-Cue-Request: 1
    r_fnos = client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={
            "Host": "127.0.0.1:8766",
            "Origin": "http://192.168.31.100:5666",
            "Sec-Fetch-Site": "same-site",
            "X-Cue-Request": "1",
        },
    )
    assert r_fnos.status_code == 200

    # 2) External malicious site attempting CSRF without X-Cue-Request or from external Origin MUST still be 403
    r_evil_form = client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={
            "Host": "127.0.0.1:8766",
            "Origin": "https://evil.example.com",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert r_evil_form.status_code == 403
    assert "跨站" in r_evil_form.json()["detail"]

    r_evil_hdr = client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={
            "Host": "127.0.0.1:8766",
            "Origin": "https://evil.example.com",
            "X-Cue-Request": "1",
        },
    )
    assert r_evil_hdr.status_code == 403


def test_watchlist_item_dismiss_hides_permanently_across_resyncs(tmp_path):
    from fastapi.testclient import TestClient

    from cinebridge.app import create_app

    app = create_app(tmp_path, worker=False)
    store = app.state.store
    engine = app.state.engine
    client = TestClient(app)

    sub = store.save_subscription({"name": "豆瓣想看", "user_id": "u1", "statuses": ["wish"], "enabled": True})
    engine.ingest(
        sub["id"],
        [
            {"subject_id": "101", "title": "保留影片", "year": 2024},
            {"subject_id": "102", "title": "不想看的影片", "year": 2023},
        ],
    )
    wl_before = client.get("/api/watchlist").json()
    assert len(wl_before) == 2
    drop_item = next(x for x in wl_before if x["subject_id"] == "102")

    del_res = client.delete(f"/api/watchlist/{drop_item['id']}", headers={"X-Cue-Request": "1"})
    assert del_res.status_code == 200

    wl_after = client.get("/api/watchlist").json()
    assert [x["subject_id"] for x in wl_after] == ["101"]

    # Re-ingesting the same subject_id from Douban MUST NOT resurrect the dismissed film
    engine.ingest(
        sub["id"],
        [
            {"subject_id": "101", "title": "保留影片", "year": 2024},
            {"subject_id": "102", "title": "不想看的影片", "year": 2023},
            {"subject_id": "103", "title": "新想看影片", "year": 2025},
        ],
        incremental_only=True,
    )
    wl_resynced = client.get("/api/watchlist").json()
    assert {x["subject_id"] for x in wl_resynced} == {"101", "103"}

