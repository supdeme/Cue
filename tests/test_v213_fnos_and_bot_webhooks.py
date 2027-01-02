"""Tests for v2.1.3: fnOS iOS App WebView CSRF/gateway compatibility, zero-leak boolean request
diagnostics, and WeCom / Feishu (signed) / DingTalk (signed) / generic Webhook auto-adaptation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.core import Store, detect_webhook_provider, is_fnos_relay_host, redact_webhook_url
from cinebridge.engine import Engine

SAMPLE_MAGNET = "magnet:?xt=urn:btih:11223344556677889900aabbccddeeff00112233&dn=Dune.Part.Two.2024.2160p"


class _DoneDownloader:
    def prepare(self, folder):
        pass

    def submit(self, magnet, folder):
        pass

    def status(self, info_hash, folder):
        return {"status": "finished", "progress": 100}

    def media_files(self, folder):
        return [
            {
                "name": "Dune.Part.Two.2024.2160p.WEB-DL.mkv",
                "path": "/Cue影音/沙丘2/Dune.Part.Two.2024.2160p.WEB-DL.mkv",
                "size": 4096,
            }
        ]

    def close(self):
        pass


def _seed_completed_candidate(store: Store):
    drive = store.save_connection(
        {
            "id": "p115-direct",
            "name": "115 · 测试",
            "kind": "p115",
            "config": {
                "cookie": "UID=priv_uid_999; CID=priv_cid_888; SEID=priv_seid_777",
                "account": "13900001111",
                "uid": "123456",
                "root": "/Cue影音",
            },
            "enabled": True,
        }
    )
    res = store.cache_resource(
        {
            "title": "沙丘2",
            "name": "Dune.Part.Two.2024.2160p.WEB-DL.mkv",
            "year": 2024,
            "resolution": 2160,
            "magnet": SAMPLE_MAGNET,
            "size": 20_000_000_000,
            "format": "magnet",
        },
        "import",
    )
    return drive, res


@pytest.mark.parametrize(
    ("origin", "sfs"),
    [
        ("null", "cross-site"),
        ("null", "same-origin"),
        ("https://mybox.fnos.net:5667", "cross-site"),
        ("https://home-nas.5ddd.com", "cross-site"),
        ("https://nas.fnnas.com:8443", "same-site"),
        ("capacitor://localhost", "cross-site"),
        ("fnos://webview", "cross-site"),
        ("http://192.168.31.100:5666", "cross-site"),
    ],
)
def test_fnos_ios_app_webview_readonly_and_mutating_requests_pass(tmp_path, origin, sfs):
    app = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(app, client=("127.0.0.1", 54000))

    assert is_fnos_relay_host("mybox.fnos.net:5667") is True
    assert is_fnos_relay_host("home-nas.5ddd.com") is True
    assert is_fnos_relay_host("evil.example.com") is False

    common_headers = {
        "Host": "127.0.0.1:8766",
        "Origin": origin,
        "Sec-Fetch-Site": sfs,
        "X-Cue-Request": "1",
    }

    # 1) Read-only GET endpoints on homepage & settings MUST NEVER return 403 cross-site error
    r_state = client.get("/api/cue/state", headers=common_headers)
    assert r_state.status_code == 200, f"GET /api/cue/state failed for origin={origin}, sfs={sfs}"
    csrf_tok = r_state.json()["csrf_token"]
    assert isinstance(csrf_tok, str) and "." in csrf_tok

    r_diag = client.get("/api/diagnostics", headers=common_headers)
    assert r_diag.status_code == 200

    # 2) Mutating POST (saving webhook settings) with X-Cue-Request: 1 succeeds across all fnOS WebView origins
    r_save = client.post(
        "/api/cue/webhook",
        json={
            "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test_key_123",
            "webhook_secret": "",
            "webhook_include_meta": True,
        },
        headers=common_headers,
    )
    assert r_save.status_code == 200, f"POST /api/cue/webhook failed for origin={origin}, sfs={sfs}"

    # 3) Even if an intermediate proxy strips custom X-Cue-Request header AND sets Origin: null / cross-site,
    #    same-origin _csrf query parameter or X-Cue-Csrf header still authorizes the mutation cleanly.
    stripped_headers = {
        "Host": "127.0.0.1:8766",
        "Origin": origin,
        "Sec-Fetch-Site": sfs,
    }
    r_query_csrf = client.post(
        f"/api/cue/mode?_csrf={csrf_tok}",
        json={"mode": "magnet", "setup_done": True},
        headers=stripped_headers,
    )
    assert r_query_csrf.status_code == 200

    r_hdr_csrf = client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={**stripped_headers, "X-Cue-Csrf": csrf_tok},
    )
    assert r_hdr_csrf.status_code == 200


def test_cross_site_csrf_and_external_unauthenticated_remain_strictly_blocked(tmp_path):
    app = create_app(tmp_path, worker=False, use_default_source=False)
    app.state.store.cache_resource(
        {
            "title": "盗梦空间",
            "name": "Inception.2010.2160p",
            "year": 2010,
            "resolution": 2160,
            "magnet": SAMPLE_MAGNET,
            "size": 100,
            "format": "magnet",
        },
        "import",
    )
    lan_client = TestClient(app, client=("127.0.0.1", 54100))

    # 1) Cross-site form/fetch from external site without X-Cue-Request or valid _csrf -> 403
    assert (
        lan_client.post(
            "/api/cue/webhook",
            json={"webhook_url": "https://evil.example.com/hook", "webhook_secret": ""},
            headers={"Host": "127.0.0.1:8766", "Origin": "https://evil.example.com"},
        ).status_code
        == 403
    )

    # 2) Forged/expired _csrf token without X-Cue-Request -> 403
    assert (
        lan_client.post(
            "/api/cue/mode?_csrf=1700000000.00000000000000000000000000000000",
            json={"mode": "magnet", "setup_done": True},
            headers={"Host": "127.0.0.1:8766", "Origin": "null", "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )

    # 3) Missing Origin header (e.g. Referrer-Policy stripped) but browser flagged Sec-Fetch-Site: cross-site -> 403
    assert (
        lan_client.post(
            "/api/cue/mode",
            json={"mode": "magnet", "setup_done": True},
            headers={"Host": "127.0.0.1:8766", "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )

    # 4) Native iPhone Shortcut POST without Origin / Sec-Fetch-Site / X-Cue-Request continues to work
    r_sc = lan_client.post("/api/cue/shortcut", json={"query": "盗梦空间"})
    assert r_sc.status_code == 200 and r_sc.json()["ok"] is True

    # 5) External public IP cannot bypass remote access gate even with fnos.net Origin + X-Cue-Request: 1
    ext_client = TestClient(app, client=("203.0.113.77", 54200))
    for path in ("/api/cue/state", "/api/diagnostics/request-check"):
        resp = ext_client.get(
            path,
            headers={
                "Host": "127.0.0.1:8766",
                "Origin": "https://mybox.fnos.net:5667",
                "X-Cue-Request": "1",
            },
        )
        assert resp.status_code == 403
        assert resp.json().get("auth_required") is True

    resp_ext_fnos_post = ext_client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={
            "Host": "127.0.0.1:8766",
            "Origin": "https://mybox.fnos.net:5667",
            "X-Cue-Request": "1",
        },
    )
    assert resp_ext_fnos_post.status_code == 403

    resp_ext_same_host_post = ext_client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={
            "Host": "203.0.113.77:8766",
            "Origin": "http://203.0.113.77:8766",
            "X-Cue-Request": "1",
        },
    )
    assert resp_ext_same_host_post.status_code == 403
    assert resp_ext_same_host_post.json().get("auth_required") is True


def test_request_check_diagnostics_returns_pure_booleans_and_enums_with_zero_leaks(tmp_path):
    app = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(app, client=("127.0.0.1", 54300))

    sensitive_headers = {
        "Host": "127.0.0.1:8766",
        "Origin": "https://private-box-id9988.fnos.net:5667",
        "Sec-Fetch-Site": "cross-site",
        "X-Cue-Request": "1",
        "X-Real-IP": "192.168.77.88",
        "X-Forwarded-For": "10.22.33.44",
        "Cookie": "fnos-token=super_secret_fnos_cookie_abc; other=priv_val_xyz",
    }

    r_chk = client.get("/api/diagnostics/request-check", headers=sensitive_headers)
    assert r_chk.status_code == 200
    raw_text = r_chk.text
    chk = r_chk.json()["request_check"]

    assert chk == {
        "is_external_request": False,
        "client_is_trusted_proxy": True,
        "host_kind": "loopback",
        "has_origin": True,
        "origin_kind": "fnos_relay",
        "host_matches_origin": False,
        "forwarded_host_matches_origin": False,
        "sec_fetch_site": "cross-site",
        "has_cue_request_header": True,
        "has_valid_csrf_token": False,
        "has_forwarded_for": True,
        "has_forwarded_host": False,
        "has_forwarded_proto": False,
        "has_real_ip": True,
        "has_remote_session_cookie": False,
        "would_allow_mutation": True,
    }

    # Zero real IP, domain, port, cookie, or token may appear anywhere in diagnostics output
    r_full_diag = client.get("/api/diagnostics", headers=sensitive_headers)
    assert r_full_diag.status_code == 200
    combined_dump = raw_text + "\n" + r_full_diag.text
    for secret_piece in (
        "private-box-id9988",
        "fnos.net",
        "5667",
        "127.0.0.1",
        "8766",
        "192.168.77.88",
        "10.22.33.44",
        "super_secret_fnos_cookie_abc",
        "priv_val_xyz",
    ):
        assert secret_piece not in combined_dump


def test_wecom_feishu_dingtalk_webhook_formats_signing_and_errcode_checks(tmp_path):
    assert detect_webhook_provider("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc") == "wecom"
    assert detect_webhook_provider("https://open.feishu.cn/open-apis/bot/v2/hook/1111-2222") == "feishu"
    assert detect_webhook_provider("https://open.larksuite.com/open-apis/bot/v2/hook/3333") == "feishu"
    assert detect_webhook_provider("https://oapi.dingtalk.com/robot/send?access_token=xyz") == "dingtalk"
    assert detect_webhook_provider("https://hooks.example.com/cue") == "generic"

    # Feishu path token & WeCom/DingTalk query tokens MUST be redacted in diagnostics URL
    assert (
        redact_webhook_url("https://open.feishu.cn/open-apis/bot/v2/hook/99887766-aaaa-bbbb")
        == "https://open.feishu.cn/open-apis/bot/v2/hook/***"
    )
    assert (
        redact_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=real_wecom_key")
        == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=***"
    )

    app = create_app(tmp_path, worker=False, use_default_source=False)
    store: Store = app.state.store
    engine: Engine = app.state.engine
    client = TestClient(app)

    captured: list[tuple[str, dict, dict]] = []
    mock_reply: dict[str, object] = {"status": 200, "json": {"errcode": 0, "errmsg": "ok"}}

    def mock_bot_transport(req: httpx.Request) -> httpx.Response:
        body_obj = json.loads(req.read().decode("utf-8"))
        captured.append((str(req.url), dict(req.headers), body_obj))
        st = int(mock_reply["status"])
        if mock_reply.get("raw_text") is not None:
            return httpx.Response(st, text=str(mock_reply["raw_text"]))
        return httpx.Response(st, json=mock_reply["json"])

    engine.webhook_http_factory = lambda: httpx.Client(transport=httpx.MockTransport(mock_bot_transport))

    # --- 1) WeCom Group Bot ---
    wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom_secret_key"
    r_wc_ok = client.post(
        "/api/webhook/test",
        json={"webhook_url": wecom_url},
        headers={"X-Cue-Request": "1"},
    )
    assert r_wc_ok.status_code == 200
    assert r_wc_ok.json()["provider"] == "wecom"
    assert captured[-1][2] == {
        "msgtype": "text",
        "text": {"content": "Cue 通知：完成事件 Webhook 连通测试成功"},
    }

    # WeCom HTTP 200 with errcode != 0 MUST be treated as failure (502 on test endpoint)
    mock_reply.update(status=200, json={"errcode": 93000, "errmsg": "invalid webhook url"})
    r_wc_err = client.post(
        "/api/webhook/test",
        json={"webhook_url": wecom_url},
        headers={"X-Cue-Request": "1"},
    )
    assert r_wc_err.status_code == 502
    assert "93000" in r_wc_err.json()["detail"]

    # WeCom HTTP 204 (non-200) MUST be treated as failure
    mock_reply.update(status=204, raw_text="")
    r_wc_204 = client.post(
        "/api/webhook/test",
        json={"webhook_url": wecom_url},
        headers={"X-Cue-Request": "1"},
    )
    assert r_wc_204.status_code == 502
    mock_reply.pop("raw_text", None)

    # --- 2) Feishu Custom Bot (with official key=f"{ts}\n{secret}", msg=b"" signature) ---
    feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/feishu_hook_uuid_123"
    feishu_secret = "FS_sign_secret_abc"
    mock_reply.update(status=200, json={"code": 0, "msg": "success"})
    r_fs_ok = client.post(
        "/api/webhook/test",
        json={"webhook_url": feishu_url, "webhook_secret": feishu_secret},
        headers={"X-Cue-Request": "1"},
    )
    assert r_fs_ok.status_code == 200
    fs_body = captured[-1][2]
    assert fs_body["msg_type"] == "text"
    assert fs_body["content"] == {"text": "Cue 通知：完成事件 Webhook 连通测试成功"}
    fs_ts = fs_body["timestamp"]
    exp_fs_sign = base64.b64encode(
        hmac.new(f"{fs_ts}\n{feishu_secret}".encode("utf-8"), b"", hashlib.sha256).digest()
    ).decode("ascii")
    assert fs_body["sign"] == exp_fs_sign

    # Feishu signature mismatch business error (HTTP 200, code=19021) -> rejected
    mock_reply.update(status=200, json={"code": 19021, "msg": "sign match fail"})
    r_fs_bad = client.post(
        "/api/webhook/test",
        json={"webhook_url": feishu_url, "webhook_secret": "wrong"},
        headers={"X-Cue-Request": "1"},
    )
    assert r_fs_bad.status_code == 502
    assert "19021" in r_fs_bad.json()["detail"]

    # --- 3) DingTalk Custom Bot (with official URL query timestamp_ms & sign) ---
    dt_url = "https://oapi.dingtalk.com/robot/send?access_token=dt_tok_888"
    dt_secret = "SECdingtalk_secret_2027"
    mock_reply.update(status=200, json={"errcode": 0, "errmsg": "ok"})
    r_dt_ok = client.post(
        "/api/webhook/test",
        json={"webhook_url": dt_url, "webhook_secret": dt_secret},
        headers={"X-Cue-Request": "1"},
    )
    assert r_dt_ok.status_code == 200
    dt_called_url, _, dt_body = captured[-1]
    assert dt_body == {
        "msgtype": "text",
        "text": {"content": "Cue 通知：完成事件 Webhook 连通测试成功"},
    }
    qs = parse_qs(urlsplit(dt_called_url).query)
    assert qs["access_token"] == ["dt_tok_888"]
    dt_ts_ms = qs["timestamp"][0]
    assert len(dt_ts_ms) >= 13 and dt_ts_ms.isdigit()
    exp_dt_sign = base64.b64encode(
        hmac.new(
            dt_secret.encode("utf-8"),
            f"{dt_ts_ms}\n{dt_secret}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    assert qs["sign"] == [exp_dt_sign]

    # DingTalk keyword/security mismatch (HTTP 200, errcode=310000) -> rejected with clear hint
    mock_reply.update(status=200, json={"errcode": 310000, "errmsg": "keywords not in content"})
    r_dt_err = client.post(
        "/api/webhook/test",
        json={"webhook_url": dt_url},
        headers={"X-Cue-Request": "1"},
    )
    assert r_dt_err.status_code == 502
    assert "310000" in r_dt_err.json()["detail"]

    # --- 4) Real Task Completion Privacy vs Include-Meta on Group Bot ---
    mock_reply.update(status=200, json={"errcode": 0, "errmsg": "ok"})
    drive, res = _seed_completed_candidate(store)
    engine.downloader_factory = lambda c: _DoneDownloader()

    # Case 4A: include_meta=False -> strictly omits movie title & year
    store.save_webhook_settings(
        webhook_url=wecom_url,
        webhook_secret="",
        webhook_include_meta=False,
    )
    captured.clear()
    t1 = engine.enqueue_resource(res["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=2.0)
    assert len(captured) == 1
    msg_minimal = captured[0][2]["text"]["content"]
    assert f"任务 #{t1['id'][:8]}" in msg_minimal
    for forbidden in ("沙丘", "Dune", "2024", "2160", "magnet:", "/Cue影音", "priv_uid"):
        assert forbidden not in msg_minimal

    # Case 4B: include_meta=True -> includes clean title/year/res, zero magnet/path/cookie
    res2 = store.cache_resource(
        {
            "title": "星际穿越",
            "name": "Interstellar.2014.2160p.BluRay.mkv",
            "year": 2014,
            "resolution": 2160,
            "magnet": "magnet:?xt=urn:btih:ffeeddccbbaa99887766554433221100ffeeddcc",
            "size": 1000,
            "format": "magnet",
        },
        "import",
    )
    store.save_webhook_settings(
        webhook_url=wecom_url,
        webhook_secret="",
        webhook_include_meta=True,
    )
    captured.clear()
    engine.enqueue_resource(res2["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=2.0)
    assert len(captured) == 1
    msg_meta = captured[0][2]["text"]["content"]
    assert "《星际穿越 (2014)》 [2160P] 已完成入库" in msg_meta
    for forbidden in ("magnet:", "ffeeddcc", "/Cue影音", "priv_uid"):
        assert forbidden not in msg_meta


def test_gateway_cn_doh_sni_fallback_bypasses_dead_fake_ip_proxy_and_poisoned_dns(monkeypatch):
    from cinebridge import connectors

    seen_calls: list[tuple[str, dict, dict | None]] = []

    class BrokenDnsAndProxyClient:
        def stream(self, method, url, json=None, headers=None, extensions=None):
            seen_calls.append((url, dict(headers or {}), extensions))
            # Direct hostname or local dead proxy fails, but direct IP + SNI via DoH succeeds!
            if "43.133.232.91" not in url:
                raise httpx.ConnectError("Fake-IP / ISP DNS blocked")
            assert headers.get("Host") in ("cue-api.nyork.cn", "cue.mukicheung.com")
            assert extensions == {"sni_hostname": headers["Host"]}
            return httpx.Client(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(
                        200,
                        json={
                            "items": [
                                {"title": "沙丘2", "name": "Dune.Part.Two.2160p", "ref": "doh-ref-001"}
                            ]
                        },
                    )
                )
            ).stream(method, url, json=json, headers=headers)

    monkeypatch.setattr(connectors, "_classify_resolved_ip", lambda h: "fake_ip")
    monkeypatch.setattr(
        connectors, "_discover_system_http_proxy", lambda allow_port_probe=False: "http://127.0.0.1:7890"
    )
    monkeypatch.setattr(connectors, "_get_proxy_client", lambda p, ua="": BrokenDnsAndProxyClient())
    monkeypatch.setattr(connectors, "_resolve_cn_doh_ips", lambda h: ["43.133.232.91"])

    src = connectors.GatewaySource({"url": "https://cue-api.nyork.cn"})
    src.http = BrokenDnsAndProxyClient()
    src._custom_http = False

    items = src.search("沙丘2")
    assert len(items) == 1 and items[0]["title"] == "沙丘2"
    assert any("https://43.133.232.91/v1/search" in u for u, _, _ in seen_calls)

