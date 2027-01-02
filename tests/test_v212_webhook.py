"""Tests for v2.1.2 optional task-completion outbound Webhook (GitHub Issue #7) and static cache version."""

import hashlib
import hmac
import json
import socket
import threading
import time

import httpx
from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.core import Store
from cinebridge.engine import Engine

SAMPLE_MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Dune.Part.Two.2024.2160p"
SAMPLE_MAGNET_2 = "magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&dn=Interstellar.2014.1080p"


class FakeDownloader:
    def __init__(self, state="finished", files=None):
        self.state = state
        self.files = (
            files
            if files is not None
            else [{"name": "Dune.Part.Two.2024.2160p.WEB-DL.mkv", "path": "/Cue影音/沙丘2/Dune.Part.Two.2024.2160p.WEB-DL.mkv", "size": 1024}]
        )

    def prepare(self, folder):
        pass

    def submit(self, magnet, folder):
        pass

    def status(self, info_hash, folder):
        return {"status": self.state, "progress": 100 if self.state == "finished" else 40}

    def media_files(self, folder):
        return list(self.files) if self.state == "finished" else []

    def close(self):
        pass


def _setup_drive_and_resource(
    store: Store,
    title: str = "沙丘2",
    name: str = "Dune.Part.Two.2024.2160p.WEB-DL.mkv",
    year: int | None = 2024,
    resolution: int = 2160,
    magnet: str = SAMPLE_MAGNET,
):
    drive = store.save_connection(
        {
            "id": "p115-direct",
            "name": "115 · 测试账号",
            "kind": "p115",
            "config": {
                "cookie": "UID=secret_uid_123; CID=secret_cid_456; SEID=secret_seid_789",
                "account": "13800138000",
                "uid": "998877",
                "root": "/Cue影音",
            },
            "enabled": True,
        }
    )
    res = store.cache_resource(
        {
            "title": title,
            "name": name,
            "year": year,
            "resolution": resolution,
            "magnet": magnet,
            "size": 18_000_000_000,
            "format": "magnet",
        },
        "import",
    )
    return drive, res


