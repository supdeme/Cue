import json

import httpx
import pytest

from cinebridge import connectors
from cinebridge.core import Store
from cinebridge.engine import Engine


def test_gateway_kind_and_engine(tmp_path):
    store = Store(tmp_path)
    c = store.save_connection(
        {
            "name": "Gateway",
            "kind": "gateway",
            "config": {"url": "https://gateway.example", "token": "client-token"},
        }
    )
    assert not c["config"].get("token")
    adapter = Engine(store).source(store.connection(c["id"], private=True))
    assert type(adapter).__name__ == "GatewaySource"
    adapter.http.close()


def test_gateway_search_resolve_allowlist():
    assert hasattr(connectors, "GatewaySource"), "generic gateway connector missing"

    def handle(r):
        assert r.headers["Authorization"] == "Bearer client-token"
        if r.url.path == "/v1/search":
            assert json.loads(r.content) == {"query": "Test"}
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "title": "Test",
                            "name": "Test.2024.1080p",
                            "year": 2024,
                            "resolution": 1080,
                            "ref": "opaque-reference",
                            "path": "private-path",
                            "raw_url": "https://private.invalid",
                        }
                    ]
                },
            )
        assert json.loads(r.content) == {"ref": "opaque-reference"}
        return httpx.Response(200, json={"magnet": "magnet:?xt=urn:btih:" + "a" * 40})

    src = connectors.GatewaySource(
        {"url": "https://gateway.example", "token": "client-token"},
        httpx.Client(transport=httpx.MockTransport(handle)),
    )
    result = src.search("Test")
    assert "path" not in result[0] and "raw_url" not in result[0]
    assert src.resolve(result[0]).endswith("a" * 40)


@pytest.mark.parametrize("status", [401, 410, 429, 502])
def test_gateway_error_is_sanitized(status):
    assert hasattr(connectors, "GatewaySource")
    src = connectors.GatewaySource(
        {"url": "https://gateway.example", "token": "client-token"},
        httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(status, text="private endpoint secret"))
        ),
    )
    with pytest.raises(ValueError) as err:
        src.search("Test")
    assert "private endpoint" not in str(err.value)


def test_gateway_enforces_tls_and_has_no_upstream_config(tmp_path):
    store = Store(tmp_path)
    for config in [{"url": "http://gateway.example"}, {"url": "https://gateway.example", "root": "/private"}]:
        with pytest.raises(ValueError):
            store.save_connection({"kind": "gateway", "name": "Gateway", "config": config})


def test_gateway_web_api_and_edit_preserve_only_client_secret(tmp_path):
    from fastapi.testclient import TestClient

    from cinebridge.app import create_app

    app = create_app(tmp_path, worker=False)
    c = TestClient(app)
    body = {
        "name": "Cloud",
        "kind": "gateway",
        "config": {"url": "https://gateway.example", "token": "owner-client-secret"},
    }
    r = c.post("/api/connections", json=body)
    assert r.status_code == 200
    assert "owner-client-secret" not in r.text
    body.update(id=r.json()["id"], config={"url": "https://gateway.example"})
    assert c.post("/api/connections", json=body).status_code == 200
    saved = app.state.store.connection(body["id"], private=True)["config"]
    assert saved == {"url": "https://gateway.example", "token": "owner-client-secret"}
    body["config"]["root"] = "/private"
    assert c.post("/api/connections", json=body).status_code == 400


def test_public_gateway_seeded_once(tmp_path):
    from cinebridge.core import Store

    store = Store(tmp_path)
    store.seed_public_gateway("https://gateway.example")
    store.seed_public_gateway("https://gateway.example")
    gateways = [c for c in store.connections() if c["kind"] == "gateway"]
    assert len(gateways) == 1 and gateways[0]["config"]["url"] == "https://gateway.example"
    store.delete_connection(gateways[0]["id"])
    store.seed_public_gateway("https://gateway.example")
    assert not [c for c in store.connections() if c["kind"] == "gateway"]


def test_builtin_gateway_failover_and_fake_ip_proxy_fallback(monkeypatch):
    calls = []

    class FakeDirectClient:
        def stream(self, method, url, json=None, headers=None):
            calls.append(("direct", url))
            if "cue-api.nyork.cn" in url:
                raise httpx.ConnectError("blocked by ISP")
            return httpx.Client(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(
                        200,
                        json={"items": [{"title": "Dune 2", "name": "Dune.2.2160p", "ref": "ref-123456"}]},
                    )
                )
            ).stream(method, url, json=json, headers=headers)

    monkeypatch.setattr(connectors, "_PREFERRED_GATEWAY_BASE", "https://cue-api.nyork.cn")
    monkeypatch.setattr(connectors, "_classify_resolved_ip", lambda h: "")
    monkeypatch.setattr(connectors, "_discover_system_http_proxy", lambda allow_port_probe=False: "")
    src = connectors.GatewaySource({"url": "https://cue-api.nyork.cn"})
    src.http = FakeDirectClient()
    src._custom_http = False
    res = src.search("沙丘2")
    assert len(res) == 1 and res[0]["title"] == "Dune 2"
    assert calls[0][1].startswith("https://cue-api.nyork.cn/")
    assert calls[1][1].startswith("https://cue.mukicheung.com/")
    assert connectors._PREFERRED_GATEWAY_BASE == "https://cue.mukicheung.com"

    # Now simulate Clash Fake-IP (198.18.0.55): should immediately use proxy client
    proxy_calls = []

    class FakeProxyClient:
        def stream(self, method, url, json=None, headers=None):
            proxy_calls.append(("proxy", url))
            return httpx.Client(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(
                        200,
                        json={"items": [{"title": "Interstellar", "name": "Interstellar.2160p", "ref": "ref-999"}]},
                    )
                )
            ).stream(method, url, json=json, headers=headers)

    monkeypatch.setattr(connectors, "_classify_resolved_ip", lambda h: "fake_ip")
    monkeypatch.setattr(connectors, "_discover_system_http_proxy", lambda allow_port_probe=False: "http://127.0.0.1:7897")
    monkeypatch.setattr(connectors, "_get_proxy_client", lambda p, ua="": FakeProxyClient())
    src2 = connectors.GatewaySource({"url": "https://cue-api.nyork.cn"})
    src2.http = FakeDirectClient()
    src2._custom_http = False
    res2 = src2.search("星际穿越")
    assert len(res2) == 1 and res2[0]["title"] == "Interstellar"
    assert proxy_calls and proxy_calls[0][0] == "proxy"
