import contextlib
import json
import re
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from .cd2 import CD2
from .connectors import (
    AlistSource,
    DoubanSource,
    GatewaySource,
    JsonSource,
    choose_candidate,
    safe_poster_url,
)
from .core import magnet_hash
from .p115 import P115Direct

DRIVE_KINDS = ("p115", "cd2")
DEFAULT_PUBLIC_GATEWAY = "https://cue-api.nyork.cn"
BUILTIN_SOURCE_ID = "builtin-gateway"


def _default_downloader(connection):
    if connection["kind"] == "p115":
        return P115Direct(connection["config"])
    return CD2(connection["config"])


class Engine:
    SEARCH_CACHE_TTL = 120.0

    def __init__(self, store, downloader_factory=None, default_gateway: str = ""):
        self.store = store
        self.downloader_factory = downloader_factory or _default_downloader
        self.default_gateway = (default_gateway or "").strip()
        self.lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._search_waiting_lock = threading.Lock()
        self._syncing_sids: set[str] = set()
        self._search_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.last_tick = 0
        self.worker_error = ""

    def wake(self):
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()

    def _builtin_source_conn(self) -> dict:
        return {
            "id": BUILTIN_SOURCE_ID,
            "name": "云端片源网关",
            "kind": "gateway",
            "config": {"url": self.default_gateway or DEFAULT_PUBLIC_GATEWAY, "token": ""},
            "enabled": True,
        }

    def source(self, connection):
        return {"alist": AlistSource, "json": JsonSource, "gateway": GatewaySource}[connection["kind"]](
            connection["config"]
        )

    def search(self, query):
        results = self.store.imported_resources(query)
        errors = []
        active_sources = [
            c
            for c in self.store.connections(private=True)
            if c["kind"] not in DRIVE_KINDS and c["enabled"]
        ]
        if not active_sources and self.default_gateway:
            active_sources = [self._builtin_source_conn()]
        if not active_sources:
            return {"items": results, "errors": errors}

        q_clean = query.strip()
        cache_key = (
            q_clean.casefold(),
            tuple(
                (c["id"], c["kind"], c["config"].get("url", ""), c["config"].get("root", ""))
                for c in active_sources
            ),
        )
        now = time.time()
        with self.lock:
            cached = self._search_cache.get(cache_key)
            if cached and now - cached[0] < self.SEARCH_CACHE_TTL:
                return {"items": results + [dict(x) for x in cached[1]], "errors": []}

        # 若搜索词是“中文 + 空格 + 数字”（如 "沙丘 2"），优先用紧凑词 "沙丘2" 补充检索避免网关空格分词丢失主片源
        compact_q = re.sub(r"([\u4e00-\u9fff])\s+(\d+)\b", r"\1\2", q_clean)
        query_variants = [compact_q, q_clean] if compact_q != q_clean else [q_clean]

        remote_items = []
        for c in active_sources:
            source = self.source(c)
            merged_raw = []
            seen_refs = set()
            last_exc: Exception | None = None
            try:
                for idx_q, qv in enumerate(query_variants):
                    try:
                        batch = source.search(qv)
                    except Exception as exc:
                        last_exc = exc
                        if idx_q == 0 and len(query_variants) > 1:
                            continue
                        break
                    for item in batch:
                        dedup_k = item.get("ref") or item.get("path") or item.get("magnet") or item.get("name")
                        if dedup_k and dedup_k in seen_refs:
                            continue
                        if dedup_k:
                            seen_refs.add(dedup_k)
                        merged_raw.append(item)
                    # 紧凑片名（如“沙丘2”）已命中充足片源时，无需再发第二次带空格的冗余慢请求
                    if idx_q == 0 and len(merged_raw) >= 5:
                        break
                if merged_raw:
                    remote_items.extend(self.store.cache_resources(merged_raw, c["id"]))
                elif last_exc is not None:
                    raise last_exc
            except Exception as exc:
                msg = (
                    str(exc)
                    if isinstance(exc, ValueError) and str(exc).strip()
                    else "搜索失败，请检查片源连接或网络"
                )
                errors.append({"source": c["name"], "message": msg})
            finally:
                source.http.close()

        if not errors:
            with self.lock:
                if len(self._search_cache) >= 128:
                    cutoff = time.time() - self.SEARCH_CACHE_TTL
                    self._search_cache = {k: v for k, v in self._search_cache.items() if v[0] > cutoff}
                    if len(self._search_cache) >= 128:
                        oldest = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                        self._search_cache.pop(oldest, None)
                self._search_cache[cache_key] = (time.time(), [dict(x) for x in remote_items])

        results.extend(remote_items)
        return {"items": results, "errors": errors}

    def resolve(self, rid):
        item = self.store.resource(rid)
        if not item:
            raise ValueError("资源不存在，请重新搜索")
        if item.get("magnet"):
            magnet_hash(item["magnet"])
            return item["magnet"]
        if item.get("source_id") == BUILTIN_SOURCE_ID:
            c = self._builtin_source_conn()
        else:
            c = self.store.connection(item["source_id"], private=True)
        if not c or not c["enabled"]:
            raise ValueError("资源源已停用")
        source = self.source(c)
        try:
            magnet = source.resolve(item)
        finally:
            source.http.close()
        h = magnet_hash(magnet)
        self.store.update_resource_magnet(rid, magnet)
        with self.lock:
            for _, items in self._search_cache.values():
                for cached_item in items:
                    if cached_item.get("id") == rid:
                        cached_item["magnet"] = magnet
                        cached_item["info_hash"] = h
        return magnet

    def enqueue_resource(self, rid, downloader_id=""):
        if not downloader_id:
            choices = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
            if choices:
                # Prefer native p115 over cd2 if both exist
                p115s = [c for c in choices if c["kind"] == "p115"]
                downloader_id = (p115s[0] if p115s else choices[0])["id"]
        item = self.store.resource(rid)
        c = self.store.connection(downloader_id, private=True)
        if not item or not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            raise ValueError("请选择有效资源和已启用的 115 连接")
        return self.store.enqueue(item["title"], self.resolve(rid), c["id"], c["config"].get("root", "/Cue影音"))

    def tick(self):
        with self._tick_lock:
            self._tick()
            self.last_tick = time.time()

    def _safe_update_polled_task(self, tid, **fields):
        with self.lock:
            cur = self.store.task(tid)
            if not cur or cur["status"] in ("queued", "cancelled"):
                return
            self.store.update_task(tid, **fields)

    def _tick(self):
        while not self.stop_event.is_set():
            task = self.store.claim()
            if not task:
                break
            connection = self.store.connection(task["downloader_id"], private=True)
            remote = None
            try:
                if not connection or not connection["enabled"]:
                    raise ValueError("下载连接不可用或已停用")
                remote = self.downloader_factory(connection)
                remote.prepare(task["folder"])
            except Exception as exc:
                if isinstance(exc, ValueError) and str(exc).strip():
                    msg = str(exc)
                else:
                    msg = (
                        "准备 115 目录失败，请检查扫码登录态与目录权限"
                        if connection and connection.get("kind") == "p115"
                        else "准备目录失败；请检查 CD2 连接和目录权限"
                    )
                with self.lock:
                    self.store.update_task(task["id"], status="failed", message=msg)
            else:
                try:
                    remote.submit(task["magnet"], task["folder"])
                    with self.lock:
                        self.store.update_task(
                            task["id"], status="submitted", message="已提交到离线队列，等待远端下载"
                        )
                except ValueError as exc:
                    with self.lock:
                        self.store.update_task(
                            task["id"],
                            status="failed",
                            message=str(exc).strip() or "115 离线添加失败，请检查配额或登录状态",
                        )
                except Exception:
                    with self.lock:
                        self.store.update_task(
                            task["id"],
                            status="needs_review",
                            message="提交超时结果待核对，将自动核查远端；不会自动重复提交",
                        )
            finally:
                if remote and hasattr(remote, "close"):
                    remote.close()
        for task in self.store.tasks():
            if task["status"] not in ("submitted", "downloading", "downloaded", "needs_review"):
                continue
            remote = None
            try:
                connection = self.store.connection(task["downloader_id"], private=True)
                if not connection or not connection["enabled"]:
                    continue
                remote = self.downloader_factory(connection)
                status = remote.status(task["info_hash"], task["folder"])
                if status["status"] == "finished" or task["status"] == "downloaded":
                    self._safe_update_polled_task(
                        task["id"], status="downloaded", progress=100, message="下载完成，正在验证媒体文件"
                    )
                    files = remote.media_files(task["folder"])
                    if files:
                        self._safe_update_polled_task(
                            task["id"],
                            status="completed",
                            files=files,
                            message="远端下载完成，媒体文件已验证",
                        )
                        self.store.event("任务完成，媒体文件已验证")
                elif status["status"] in ("pending", "downloading"):
                    self._safe_update_polled_task(
                        task["id"], status="downloading", progress=status["progress"], message="远端正在下载"
                    )
                elif status["status"] == "error":
                    err_msg = (
                        "115 离线下载失败，可稍后重试"
                        if connection.get("kind") == "p115"
                        else "远端下载失败，请先处理 CD2 中的失败任务再重试"
                    )
                    self._safe_update_polled_task(task["id"], status="failed", message=err_msg)
            except Exception:
                self._safe_update_polled_task(task["id"], message="暂时无法核对远端状态，将在下一轮重试")
            finally:
                if remote and hasattr(remote, "close"):
                    remote.close()

    def ingest(self, sid, items, snapshot=None, finalize_init: bool = True, nickname: str = ""):
        sub = self.store.subscription(sid)
        if not sub:
            return
        baseline = not sub.get("initialized") and not sub.get("import_history", False)
        if not sub.get("initialized") and finalize_init:
            sub["baseline_date"] = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        clean_nick = nickname or (snapshot.get("nickname", "") if isinstance(snapshot, dict) else "")
        if clean_nick:
            sub["nickname"] = clean_nick
        if snapshot and finalize_init:
            sub["snapshot"] = snapshot
            sub["visibility_guard"] = sub.get("visibility_guard", False) or snapshot.get(
                "visibility_gap", False
            )
        with self.store.db() as db:
            for item in items:
                item_status = "baseline" if baseline else "waiting"
                if not baseline and sub.get("visibility_guard") and not sub.get("import_history"):
                    try:
                        marked = datetime.strptime(item.get("marked_date", ""), "%Y-%m-%d").date().isoformat()
                    except ValueError:
                        marked = ""
                    if not marked or marked == sub.get("baseline_date"):
                        item_status = "needs_review"
                    elif marked < sub.get("baseline_date", ""):
                        item_status = "baseline"
                cover = safe_poster_url(item.get("cover", ""))
                db.execute(
                    "INSERT OR IGNORE INTO watchlist(id,subscription_id,subject_id,title,year,status,cover) VALUES (?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        sid,
                        item["subject_id"],
                        item["title"],
                        item.get("year"),
                        item_status,
                        cover,
                    ),
                )
                if cover:
                    # Only refresh artwork on existing rows; status/baseline stay untouched.
                    db.execute(
                        "UPDATE watchlist SET cover=? WHERE subscription_id=? AND subject_id=? AND cover!=?",
                        (cover, sid, item["subject_id"], cover),
                    )
            if finalize_init:
                sub.update(
                    initialized=True,
                    last_poll=time.time(),
                    message=(
                        f"已同步公开可见 {len(items)} 条"
                        + (
                            f"，页面标注 {snapshot['declared']} 条"
                            if snapshot and snapshot.get("visibility_gap")
                            else ""
                        )
                        + ("；历史基线已保留" if baseline else "")
                    ),
                )
            else:
                sub.update(
                    message=f"已加载最新 {len(items)} 条，后台正在继续同步其余想看片单…",
                )
            db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(sub), sid))

    def trigger_search_async(self):
        self.wake()

        def _bg():
            with contextlib.suppress(Exception):
                self.search_waiting()
                self.wake()

        threading.Thread(target=_bg, daemon=True, name="cinebridge-search-now").start()

    def sync(self, sid, manual: bool = True):
        cooldown = 15 if manual else 600
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                raise ValueError("豆瓣片单正在同步中，请稍候")
            prev_attempt = sub.get("last_attempt", 0)
            elapsed = time.time() - prev_attempt
            if elapsed < cooldown:
                wait_s = max(1, int(cooldown - elapsed))
                if manual:
                    raise ValueError(f"刚刚同步过，请等 {wait_s} 秒后再试")
                raise ValueError("距离上次自动同步不足 10 分钟，请稍后再试")
            self._syncing_sids.add(sid)
            self.store.save_subscription(dict(sub, last_attempt=time.time()))
            user_id = sub["user_id"]
            statuses = list(sub["statuses"])

        source = DoubanSource(allow_truncate=True)
        try:
            items = source.fetch(user_id, statuses)
            with self.lock:
                if self.store.subscription(sid):
                    self.ingest(
                        sid, items, snapshot=source.snapshot, finalize_init=True, nickname=source.nickname
                    )
        except Exception as exc:
            # Only our own parser errors are safe for display; upstream exceptions can contain URLs/tokens.
            message = (
                str(exc) if isinstance(exc, ValueError) else "豆瓣访问失败，请检查公开片单与网络连接"
            )
            with self.lock:
                cur_sub = self.store.subscription(sid)
                if cur_sub:
                    # 同步失败回滚 last_attempt，允许用户修复后立即重试而不被冷却锁死
                    self.store.save_subscription(dict(cur_sub, last_attempt=prev_attempt, message=message))
            raise ValueError(message) from None
        finally:
            source.http.close()
            with self.lock:
                self._syncing_sids.discard(sid)
        if manual:
            self.trigger_search_async()

    def sync_with_fast_preview(self, sid):
        """首次绑定或保存豆瓣时：前 3 页同步校验并落库预览（<=1.5s），若超过 3 页则后台无缝续拉全量片单。"""
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                return
            prev_attempt = sub.get("last_attempt", 0)
            if time.time() - prev_attempt < 15 and sub.get("initialized"):
                raise ValueError("刚刚同步过，请稍后再试")
            self._syncing_sids.add(sid)
            self.store.save_subscription(dict(sub, last_attempt=time.time()))
            user_id = sub["user_id"]
            statuses = list(sub["statuses"])

        ready_evt = threading.Event()
        result_box: dict = {"error": None}

        def _worker():
            source = DoubanSource(allow_truncate=True)

            def _on_preview(preview_items, preview_snap, preview_nick, is_complete):
                if not is_complete:
                    with self.lock:
                        if self.store.subscription(sid):
                            self.ingest(
                                sid,
                                preview_items,
                                snapshot=preview_snap,
                                finalize_init=False,
                                nickname=preview_nick,
                            )
                    ready_evt.set()

            try:
                items = source.fetch(user_id, statuses, on_preview=_on_preview)
                with self.lock:
                    if self.store.subscription(sid):
                        self.ingest(
                            sid,
                            items,
                            snapshot=source.snapshot,
                            finalize_init=True,
                            nickname=source.nickname,
                        )
            except Exception as exc:
                msg = (
                    str(exc) if isinstance(exc, ValueError) else "豆瓣访问失败，请检查公开片单与网络连接"
                )
                result_box["error"] = msg
                with self.lock:
                    cur_sub = self.store.subscription(sid)
                    if cur_sub:
                        self.store.save_subscription(dict(cur_sub, last_attempt=prev_attempt, message=msg))
            finally:
                source.http.close()
                with self.lock:
                    self._syncing_sids.discard(sid)
                ready_evt.set()
            if not result_box["error"]:
                self.trigger_search_async()

        th = threading.Thread(target=_worker, daemon=True, name="cinebridge-douban-fast")
        th.start()
        ready_evt.wait(timeout=18.0)
        if result_box["error"]:
            raise ValueError(result_box["error"])

    def search_waiting(self):
        if not self._search_waiting_lock.acquire(blocking=False):
            return
        try:
            self._search_waiting_inner()
        finally:
            self._search_waiting_lock.release()

    def _search_waiting_inner(self):
        drive_conns = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
        mode = self.store.get_setting("mode", "") or ("115" if drive_conns else "magnet")
        magnet_mode = mode == "magnet"
        for item in self.store.watchlist():
            if item["status"] != "waiting" or time.time() - item["last_search"] < 6 * 3600:
                continue
            sub = self.store.subscription(item["subscription_id"])
            if not sub or not sub.get("enabled"):
                continue
            want_auto_dl = bool(sub.get("auto_download")) and bool(drive_conns)
            if not want_auto_dl and not magnet_mode:
                continue
            with self.store.db() as db:
                db.execute("UPDATE watchlist SET last_search=? WHERE id=?", (time.time(), item["id"]))
            candidate = choose_candidate(item["title"], item["year"], self.search(item["title"])["items"])
            if not candidate:
                continue
            if want_auto_dl:
                try:
                    task = self.enqueue_resource(candidate["id"], sub.get("downloader_id", ""))
                    with self.store.db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='queued',task_id=? WHERE id=?",
                            (task["id"], item["id"]),
                        )
                    self.wake()
                except Exception:
                    self.store.event("订阅下载提交准备失败，保留片单等待下次重试")
            elif magnet_mode:
                try:
                    magnet = self.resolve(candidate["id"])
                    with self.store.db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='ready_magnet',best_magnet=?,best_name=?,best_resolution=? WHERE id=?",
                            (
                                magnet,
                                candidate.get("name", candidate["title"]),
                                int(candidate.get("resolution") or 0),
                                item["id"],
                            ),
                        )
                except Exception:
                    pass

    def run(self):
        self.store.recover()
        while not self.stop_event.is_set():
            try:
                self.tick()
                for sub in self.store.subscriptions():
                    if sub.get("enabled") and time.time() - sub.get("last_attempt", 0) >= 600:
                        with contextlib.suppress(ValueError):
                            self.sync(sub["id"], manual=False)
                self.search_waiting()
                self.store.cleanup_resources()
                self.worker_error = ""
            except Exception:
                self.worker_error = "后台任务出错，下一轮重试"
            self.wake_event.wait(30)
            self.wake_event.clear()