def test_webhook_disabled_by_default_sends_zero_requests(tmp_path):
    store = Store(tmp_path)
    drive, res = _setup_drive_and_resource(store)
    calls = []

    def fail_transport(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(200)

    dl = FakeDownloader(state="finished")
    engine = Engine(
        store,
        downloader_factory=lambda c: dl,
        webhook_http_factory=lambda: httpx.Client(transport=httpx.MockTransport(fail_transport)),
    )
    task = engine.enqueue_resource(res["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=2.0)

    done = store.task(task["id"])
    assert done["status"] == "completed"
    assert calls == []


def test_webhook_minimal_payload_and_strict_idempotency_across_polls(tmp_path):
    store = Store(tmp_path)
    drive, res = _setup_drive_and_resource(store)
    store.save_webhook_settings(
        webhook_url="http://192.168.31.20:3001/api/v1/webhook",
        webhook_secret="",
        webhook_include_meta=False,
    )

    received: list[tuple[dict, bytes, str]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        raw = req.read()
        received.append((dict(req.headers), raw, req.method))
        return httpx.Response(200, json={"ok": True})

    dl = FakeDownloader(state="downloading")
    engine = Engine(
        store,
        downloader_factory=lambda c: dl,
        webhook_http_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
    )
    task = engine.enqueue_resource(res["id"], drive["id"])

    # Poll 1: submitted -> downloading (not completed yet -> zero webhooks)
    engine.tick()
    engine.wait_webhooks(timeout=2.0)
    assert store.task(task["id"])["status"] == "downloading"
    assert len(received) == 0

    # Poll 2: downloading -> completed (fires exactly once!)
    dl.state = "finished"
    engine.tick()
    engine.wait_webhooks(timeout=2.0)
    assert store.task(task["id"])["status"] == "completed"
    assert len(received) == 1

    # Poll 3 & Poll 4 + redundant direct completion call: strictly idempotent, never re-sends
    engine.tick()
    engine.tick()
    engine._safe_update_polled_task(task["id"], status="completed", message="重复轮询")
    engine._notify_task_completed(task["id"])
    engine.wait_webhooks(timeout=2.0)
    assert len(received) == 1

    headers, raw_bytes, method = received[0]
    assert method == "POST"
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert headers["user-agent"] == "Cue-Webhook/2.1.3"
    assert headers["x-cue-event"] == "task.completed"
    assert "x-cue-signature" not in headers

    body_text = raw_bytes.decode("utf-8")
    payload = json.loads(body_text)
    assert set(payload.keys()) == {"event", "event_id", "timestamp", "status", "task_id"}
    assert payload["event"] == "task.completed"
    assert payload["status"] == "completed"
    assert payload["task_id"] == task["id"]
    assert isinstance(payload["timestamp"], int)
    assert len(payload["event_id"]) == 32
    assert headers["x-cue-event-id"] == payload["event_id"]
    assert headers["x-cue-timestamp"] == str(payload["timestamp"])

    # Minimal payload MUST NOT contain film title, year, magnet, path, or cookie
    for forbidden in ("沙丘", "Dune", "2160", "magnet:", "0123456789abcdef", "/Cue影音", "secret_uid"):
        assert forbidden not in body_text


def test_webhook_include_meta_attaches_media_fields_without_leaking_magnet_or_paths(tmp_path):
    store = Store(tmp_path)
    drive, res = _setup_drive_and_resource(
        store,
        title="沙丘2",
        name="Dune.Part.Two.2024.2160p.WEB-DL.DoVi.mkv",
        year=2024,
        resolution=2160,
        magnet=SAMPLE_MAGNET,
    )
    store.save_webhook_settings(
        webhook_url="https://hooks.example.com/cue",
        webhook_secret="",
        webhook_include_meta=True,
    )

    bodies: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        bodies.append(req.read().decode("utf-8"))
        return httpx.Response(204)

    dl = FakeDownloader(state="finished")
    engine = Engine(
        store,
        downloader_factory=lambda c: dl,
        webhook_http_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
    )
    task = engine.enqueue_resource(res["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=2.0)

    assert len(bodies) == 1
    raw_text = bodies[0]
    payload = json.loads(raw_text)
    assert payload["event"] == "task.completed"
    assert payload["task_id"] == task["id"]
    assert payload["title"] == "沙丘2"
    assert payload["year"] == 2024
    assert payload["resolution"] == "2160p"

    for forbidden in ("magnet:", "urn:btih", "0123456789abcdef", "/Cue影音", "secret_uid", "13800138000"):
        assert forbidden not in raw_text

    # Defense-in-depth: even if user manually imported a magnet string in title, magnet/path never leaks
    res_dirty = store.cache_resource(
        {
            "title": "/private/dir/星际穿越 magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01",
            "name": "Interstellar.2014.1080p.BluRay.mkv",
            "year": 2014,
            "resolution": 1080,
            "magnet": SAMPLE_MAGNET_2,
            "size": 100,
            "format": "magnet",
        },
        "import",
    )
    t2 = engine.enqueue_resource(res_dirty["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=2.0)
    assert len(bodies) == 2
    p2 = json.loads(bodies[1])
    assert p2["task_id"] == t2["id"]
    assert p2["title"] == "星际穿越"
    assert p2["year"] == 2014
    assert p2["resolution"] == "1080p"
    assert "magnet:" not in bodies[1]
    assert "/private/dir" not in bodies[1]


def test_webhook_hmac_signature_and_encrypted_secret_preservation(tmp_path):
    app = create_app(tmp_path, worker=False)
    store: Store = app.state.store
    engine: Engine = app.state.engine
    client = TestClient(app)

    secret_val = "cue_super_secret_signing_key_2027"
    r_save = client.post(
        "/api/cue/webhook",
        json={
            "webhook_url": "https://hooks.example.com/notify?token=query_tok_999",
            "webhook_secret": secret_val,
            "webhook_include_meta": False,
        },
        headers={"X-Cue-Request": "1"},
    )
    assert r_save.status_code == 200
    wh_public = r_save.json()["webhook"]
    assert wh_public["has_webhook_secret"] is True
    assert "webhook_secret" not in wh_public

    # 1) Verify secret & URL token are encrypted at rest in SQLite database file
    db_bytes = (tmp_path / "cinebridge.db").read_bytes()
    wal_path = tmp_path / "cinebridge.db-wal"
    if wal_path.exists():
        db_bytes += wal_path.read_bytes()
    assert secret_val.encode("utf-8") not in db_bytes
    assert b"query_tok_999" not in db_bytes

    # 2) Verify /api/cue/state masks secret
    state_json = client.get("/api/cue/state").json()
    assert state_json["webhook"] == {
        "webhook_url": "https://hooks.example.com/notify?token=query_tok_999",
        "has_webhook_secret": True,
        "webhook_include_meta": False,
    }

    # 3) Updating webhook_include_meta with blank webhook_secret AND updating mode MUST NOT overwrite saved secret
    r_update = client.post(
        "/api/cue/webhook",
        json={
            "webhook_url": "https://hooks.example.com/notify?token=query_tok_999",
            "webhook_secret": "",
            "webhook_include_meta": True,
            "clear_secret": False,
        },
        headers={"X-Cue-Request": "1"},
    )
    assert r_update.status_code == 200
    assert r_update.json()["webhook"]["has_webhook_secret"] is True
    assert r_update.json()["webhook"]["webhook_include_meta"] is True

    r_mode = client.post(
        "/api/cue/mode",
        json={"mode": "magnet", "setup_done": True},
        headers={"X-Cue-Request": "1"},
    )
    assert r_mode.status_code == 200
    assert store.webhook_settings(private=True)["webhook_secret"] == secret_val

    # 4) Verify exact HMAC-SHA256 signature on task completion
    captured: list[tuple[dict, str]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        captured.append((dict(req.headers), req.read().decode("utf-8")))
        return httpx.Response(200)

    drive, res = _setup_drive_and_resource(store)
    engine.downloader_factory = lambda c: FakeDownloader(state="finished")
    engine.webhook_http_factory = lambda: httpx.Client(transport=httpx.MockTransport(handle))

    engine.enqueue_resource(res["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=2.0)

    assert len(captured) == 1
    hdrs, raw_body = captured[0]
    ts = hdrs["x-cue-timestamp"]
    eid = hdrs["x-cue-event-id"]
    expected_hex = hmac.new(
        secret_val.encode("utf-8"),
        f"{ts}.{eid}.{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert hdrs["x-cue-signature"] == f"sha256={expected_hex}"

    # 5) Explicit clear_secret removes the secret
    r_clear = client.post(
        "/api/cue/webhook",
        json={
            "webhook_url": "https://hooks.example.com/notify",
            "webhook_secret": "",
            "webhook_include_meta": False,
            "clear_secret": True,
        },
        headers={"X-Cue-Request": "1"},
    )
    assert r_clear.status_code == 200
    assert r_clear.json()["webhook"]["has_webhook_secret"] is False
    assert store.webhook_settings(private=True)["webhook_secret"] == ""


def test_webhook_fault_isolation_finite_retry_and_non_blocking_tick(tmp_path):
    store = Store(tmp_path)
    drive, res1 = _setup_drive_and_resource(store, title="沙丘2", magnet=SAMPLE_MAGNET)
    res2 = store.cache_resource(
        {
            "title": "星际穿越",
            "name": "Interstellar.2014.1080p.mkv",
            "year": 2014,
            "resolution": 1080,
            "magnet": SAMPLE_MAGNET_2,
            "size": 100,
            "format": "magnet",
        },
        "import",
    )
    store.save_webhook_settings(
        webhook_url="http://192.168.31.50:8123/api/webhook/cue?token=topsecret_ha_tok",
        webhook_secret="sec",
        webhook_include_meta=False,
    )

    # Case A: Downstream returns HTTP 500 twice -> max 2 attempts with identical event_id, task stays completed
    attempts_500: list[str] = []

    def handle_500(req: httpx.Request) -> httpx.Response:
        attempts_500.append(req.headers["x-cue-event-id"])
        return httpx.Response(500, text="Internal Server Error")

    engine = Engine(
        store,
        downloader_factory=lambda c: FakeDownloader(state="finished"),
        webhook_http_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle_500)),
    )
    engine._webhook_retry_delay = 0.02

    t1 = engine.enqueue_resource(res1["id"], drive["id"])
    engine.tick()
    engine.wait_webhooks(timeout=3.0)

    assert store.task(t1["id"])["status"] == "completed"
    assert len(attempts_500) == 2
    assert attempts_500[0] == attempts_500[1]

    # Case B: Downstream blocks & raises ReadTimeout -> tick() returns immediately without blocking, task stays completed
    release_gate = threading.Event()
    entered_gate = threading.Event()
    timeout_attempts = []

    def handle_slow_timeout(req: httpx.Request) -> httpx.Response:
        timeout_attempts.append(time.monotonic())
        entered_gate.set()
        release_gate.wait(timeout=2.0)
        raise httpx.ReadTimeout("webhook timed out", request=req)

    engine.webhook_http_factory = lambda: httpx.Client(transport=httpx.MockTransport(handle_slow_timeout))
    t2 = engine.enqueue_resource(res2["id"], drive["id"])

    t_start = time.monotonic()
    engine.tick()
    tick_elapsed = time.monotonic() - t_start
    # tick() MUST NOT wait for the slow webhook
    assert tick_elapsed < 0.4
    assert store.task(t2["id"])["status"] == "completed"

    entered_gate.wait(timeout=1.5)
    release_gate.set()
    engine.wait_webhooks(timeout=3.0)
    assert len(timeout_attempts) == 2
    assert store.task(t2["id"])["status"] == "completed"

    # Event logs must never leak the query token
    events_dump = json.dumps(store.events(), ensure_ascii=False)
    assert "topsecret_ha_tok" not in events_dump


def test_webhook_test_endpoint_and_ssrf_csrf_guards(tmp_path, monkeypatch):
    app = create_app(tmp_path, worker=False)
    engine: Engine = app.state.engine
    client = TestClient(app)

    # 1) Block dangerous SSRF URLs on both /api/webhook/test and /api/cue/webhook
    bad_urls = [
        "file:///etc/passwd",
        "ftp://192.168.1.10/hook",
        "gopher://127.0.0.1:6379/_INFO",
        "http://",
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/v2/credentials",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[fe80::1]:8080/hook",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata.google.internal./computeMetadata/v1/",
        "http://0.0.0.0:8080/hook",
        "http://2852039166/latest/meta-data/",
        "http://0xa9fea9fe/latest/meta-data/",
        "http://user:pass@192.168.1.10:8080/hook",
    ]
    for bad in bad_urls:
        r_test_bad = client.post(
            "/api/webhook/test",
            json={"webhook_url": bad},
            headers={"X-Cue-Request": "1"},
        )
        assert r_test_bad.status_code == 400, f"Expected 400 for {bad}, got {r_test_bad.status_code}"

        r_save_bad = client.post(
            "/api/cue/webhook",
            json={"webhook_url": bad, "webhook_secret": "", "webhook_include_meta": False},
            headers={"X-Cue-Request": "1"},
        )
        assert r_save_bad.status_code == 400, f"Expected 400 saving {bad}, got {r_save_bad.status_code}"

    # 2) DNS rebinding protection: domain resolving to 169.254.169.254 is blocked before connecting
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))],
    )
    r_rebind = client.post(
        "/api/webhook/test",
        json={"webhook_url": "https://rebind.example.com/hook"},
        headers={"X-Cue-Request": "1"},
    )
    assert r_rebind.status_code == 400
    assert "元数据" in r_rebind.json()["detail"]

    # 3) Cross-site CSRF attempt is blocked with 403
    r_csrf = client.post(
        "/api/webhook/test",
        json={"webhook_url": "http://192.168.1.10:8123/api/webhook/test"},
        headers={"Origin": "https://evil.example.com", "Sec-Fetch-Site": "cross-site"},
    )
    assert r_csrf.status_code == 403

    # 4) Valid test delivery verifies payload, headers, and HMAC signature
    test_hits: list[tuple[dict, str]] = []

    def handle_test(req: httpx.Request) -> httpx.Response:
        if "redirect" in str(req.url):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        test_hits.append((dict(req.headers), req.read().decode("utf-8")))
        return httpx.Response(200, json={"received": True})

    engine.webhook_http_factory = lambda: httpx.Client(transport=httpx.MockTransport(handle_test))

    r_ok = client.post(
        "/api/webhook/test",
        json={
            "webhook_url": "http://192.168.31.10:8123/api/webhook/cue",
            "webhook_secret": "my_test_secret",
        },
        headers={"X-Cue-Request": "1"},
    )
    assert r_ok.status_code == 200
    res_json = r_ok.json()
    assert res_json["ok"] is True
    assert res_json["status_code"] == 200
    assert len(test_hits) == 1

    t_hdrs, t_raw = test_hits[0]
    t_payload = json.loads(t_raw)
    assert t_payload["event"] == "webhook.test"
    assert t_payload["status"] == "ok"
    assert t_hdrs["x-cue-event"] == "webhook.test"
    assert t_hdrs["user-agent"] == "Cue-Webhook/2.1.3"
    exp_sig = hmac.new(
        b"my_test_secret",
        f"{t_hdrs['x-cue-timestamp']}.{t_hdrs['x-cue-event-id']}.{t_raw}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert t_hdrs["x-cue-signature"] == f"sha256={exp_sig}"

    # 5) Redirect response is NOT followed and returns clear 502 error
    r_redir = client.post(
        "/api/webhook/test",
        json={"webhook_url": "http://192.168.31.10:8123/redirect"},
        headers={"X-Cue-Request": "1"},
    )
    assert r_redir.status_code == 502
    assert "重定向" in r_redir.json()["detail"]


def test_diagnostics_redacts_webhook_secret_and_query_tokens_and_index_uses_v212(tmp_path):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)

    raw_secret = "whsec_ultra_private_987654321"
    raw_token = "mp_api_token_abcdef123456"
    r_save = client.post(
        "/api/cue/webhook",
        json={
            "webhook_url": f"http://192.168.31.88:3001/api/v1/webhook?token={raw_token}&apikey=key_777",
            "webhook_secret": raw_secret,
            "webhook_include_meta": True,
        },
        headers={"X-Cue-Request": "1"},
    )
    assert r_save.status_code == 200

    diag_res = client.get("/api/diagnostics")
    assert diag_res.status_code == 200
    diag_raw = diag_res.text
    diag = diag_res.json()

    assert raw_secret not in diag_raw
    assert raw_token not in diag_raw
    assert "key_777" not in diag_raw
    assert diag["webhook"] == {
        "enabled": True,
        "provider": "generic",
        "url": "http://192.168.31.88:3001/api/v1/webhook?token=***&apikey=***",
        "has_secret": True,
        "include_meta": True,
    }

    # Verify index.html static cache-busting query string is updated to ?v=2.1.3
    html = client.get("/").text
    assert "/static/style.css?v=2.1.3" in html
    assert "/static/app.js?v=2.1.3" in html
