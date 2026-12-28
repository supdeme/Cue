import base64
import os
import posixpath
import re
import tempfile
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import __version__
from .cd2 import CD2
from .connectors import (
    choose_candidate,
    extract_douban_user_id,
    fetch_poster,
    is_valid_douban_uid,
    parse_release,
)
from .core import Store, acquire_instance_lock, clean_folder_title, magnet_hash, torrent_magnet
from .engine import DEFAULT_PUBLIC_GATEWAY, DRIVE_KINDS, Engine
from .p115 import P115Direct, qr_image, qr_poll, qr_start


class DemoModeBlocked(Exception):
    """Raised when a mutating or private endpoint is invoked on the public demo site."""


_UI_NOISE_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}|\d{1,3}%|4G|5G|LTE|Wi-?Fi|中国移动|中国联通|中国电信|"
    r"想看|看过|在看|豆瓣评分|豆瓣电影|选集|简介|评论|弹幕|关注|已关注|收藏|分享|转发|点赞|"
    r"展开|收起|打开\s*App|立即观看|全屏|倍速|高清|超清|蓝光|搜索|返回|首页|我的|设置)$",
    re.I,
)


def extract_shortcut_candidates(query: str = "", text: str = "") -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _push(val: str) -> None:
        s = re.sub(r"\s+", " ", (val or "")).strip(" \t\r\n·•|/-_—:：\"'“”‘’《》【】[]()")
        if not (1 <= len(s) <= 36):
            return
        if re.fullmatch(r"[\d\W_]+", s) or _UI_NOISE_RE.fullmatch(s):
            return
        if any(
            bad in s
            for bad in ("http://", "https://", "magnet:?", "豆瓣评分", "人评价", "快捷指令", "截屏", "识别")
        ):
            return
        k = s.casefold()
        if k not in seen:
            seen.add(k)
            candidates.append(s)

    if query and query.strip():
        for m in re.finditer(r"《([^《》]{1,36})》", query):
            _push(m.group(1))
        _push(query.strip())

    raw_text = (text or "").strip()
    if raw_text:
        for m in re.finditer(r"《([^《》]{1,36})》", raw_text):
            _push(m.group(1))
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        for ln in lines:
            clean_ln = re.sub(r"\s*[（(](?:19|20)\d{2}[)）]\s*$", "", ln).strip()
            clean_ln = re.split(r"\s+[|｜/]\s+|\s+豆瓣\s*\d", clean_ln)[0].strip()
            if 2 <= len(clean_ln) <= 24 and not re.search(r"[。！？；，,]{2,}|@\w+", clean_ln):
                _push(clean_ln)
    return candidates[:4]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Connection(Model):
    id: str | None = None
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["alist", "json", "cd2", "gateway", "p115"]
    config: dict[str, str]
    enabled: bool = True


class CueModeBody(Model):
    mode: Literal["115", "magnet"]
    setup_done: bool = True


class CueDoubanBody(Model):
    input: str = Field(min_length=1, max_length=1000)
    enabled: bool = True


class QrStartBody(Model):
    app: str = "alipaymini"


class QrPollBody(Model):
    uid: str = Field(min_length=8, max_length=128)
    time: int = 0
    sign: str = ""
    app: str = "alipaymini"
    root: str = "/Cue影音"


class P115FolderBody(Model):
    root: str = Field(min_length=1, max_length=300)
    create: bool = False


class ShortcutBody(Model):
    query: str = Field(default="", max_length=300)
    text: str = Field(default="", max_length=20000)
    auto_enqueue: bool = True


class Import(Model):
    title: str = Field(min_length=1, max_length=200)
    magnet: str = Field(default="", max_length=16384)
    torrent: str = Field(default="", max_length=12 * 1024 * 1024)
    year: int | None = Field(default=None, ge=1880, le=2200)


class Task(Model):
    resource_id: str
    downloader_id: str = ""


class RetryOptions(Model):
    confirm_not_submitted: bool = False


class Subscription(Model):
    id: str | None = None
    name: str = Field(min_length=1, max_length=100)
    user_id: str = Field(min_length=1, max_length=80)
    statuses: list[Literal["wish", "do", "collect"]] = Field(default=["wish"], min_length=1, max_length=3)
    auto_download: bool = False
    import_history: bool = False
    downloader_id: str = ""
    enabled: bool = True

    @field_validator("user_id")
    @classmethod
    def _check_uid(cls, v: str) -> str:
        if not is_valid_douban_uid(v):
            raise ValueError("豆瓣用户 ID 格式不正确")
        return v


def create_app(
    directory=None,
    worker=True,
    use_default_source: bool | None = None,
    demo_mode: bool | None = None,
):
    is_demo = (
        demo_mode
        if demo_mode is not None
        else os.environ.get("CUE_DEMO_MODE", "").strip().lower() in ("1", "true", "yes")
    )
    if is_demo:
        worker = False
    store = Store(directory or os.environ.get("CINEBRIDGE_DATA", Path.home() / ".local/share/cinebridge"))
    # Optional zero-config bootstrap from environment variables for Docker / fnOS deployments.
    env_src_url = (os.environ.get("CUE_SOURCE_URL") or "").strip()
    if not is_demo and env_src_url and not [c for c in store.connections() if c["kind"] not in DRIVE_KINDS]:
        env_kind = (os.environ.get("CUE_SOURCE_KIND") or "gateway").strip().lower()
        if env_kind in ("gateway", "alist", "json"):
            cfg = {"url": env_src_url}
            if os.environ.get("CUE_SOURCE_TOKEN"):
                cfg["token"] = os.environ["CUE_SOURCE_TOKEN"].strip()
            if env_kind == "alist":
                cfg["root"] = os.environ.get("CUE_SOURCE_ROOT", "/").strip() or "/"
            try:
                store.save_connection({"id": "env-source", "name": "默认片源", "kind": env_kind, "config": cfg, "enabled": True})
            except Exception:
                pass

    no_default = os.environ.get("CUE_NO_DEFAULT_SOURCE", "").strip() == "1"
    if no_default:
        default_gw = ""
    elif (
        use_default_source is True
        or (use_default_source is None and (worker or is_demo))
        or os.environ.get("CUE_DEFAULT_GATEWAY")
    ):
        default_gw = (os.environ.get("CUE_DEFAULT_GATEWAY") or DEFAULT_PUBLIC_GATEWAY).strip()
    else:
        default_gw = ""

    engine = Engine(store, default_gateway=default_gw)

    def _guard_demo():
        if is_demo:
            raise DemoModeBlocked(
                "当前为在线体验站（可直接搜片与复制 4K 磁力）；如需绑定私人 115 网盘与豆瓣自动追更，请一行命令部署到你自己的电脑或飞牛 NAS"
            )

    @asynccontextmanager
    async def lifespan(app):
        thread = None
        lockfile = None
        if worker:
            lockfile = acquire_instance_lock(store.directory / "worker.lock")
            thread = threading.Thread(target=engine.run, daemon=True, name="cinebridge-worker")
            thread.start()
        yield
        engine.stop()
        if thread:
            thread.join(timeout=3)
        if lockfile:
            lockfile.close()

    app = FastAPI(
        title="Cue", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.store, app.state.engine = store, engine
    static = Path(__file__).parent / "static"

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and (
                urlsplit(origin).netloc != request.headers.get("host")
                or urlsplit(origin).scheme not in ("http", "https")
            ):
                return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
            if request.method in ("POST", "PUT", "PATCH"):
                size = 0
                chunks = []
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > 12 * 1024 * 1024:
                        return JSONResponse({"detail": "请求过大"}, status_code=413)
                    chunks.append(chunk)
                request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if (
            request.url.path.startswith("/api/posters/") or request.url.path.startswith("/static/posters/")
        ) and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=604800"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(DemoModeBlocked)
    async def demo_blocked_error(request, exc):
        return JSONResponse({"detail": str(exc), "demo_mode": True}, status_code=403)

    @app.exception_handler(ValueError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Framework defaults echo invalid input, potentially including supplied credentials.
        return JSONResponse({"detail": "参数格式不正确，请检查必填字段和输入类型"}, status_code=422)

    @app.get("/healthz")
    def health():
        return {"status": "ok", "version": __version__, "demo_mode": is_demo}

    @app.get("/api/overview")
    def overview():
        if is_demo:
            return {
                "counts": {},
                "connections": [],
                "subscriptions": 0,
                "events": [],
                "worker": {"enabled": False, "last_tick": 0, "message": ""},
                "demo_mode": True,
            }
        return {
            "counts": dict(Counter(t["status"] for t in store.tasks())),
            "connections": store.connections(),
            "subscriptions": len(store.subscriptions()),
            "events": store.events(),
            "worker": {"enabled": worker, "last_tick": engine.last_tick, "message": engine.worker_error},
        }

    @app.get("/api/connections")
    def connections():
        return [] if is_demo else store.connections()

    @app.post("/api/connections")
    def connection_save(body: Connection):
        _guard_demo()
        if body.kind == "p115":
            if set(body.config) - {"cookie", "root", "account", "uid"}:
                raise ValueError("不支持的 115 配置字段")
        else:
            if set(body.config) - {"url", "token", "root", "strip_prefix", "username", "password"}:
                raise ValueError("不支持的连接配置字段")
            if body.kind == "cd2" and not body.config.get("root", "").startswith("/"):
                raise ValueError("请填写 CD2 内的完整入库路径")
        return store.save_connection(body.model_dump(exclude_none=True))

    @app.delete("/api/connections/{cid}")
    def connection_delete(cid: str):
        _guard_demo()
        store.delete_connection(cid)
        return {"ok": True}

    @app.post("/api/connections/{cid}/test")
    def connection_test(cid: str):
        _guard_demo()
        c = store.connection(cid, private=True)
        if not c:
            raise ValueError("连接不存在")
        adapter = None
        try:
            if c["kind"] == "p115":
                adapter = P115Direct(c["config"])
                info = adapter.user_info()
                rem = f"，剩余空间 {info['space_remain']}" if info.get("space_remain") else ""
                return {"ok": True, "message": f"已连上 115（{info['account']}）{rem}"}
            if c["kind"] == "cd2":
                adapter = CD2(c["config"])
                entries = adapter.ls(c["config"].get("root", "/"))
                return {"ok": True, "message": f"目录可读，共 {len(entries)} 个条目；写入能力在下载时验证"}
            adapter = engine.source(c)
            adapter.search("__cinebridge_connection_test__")
            return {"ok": True, "message": "资源源可访问"}
        except Exception as exc:
            msg = str(exc) if isinstance(exc, ValueError) else "连接测试失败，请检查网络与登录状态"
            raise ValueError(msg) from None
        finally:
            if adapter:
                if hasattr(adapter, "close"):
                    adapter.close()
                elif hasattr(adapter, "http"):
                    adapter.http.close()

    @app.get("/api/search")
    def search(q: str = ""):
        if not 1 <= len(q.strip()) <= 100:
            raise ValueError("请输入 1 至 100 字的关键词")
        return engine.search(q.strip())

    @app.post("/api/import")
    def import_resource(body: Import):
        _guard_demo()
        if body.torrent:
            try:
                magnet = torrent_magnet(base64.b64decode(body.torrent, validate=True))
            except Exception:
                raise ValueError("种子文件无效或暂不支持") from None
        else:
            magnet = body.magnet
            magnet_hash(magnet)
        item = dict(parse_release(body.title), magnet=magnet, size=0, format="magnet")
        if body.year:
            item["year"] = body.year
        return store.cache_resource(item, "import")

    @app.post("/api/resources/{rid}/resolve")
    def resolve_resource(rid: str):
        try:
            mag = engine.resolve(rid)
            return {"magnet": mag, "info_hash": magnet_hash(mag)}
        except ValueError as exc:
            raise ValueError(str(exc) or "资源解析失败，请检查资源源和种子格式") from None
        except Exception:
            raise ValueError("资源解析失败，请检查资源源和种子格式") from None

    @app.get("/api/tasks")
    def tasks():
        return [] if is_demo else store.tasks()

    @app.post("/api/tasks")
    def task_create(body: Task):
        _guard_demo()
        try:
            task = engine.enqueue_resource(body.resource_id, body.downloader_id)
            engine.wake()
            return task
        except ValueError as exc:
            raise ValueError(str(exc) or "无法创建任务，请检查资源和下载连接") from None
        except Exception:
            raise ValueError("无法创建任务，请检查资源和下载连接") from None

    @app.delete("/api/tasks/{tid}")
    def task_delete(tid: str):
        _guard_demo()
        with engine.lock:
            store.delete_task(tid)
        return {"ok": True}

    @app.post("/api/tasks/{tid}/{action}")
    def task_action(tid: str, action: Literal["cancel", "retry"], body: RetryOptions | None = None):
        _guard_demo()
        woke = False
        with engine.lock:
            task = store.task(tid)
            if not task:
                raise ValueError("任务不存在")
            if action == "retry" and task["status"] in ("failed", "cancelled"):
                store.update_task(tid, status="queued", progress=0, message="已安排重新提交")
                woke = True
            elif (
                action == "retry" and task["status"] == "needs_review" and body and body.confirm_not_submitted
            ):
                store.update_task(tid, status="queued", progress=0, message="用户已核对远端无此任务，安排重新提交")
                woke = True
            elif action == "cancel" and task["status"] == "queued":
                store.update_task(tid, status="cancelled", message="已取消本地待提交任务")
            else:
                raise ValueError("当前状态不允许此操作；已提交任务请在 115 网盘或下载端中处理")
            updated = store.task(tid)
        if woke:
            engine.wake()
        return updated

    @app.get("/api/library")
    def library():
        return [] if is_demo else [t for t in store.tasks() if t["status"] == "completed"]

    @app.get("/api/library/browse")
    def browse_library(connection_id: str, path: str = ""):
        _guard_demo()
        c = store.connection(connection_id, private=True)
        if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            raise ValueError("请先连接 115 网盘")
        root = posixpath.normpath(c["config"].get("root", "/"))
        requested = posixpath.normpath(path or root)
        if requested != root and not requested.startswith(root.rstrip("/") + "/"):
            raise ValueError("只能浏览已配置的片库目录")
        adapter = P115Direct(c["config"]) if c["kind"] == "p115" else CD2(c["config"])
        try:
            items = adapter.ls(requested)
            items = sorted(items, key=lambda f: (not f["is_dir"], f["name"].casefold()))
            return {
                "path": requested,
                "root": root,
                "parent": posixpath.dirname(requested) if requested != root else "",
                "items": items,
            }
        except Exception:
            raise ValueError("片库暂时无法读取，请检查 115 连接") from None
        finally:
            adapter.close()

    @app.get("/api/subscriptions")
    def subscriptions():
        return [] if is_demo else store.subscriptions()

    @app.post("/api/subscriptions")
    def subscription_save(body: Subscription):
        _guard_demo()
        if body.auto_download:
            c = store.connection(body.downloader_id)
            if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
                raise ValueError("自动下载需要已启用的 115 连接")
        if body.id:
            old = store.subscription(body.id)
            if not old:
                raise ValueError("订阅不存在")
            if old["user_id"] != body.user_id or set(old["statuses"]) != set(body.statuses):
                raise ValueError("变更账号或片单范围请新建订阅，避免混用历史基线")
        return store.save_subscription(body.model_dump(exclude_none=True))

    @app.post("/api/subscriptions/{sid}/sync")
    def subscription_sync(sid: str):
        _guard_demo()
        engine.sync(sid)
        return store.subscription(sid)

    @app.get("/api/watchlist")
    def watchlist():
        if is_demo:
            return []
        out = []
        for row in store.watchlist():
            cover = row.pop("cover", "")
            row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
            out.append(row)
        return out

    @app.post("/api/watchlist/watch-all")
    def watchlist_watch_all():
        _guard_demo()
        updated = store.watch_all_baseline()
        engine.trigger_search_async()
        return {"ok": True, "updated": updated}

    @app.post("/api/watchlist/{wid}/watch")
    def watchlist_watch_one(wid: str):
        _guard_demo()
        row = store.watch_item(wid)
        cover = row.pop("cover", "")
        row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
        engine.trigger_search_async()
        return row

    poster_dir = store.directory / "posters"
    poster_guard = threading.Lock()
    poster_locks: dict[str, threading.Lock] = {}
    poster_failures: dict[str, float] = {}
    poster_sem = threading.BoundedSemaphore(4)
    poster_fail_ttl = 60.0

    def image_type(data):
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        return None

    def poster_response(path):
        with open(path, "rb") as f:
            head = f.read(16)
        return FileResponse(path, media_type=image_type(head) or "image/jpeg")

    def _poster_lock(subject_id: str) -> threading.Lock:
        with poster_guard:
            lock = poster_locks.get(subject_id)
            if lock is None:
                if len(poster_locks) >= 512:
                    idle = [k for k, lk in poster_locks.items() if not lk.locked()]
                    for k in idle[:256]:
                        poster_locks.pop(k, None)
                lock = threading.Lock()
                poster_locks[subject_id] = lock
            return lock

    @app.get("/api/posters/{subject_id}")
    def poster(subject_id: str):
        if not re.fullmatch(r"[0-9]{1,20}", subject_id):
            return JSONResponse({"detail": "海报不存在"}, status_code=404)
        path = poster_dir / f"{subject_id}.jpg"
        if path.is_file():
            return poster_response(path)
        now = time.time()
        with poster_guard:
            fail_ts = poster_failures.get(subject_id, 0.0)
            if fail_ts and now - fail_ts < poster_fail_ttl:
                return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)

        with _poster_lock(subject_id):
            if path.is_file():
                return poster_response(path)
            now = time.time()
            with poster_guard:
                fail_ts = poster_failures.get(subject_id, 0.0)
                if fail_ts and now - fail_ts < poster_fail_ttl:
                    return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)
            cover = store.watchlist_cover(subject_id)
            if not cover:
                return JSONResponse({"detail": "海报不存在"}, status_code=404)
            try:
                with poster_sem:
                    data = fetch_poster(cover)
                if not image_type(data):
                    raise ValueError("海报格式不正确")
            except Exception:
                with poster_guard:
                    if len(poster_failures) >= 512:
                        cutoff = time.time() - poster_fail_ttl
                        stale = [k for k, ts in poster_failures.items() if ts <= cutoff]
                        for k in stale or list(poster_failures.keys())[:128]:
                            poster_failures.pop(k, None)
                    poster_failures[subject_id] = time.time()
                return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)
            poster_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=poster_dir, suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
            except Exception:
                Path(tmp).unlink(missing_ok=True)
                raise
            with poster_guard:
                poster_failures.pop(subject_id, None)
            return poster_response(path)

    def _active_drive(conns_list=None):
        all_conns = conns_list if conns_list is not None else store.connections()
        conns = [c for c in all_conns if c["kind"] in DRIVE_KINDS and c["enabled"]]
        p115s = [c for c in conns if c["kind"] == "p115"]
        return p115s[0] if p115s else (conns[0] if conns else None)

    shortcut_file = Path(__file__).parent / "shortcuts" / "Cue识屏入库.shortcut"

    @app.get("/api/cue/state")
    def cue_state():
        has_shortcut = shortcut_file.is_file()
        if is_demo:
            has_source = bool(engine.default_gateway) or not no_default
            return {
                "version": __version__,
                "demo_mode": True,
                "shortcut_available": has_shortcut,
                "mode": "magnet",
                "setup_done": True,
                "has_115": False,
                "has_source": has_source,
                "drive": None,
                "sources": [],
                "connections": [],
                "douban": None,
                "watchlist": [],
                "tasks": [],
                "worker": {"enabled": False, "last_tick": 0, "message": ""},
            }
        conns = store.connections()
        sources = [c for c in conns if c["kind"] not in DRIVE_KINDS and c["enabled"]]
        drive = _active_drive(conns)
        subs = store.subscriptions()
        mode = store.get_setting("mode", "")
        if not mode:
            mode = "115" if drive else ""
        setup_done = store.get_setting("setup_done", "") == "1" or bool(drive) or mode == "magnet"
        wl = []
        for row in store.watchlist():
            cover = row.pop("cover", "")
            row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
            wl.append(row)
        has_source = bool(sources) or bool(engine.default_gateway) or not no_default
        return {
            "version": __version__,
            "demo_mode": False,
            "shortcut_available": has_shortcut,
            "mode": mode or ("115" if drive else "magnet"),
            "setup_done": setup_done,
            "has_115": bool(drive),
            "has_source": has_source,
            "drive": drive,
            "sources": sources,
            "connections": conns,
            "douban": subs[0] if subs else None,
            "watchlist": wl,
            "tasks": store.tasks(),
            "worker": {"enabled": worker, "last_tick": engine.last_tick, "message": engine.worker_error},
        }

    @app.post("/api/cue/mode")
    def cue_set_mode(body: CueModeBody):
        _guard_demo()
        store.set_setting("mode", body.mode)
        if body.setup_done:
            store.set_setting("setup_done", "1")
        # Sync existing Douban subscription auto_download flag seamlessly
        drive = _active_drive()
        subs = store.subscriptions()
        if subs:
            sub = dict(subs[0])
            if body.mode == "115" and drive:
                sub["auto_download"] = True
                sub["downloader_id"] = drive["id"]
            elif body.mode == "magnet":
                sub["auto_download"] = False
            store.save_subscription(sub)
        return cue_state()

    @app.post("/api/cue/douban")
    def cue_save_douban(body: CueDoubanBody):
        _guard_demo()
        uid = extract_douban_user_id(body.input)
        drive = _active_drive()
        mode = store.get_setting("mode", "") or ("115" if drive else "magnet")
        auto_dl = bool(drive) and mode == "115"
        subs = store.subscriptions()
        if subs and subs[0]["user_id"] == uid:
            sub = store.save_subscription(
                {
                    **subs[0],
                    "enabled": body.enabled,
                    "auto_download": auto_dl,
                    "downloader_id": drive["id"] if auto_dl else "",
                }
            )
        else:
            for old in subs:
                store.delete_subscription(old["id"])
            sub = store.save_subscription(
                {
                    "name": "我的豆瓣想看",
                    "user_id": uid,
                    "statuses": ["wish"],
                    "auto_download": auto_dl,
                    "import_history": False,
                    "downloader_id": drive["id"] if auto_dl else "",
                    "enabled": body.enabled,
                }
            )
        sync_error = ""
        if body.enabled:
            try:
                if getattr(engine.sync, "__func__", None) is Engine.sync:
                    engine.sync_with_fast_preview(sub["id"])
                else:
                    engine.sync(sub["id"])
            except Exception as exc:
                sync_error = str(exc)
        return {"subscription": store.subscription(sub["id"]), "sync_error": sync_error}

    @app.delete("/api/cue/douban")
    def cue_delete_douban():
        _guard_demo()
        for old in store.subscriptions():
            store.delete_subscription(old["id"])
        return {"ok": True}

    @app.delete("/api/cue/115")
    def cue_unbind_115():
        _guard_demo()
        with engine.lock:
            store.unbind_p115()
            if not _active_drive():
                store.set_setting("mode", "magnet")
        return cue_state()

    @app.post("/api/115/qr/start")
    def api_115_qr_start(body: QrStartBody | None = None):
        _guard_demo()
        app_name = body.app if body else "alipaymini"
        tok = qr_start(app_name)
        tok["image_url"] = f"/api/115/qr/image?uid={tok['uid']}&app={tok['app']}"
        return tok

    @app.get("/api/115/qr/image")
    def api_115_qr_image(uid: str, app: str = "alipaymini"):
        _guard_demo()
        png = qr_image(uid, app)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/115/qr/poll")
    def api_115_qr_poll(body: QrPollBody):
        _guard_demo()
        res = qr_poll(body.uid, body.time, body.sign, body.app)
        if res.get("state") != "confirmed":
            return res
        root = (body.root or "/Cue影音").strip() or "/Cue影音"
        if not root.startswith("/"):
            root = "/" + root
        # Save or update native p115 connection
        existing = [c for c in store.connections() if c["kind"] == "p115"]
        cid = existing[0]["id"] if existing else "p115-direct"
        conn = store.save_connection(
            {
                "id": cid,
                "name": f"115 · {res['account']}",
                "kind": "p115",
                "config": {
                    "cookie": res["cookie"],
                    "account": res["account"],
                    "uid": res["user_id"],
                    "root": root,
                },
                "enabled": True,
            }
        )
        # 扫码绑定时不再强行在网盘根目录预建 /Cue影音，留到真正首次下载任务入库时按用户选定目录创建
        store.set_setting("mode", "115")
        store.set_setting("setup_done", "1")
        # Auto-enable Douban auto_download if a subscription already exists
        subs = store.subscriptions()
        if subs:
            sub = dict(subs[0])
            sub["auto_download"] = True
            sub["downloader_id"] = cid
            store.save_subscription(sub)
        return {"state": "confirmed", "account": res["account"], "connection": conn}

    @app.get("/api/115/folders")
    def api_115_folders(path: str = "/"):
        _guard_demo()
        drive = _active_drive()
        if not drive:
            raise ValueError("尚未绑定 115 网盘")
        full = store.connection(drive["id"], private=True)
        is_p115 = full["kind"] == "p115"
        adapter = P115Direct(full["config"]) if is_p115 else CD2(full["config"])
        try:
            raw_items = (
                adapter.ls_dirs(path or "/") if hasattr(adapter, "ls_dirs") else adapter.ls(path or "/")
            )
            items = [x for x in raw_items if x.get("is_dir")]
            items.sort(key=lambda x: x["name"].casefold())
            return {"path": path or "/", "current_root": full["config"].get("root", "/Cue影音"), "folders": items}
        finally:
            adapter.close()

    @app.post("/api/115/folder")
    def api_115_set_folder(body: P115FolderBody):
        _guard_demo()
        drive = _active_drive()
        if not drive:
            raise ValueError("尚未绑定 115 网盘")
        root = body.root.strip()
        if not root.startswith("/"):
            root = "/" + root
        full = store.connection(drive["id"], private=True)
        if body.create:
            adapter = P115Direct(full["config"]) if full["kind"] == "p115" else CD2(full["config"])
            try:
                adapter.prepare(root)
            finally:
                adapter.close()
        cfg = dict(full["config"], root=root)
        return store.save_connection(
            {"id": full["id"], "name": full["name"], "kind": full["kind"], "config": cfg, "enabled": True}
        )

    @app.post("/api/cue/shortcut")
    async def api_cue_shortcut(request: Request, format: str = "json"):
        as_text = (format or "").strip().lower() == "text"
        ctype = (request.headers.get("content-type") or "").lower()
        raw_bytes = await request.body()
        q_val, t_val, auto_enq = "", "", True
        try:
            if "application/json" in ctype or raw_bytes.lstrip().startswith(b"{"):
                import json as _json

                payload = _json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
                body = ShortcutBody(**payload)
                q_val, t_val, auto_enq = body.query, body.text, body.auto_enqueue
            else:
                from urllib.parse import parse_qs as _pqs

                parsed_form = _pqs(raw_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
                q_val = (parsed_form.get("query") or [""])[0][:300]
                t_val = (parsed_form.get("text") or [""])[0][:20000]
                if not q_val and not t_val and raw_bytes:
                    t_val = raw_bytes.decode("utf-8", errors="replace")[:20000]
        except Exception:
            if as_text:
                return Response("请求格式无法识别，请更新快捷指令后重试", media_type="text/plain; charset=utf-8")
            raise ValueError("快捷指令参数格式不正确") from None

        def _err_out(msg: str):
            if as_text:
                return Response(msg, media_type="text/plain; charset=utf-8")
            raise ValueError(msg)

        cands = extract_shortcut_candidates(q_val, t_val)
        if not cands:
            return _err_out("未在当前画面识别到电影或剧集名称，请切到有片名的画面重试")
        chosen = None
        matched_query = ""
        last_err = ""
        for cand in cands:
            res = engine.search(cand)
            items = res.get("items") or []
            if not items:
                if res.get("errors"):
                    last_err = res["errors"][0].get("message") or ""
                continue
            strict = choose_candidate(cand, None, items)
            if strict:
                chosen = strict
                matched_query = cand
                break
            ranked = sorted(
                items,
                key=lambda r: (
                    int(r.get("resolution") or 0),
                    1 if re.search(r"中字|中文字幕|国语|简繁|双语", str(r.get("name") or "")) else 0,
                    int(r.get("size") or 0),
                ),
                reverse=True,
            )
            chosen = ranked[0]
            matched_query = cand
            break
        if not chosen:
            return _err_out(last_err or f"暂未找到《{cands[0]}》的高清片源")

        clean_title = clean_folder_title(chosen.get("title") or matched_query)
        res_num = int(chosen.get("resolution") or 0)
        res_label = "4K UHD" if res_num >= 2160 else (f"{res_num}P" if res_num >= 720 else "高清")
        drive = None if is_demo else _active_drive()
        mode = "magnet" if is_demo else (store.get_setting("mode", "") or ("115" if drive else "magnet"))

        if not is_demo and auto_enq and mode == "115" and drive:
            try:
                task = engine.enqueue_resource(chosen["id"], drive["id"])
                engine.wake()
            except Exception as exc:
                return _err_out(str(exc) if isinstance(exc, ValueError) else "提交 115 离线任务失败")
            msg = f"已自动入库 115：《{clean_title}》（{res_label}）"
            if as_text:
                return Response(msg, media_type="text/plain; charset=utf-8")
            return {
                "ok": True,
                "action": "queued_115",
                "query": matched_query,
                "title": clean_title,
                "resource_name": chosen.get("name") or clean_title,
                "resolution": res_num,
                "magnet": task["magnet"],
                "task_id": task["id"],
                "message": msg,
            }

        try:
            mag = chosen.get("magnet") or engine.resolve(chosen["id"])
        except Exception as exc:
            return _err_out(str(exc) if isinstance(exc, ValueError) else "提取高清磁力链失败")
        msg = f"已找到《{clean_title}》（{res_label}）高清磁力链"
        if as_text:
            return Response(f"{msg}\n{mag}", media_type="text/plain; charset=utf-8")
        return {
            "ok": True,
            "action": "magnet",
            "query": matched_query,
            "title": clean_title,
            "resource_name": chosen.get("name") or clean_title,
            "resolution": res_num,
            "magnet": mag,
            "message": msg,
        }

    @app.get("/api/cue/shortcut.shortcut")
    def api_cue_shortcut_download():
        if not shortcut_file.is_file():
            return JSONResponse({"detail": "快捷指令文件不存在"}, status_code=404)
        return FileResponse(
            shortcut_file,
            media_type="application/octet-stream",
            filename="Cue识屏入库.shortcut",
        )

    @app.get("/api/diagnostics")
    def diagnostics():
        if is_demo:
            return {
                "app": "Cue",
                "version": __version__,
                "demo_mode": True,
                "mode": "magnet",
                "connections": [],
                "subscriptions": 0,
                "tasks_summary": {},
                "worker_error": "",
                "recent_events": [],
            }
        conns = store.connections()
        return {
            "app": "Cue",
            "version": __version__,
            "mode": store.get_setting("mode", ""),
            "connections": [
                {
                    "kind": c["kind"],
                    "name": "115 网盘" if c["kind"] == "p115" else c["name"],
                    "enabled": bool(c["enabled"]),
                    "root": c["config"].get("root", ""),
                }
                for c in conns
            ],
            "subscriptions": len(store.subscriptions()),
            "tasks_summary": dict(Counter(t["status"] for t in store.tasks())),
            "worker_error": engine.worker_error,
            "recent_events": [e["message"] for e in store.events()[:12]],
        }

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    app.mount("/static", StaticFiles(directory=static), name="static")
    return app
