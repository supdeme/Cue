import base64
import contextlib
import hashlib
import hmac
import inspect
import ipaddress
import json
import os
import posixpath
import re
import socket
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx

from . import __version__
from .cd2 import CD2
from .connectors import (
    _TLS_CTX,
    AlistSource,
    DoubanRateLimitError,
    DoubanSource,
    GatewaySource,
    JsonSource,
    choose_candidate,
    parse_release,
    safe_poster_url,
)
from .core import (
    clean_folder_title,
    detect_webhook_provider,
    is_blocked_webhook_ip,
    is_safe_user_error,
    normalize_magnet,
    validate_webhook_url,
)
from .p115 import P115AuthError, P115Direct

DRIVE_KINDS = ("p115", "cd2")
DEFAULT_PUBLIC_GATEWAY = "https://cue-api.nyork.cn"
BUILTIN_SOURCE_ID = "builtin-gateway"
WEBHOOK_USER_AGENT = f"Cue-Webhook/{__version__}"
WEBHOOK_TIMEOUT = 5.0
WEBHOOK_RETRY_DELAY = 1.5
_WEBHOOK_PROVIDER_LABELS = {
    "wecom": "企业微信",
    "feishu": "飞书",
    "dingtalk": "钉钉",
    "generic": "通用 JSON",
}
_ORIG_DOUBAN_FETCH = DoubanSource.fetch
_HTML_POLL_INTERVAL = 6 * 3600


def _default_downloader(connection):
    if connection["kind"] == "p115":
        return P115Direct(connection["config"])
    return CD2(connection["config"])


class Engine:
    SEARCH_CACHE_TTL = 120.0

    def __init__(
        self,
        store,
        downloader_factory=None,
        default_gateway: str = "",
        webhook_http_factory=None,
    ):
        self.store = store
        self.downloader_factory = downloader_factory or _default_downloader
        self.default_gateway = (default_gateway or "").strip()
        self.webhook_http_factory = webhook_http_factory
        self._webhook_sem = threading.BoundedSemaphore(4)
        self._webhook_threads_lock = threading.Lock()
        self._webhook_threads: set[threading.Thread] = set()
        self._webhook_retry_delay = WEBHOOK_RETRY_DELAY
        self.lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._search_waiting_lock = threading.Lock()
        self._search_pending = False
        self._syncing_sids: set[str] = set()
        self._search_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._verify_retries: dict[str, int] = {}
        self._last_auth_event_ts = 0.0
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.last_tick = 0
        self.worker_error = ""

    def wake(self):
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()

    def wait_webhooks(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._webhook_threads_lock:
                pending = [th for th in self._webhook_threads if th.is_alive()]
            if not pending:
                return
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            pending[0].join(timeout=min(0.25, rem))

    def _builtin_source_conn(self) -> dict:
        tok = (
            os.environ.get("CUE_DEFAULT_GATEWAY_TOKEN")
            or os.environ.get("CUE_SOURCE_TOKEN")
            or ""
        ).strip()
        return {
            "id": BUILTIN_SOURCE_ID,
            "name": "云端片源网关",
            "kind": "gateway",
            "config": {"url": self.default_gateway or DEFAULT_PUBLIC_GATEWAY, "token": tok},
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
                    if is_safe_user_error(exc)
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
            norm_mag, _ = normalize_magnet(item["magnet"])
            return norm_mag
        if item.get("source_id") == BUILTIN_SOURCE_ID:
            c = self._builtin_source_conn()
        else:
            c = self.store.connection(item["source_id"], private=True)
        if not c or not c["enabled"]:
            raise ValueError("资源源已停用")
        source = self.source(c)
        try:
            raw_magnet = source.resolve(item)
        finally:
            source.http.close()
        magnet, h = normalize_magnet(raw_magnet)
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

    def _safe_update_polled_task(self, tid, **fields) -> bool:
        with self.lock:
            cur = self.store.task(tid)
            if not cur or cur["status"] in ("queued", "cancelled"):
                return False
            was_completed = cur["status"] == "completed"
            self.store.update_task(tid, **fields)
        if fields.get("status") == "completed" and not was_completed:
            self._notify_task_completed(tid)
        return True

    @staticmethod
    def _build_webhook_request(
        event_name: str, payload: dict, secret: str = ""
    ) -> tuple[bytes, dict[str, str]]:
        raw_body_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        raw_body_bytes = raw_body_str.encode("utf-8")
        event_id = str(payload["event_id"])
        ts_str = str(payload["timestamp"])
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": WEBHOOK_USER_AGENT,
            "X-Cue-Event": event_name,
            "X-Cue-Event-Id": event_id,
            "X-Cue-Timestamp": ts_str,
        }
        sec = (secret or "").strip()
        if sec:
            sig_input = f"{ts_str}.{event_id}.{raw_body_str}".encode("utf-8")
            sig_hex = hmac.new(sec.encode("utf-8"), sig_input, hashlib.sha256).hexdigest()
            headers["X-Cue-Signature"] = f"sha256={sig_hex}"
        return raw_body_bytes, headers

    @staticmethod
    def _format_bot_webhook_text(event_name: str, payload: dict, include_meta: bool = False) -> str:
        if event_name == "webhook.test":
            return "Cue 通知：完成事件 Webhook 连通测试成功"
        if include_meta and payload.get("title"):
            title_str = str(payload["title"]).strip()
            yr = payload.get("year")
            res = str(payload.get("resolution") or "").strip().upper()
            film_label = f"《{title_str} ({yr})》" if yr else f"《{title_str}》"
            spec_part = f" [{res}]" if res else ""
            return f"Cue 通知：{film_label}{spec_part} 已完成入库"
        short_tid = str(payload.get("task_id") or "")[:8] or "done"
        return f"Cue 通知：有 1 个观影任务已完成入库（任务 #{short_tid}）"

    @classmethod
    def _prepare_webhook_delivery(
        cls,
        url: str,
        event_name: str,
        payload: dict,
        secret: str = "",
        include_meta: bool = False,
        ts_ms: int | None = None,
    ) -> tuple[str, str, bytes, dict[str, str]]:
        provider = detect_webhook_provider(url) or "generic"
        if provider == "generic":
            body_bytes, headers = cls._build_webhook_request(event_name, payload, secret)
            return provider, url, body_bytes, headers

        text = cls._format_bot_webhook_text(event_name, payload, include_meta=include_meta)
        sec = (secret or "").strip()
        target_url = url

        if provider == "wecom":
            bot_payload: dict[str, object] = {"msgtype": "text", "text": {"content": text}}
        elif provider == "feishu":
            bot_payload = {"msg_type": "text", "content": {"text": text}}
            if sec:
                ts_sec = str(int(payload.get("timestamp") or time.time()))
                str_to_sign = f"{ts_sec}\n{sec}"
                sig = base64.b64encode(
                    hmac.new(str_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
                ).decode("ascii")
                bot_payload["timestamp"] = ts_sec
                bot_payload["sign"] = sig
        else:  # dingtalk
            bot_payload = {"msgtype": "text", "text": {"content": text}}
            if sec:
                eff_ms = (
                    int(ts_ms)
                    if ts_ms is not None
                    else int(float(payload.get("timestamp") or time.time()) * 1000)
                )
                ms_str = str(eff_ms)
                str_to_sign = f"{ms_str}\n{sec}"
                sig = base64.b64encode(
                    hmac.new(
                        sec.encode("utf-8"), str_to_sign.encode("utf-8"), hashlib.sha256
                    ).digest()
                ).decode("ascii")
                u = urlsplit(url)
                base_pairs = [
                    (k, v)
                    for k, v in parse_qsl(u.query, keep_blank_values=True)
                    if k not in ("timestamp", "sign")
                ]
                base_pairs.extend([("timestamp", ms_str), ("sign", sig)])
                target_url = urlunsplit((u.scheme, u.netloc, u.path, urlencode(base_pairs), ""))

        raw_bytes = json.dumps(bot_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": WEBHOOK_USER_AGENT,
        }
        return provider, target_url, raw_bytes, headers

    @staticmethod
    def _evaluate_webhook_response(
        provider: str, status_code: int, body_text: str = ""
    ) -> tuple[bool, str]:
        label = _WEBHOOK_PROVIDER_LABELS.get(provider, "接收端")
        if 300 <= status_code < 400:
            return False, f"接收端返回了重定向（HTTP {status_code}），请直接填写最终接收地址"

        if provider in ("wecom", "feishu", "dingtalk"):
            if status_code != 200:
                return (
                    False,
                    f"{label}机器人返回 HTTP {status_code}（仅 HTTP 200 视为成功），请检查 Webhook 地址",
                )
            try:
                obj = json.loads(body_text or "")
            except ValueError:
                return False, f"{label}机器人响应格式异常（HTTP 200 非 JSON），请检查 Webhook 地址"
            if not isinstance(obj, dict):
                return False, f"{label}机器人响应格式异常，请检查 Webhook 地址"

            if provider in ("wecom", "dingtalk"):
                errcode = obj.get("errcode")
                if errcode is None or errcode != 0:
                    if provider == "dingtalk" and errcode == 310000:
                        return (
                            False,
                            "钉钉机器人安全校验未通过（errcode=310000），请检查加签密钥（SEC...）或自定义关键词（建议包含“Cue”）",
                        )
                    if provider == "wecom" and errcode == 93000:
                        return (
                            False,
                            "企业微信机器人 key 无效或已停用（errcode=93000），请检查 Webhook 地址",
                        )
                    return (
                        False,
                        f"{label}机器人返回错误（errcode={errcode}），请检查机器人配置与密钥",
                    )
                return True, f"测试通知已送达{label}群机器人（HTTP 200）"

            feishu_code = obj.get("code") if "code" in obj else obj.get("StatusCode")
            if feishu_code is None or feishu_code != 0:
                if feishu_code == 19021:
                    return False, "飞书机器人签名校验失败（code=19021），请核对签名密钥"
                if feishu_code == 19024:
                    return (
                        False,
                        "飞书机器人关键词校验未通过（code=19024），请包含关键词“Cue”或改用签名校验",
                    )
                return False, f"飞书机器人返回错误（code={feishu_code}），请检查 Webhook 地址与安全设置"
            return True, "测试通知已送达飞书群机器人（HTTP 200）"

        if 200 <= status_code < 300:
            return True, f"测试通知已送达（HTTP {status_code}）"
        return False, f"接收端返回 HTTP {status_code}，请检查接收端接口或签名密钥"

    def _verify_webhook_target_dns(self, url: str) -> str:
        clean_url = validate_webhook_url(url)
        if not clean_url:
            raise ValueError("请先填写有效的 Webhook 接收地址")
        if self.webhook_http_factory is not None:
            return clean_url
        u = urlsplit(clean_url)
        host = (u.hostname or "").strip().lower().rstrip(".")
        try:
            ipaddress.ip_address(host)
            return clean_url
        except ValueError:
            pass
        port = u.port or (443 if u.scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return clean_url
        for info in infos:
            addr_str = info[4][0]
            if is_blocked_webhook_ip(addr_str):
                raise ValueError("Webhook 域名解析命中受保护的云元数据或保留地址，已拦截")
        return clean_url

    def _post_webhook_once(
        self, url: str, body_bytes: bytes, headers: dict[str, str]
    ) -> tuple[int, str]:
        clean_url = self._verify_webhook_target_dns(url)
        http_client = (
            self.webhook_http_factory()
            if self.webhook_http_factory is not None
            else httpx.Client(
                verify=_TLS_CTX,
                timeout=httpx.Timeout(WEBHOOK_TIMEOUT, connect=WEBHOOK_TIMEOUT),
                follow_redirects=False,
                trust_env=False,
            )
        )
        try:
            resp = http_client.post(clean_url, content=body_bytes, headers=headers)
            raw_text = (resp.text or "")[:8192]
            return int(resp.status_code), raw_text
        finally:
            if hasattr(http_client, "close"):
                http_client.close()

    def send_test_webhook(
        self, url: str, secret: str = "", include_meta: bool = False
    ) -> dict:
        clean_url = validate_webhook_url(url)
        if not clean_url:
            raise ValueError("请先填写有效的 Webhook 接收地址")
        now_f = time.time()
        event_id = uuid.uuid4().hex
        ts = int(now_f)
        payload = {
            "event": "webhook.test",
            "event_id": event_id,
            "timestamp": ts,
            "status": "ok",
        }
        provider, target_url, body_bytes, headers = self._prepare_webhook_delivery(
            clean_url,
            "webhook.test",
            payload,
            secret=secret,
            include_meta=include_meta,
            ts_ms=int(now_f * 1000),
        )
        try:
            code, resp_text = self._post_webhook_once(target_url, body_bytes, headers)
        except ValueError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            return {
                "ok": False,
                "provider": provider,
                "status_code": None,
                "message": "测试连接超时（5 秒未响应），请检查接收端地址与端口",
            }
        except Exception:
            return {
                "ok": False,
                "provider": provider,
                "status_code": None,
                "message": "测试连接失败，请确认接收端服务已启动且网络可达",
            }
        ok, msg = self._evaluate_webhook_response(provider, code, resp_text)
        return {
            "ok": ok,
            "provider": provider,
            "status_code": code,
            "message": msg,
        }

    @staticmethod
    def _sanitize_meta_title(raw_title: str) -> str:
        s = str(raw_title or "").strip()
        low = s.lower()
        mag_pos = low.find("magnet:?")
        if mag_pos >= 0:
            s = s[:mag_pos].strip()
        s = posixpath.basename(s.replace("\\", "/"))
        cleaned = clean_folder_title(s)
        cleaned = re.sub(r"[/\\]", " ", cleaned).strip()
        if not cleaned or "magnet:?" in cleaned.lower():
            return "Untitled"
        return cleaned[:160]

    def _extract_task_media_meta(self, task: dict) -> dict:
        raw_title = str(task.get("title") or "")
        parsed_task = parse_release(raw_title)
        title_cand = parsed_task.get("title") or raw_title
        year: int | None = parsed_task.get("year")
        res_num = int(parsed_task.get("resolution") or 0)

        wl = self.store.watchlist_by_task_id(task.get("id", ""))
        if wl:
            if wl.get("title"):
                title_cand = str(wl["title"])
            if wl.get("year") and not year:
                with contextlib.suppress(ValueError, TypeError):
                    year = int(wl["year"])
            if wl.get("best_resolution") and not res_num:
                with contextlib.suppress(ValueError, TypeError):
                    res_num = int(wl["best_resolution"])
            if wl.get("best_name") and (not year or not res_num):
                parsed_best = parse_release(str(wl["best_name"]))
                if not year and parsed_best.get("year"):
                    year = int(parsed_best["year"])
                if not res_num and parsed_best.get("resolution"):
                    res_num = int(parsed_best["resolution"])

        res_obj = self.store.resource_by_info_hash(task.get("info_hash", ""))
        if res_obj:
            if not year and res_obj.get("year"):
                with contextlib.suppress(ValueError, TypeError):
                    year = int(res_obj["year"])
            if not res_num and res_obj.get("resolution"):
                with contextlib.suppress(ValueError, TypeError):
                    res_num = int(res_obj["resolution"])
            extra_name = str(res_obj.get("name") or res_obj.get("raw_title") or "")
            if extra_name and (not year or not res_num):
                parsed_res = parse_release(extra_name)
                if not year and parsed_res.get("year"):
                    year = int(parsed_res["year"])
                if not res_num and parsed_res.get("resolution"):
                    res_num = int(parsed_res["resolution"])

        if not year or not res_num:
            for f_entry in task.get("files") or []:
                f_raw = f_entry.get("name") or f_entry.get("path") if isinstance(f_entry, dict) else str(f_entry or "")
                bname = posixpath.basename(str(f_raw or "").replace("\\", "/"))
                if not bname:
                    continue
                parsed_f = parse_release(bname)
                if not year and parsed_f.get("year"):
                    year = int(parsed_f["year"])
                if not res_num and parsed_f.get("resolution"):
                    res_num = int(parsed_f["resolution"])
                if year and res_num:
                    break

        return {
            "title": self._sanitize_meta_title(title_cand),
            "year": int(year) if year else None,
            "resolution": f"{res_num}p" if res_num > 0 else "",
        }

    def _notify_task_completed(self, tid: str) -> None:
        try:
            task = self.store.task(tid)
            if not task or task.get("status") != "completed":
                return
            if not self.store.claim_task_webhook_notify(tid):
                return
            cfg = self.store.webhook_settings(private=True)
            raw_url = (cfg.get("webhook_url") or "").strip()
            if not raw_url:
                return
            clean_url = validate_webhook_url(raw_url)
            if not clean_url:
                return
            now_f = time.time()
            event_id = uuid.uuid4().hex
            ts = int(now_f)
            inc_meta = bool(cfg.get("webhook_include_meta"))
            payload: dict[str, object] = {
                "event": "task.completed",
                "event_id": event_id,
                "timestamp": ts,
                "status": "completed",
                "task_id": tid,
            }
            if inc_meta:
                payload.update(self._extract_task_media_meta(task))
            provider, target_url, body_bytes, headers = self._prepare_webhook_delivery(
                clean_url,
                "task.completed",
                payload,
                secret=cfg.get("webhook_secret", ""),
                include_meta=inc_meta,
                ts_ms=int(now_f * 1000),
            )
        except Exception:
            with contextlib.suppress(Exception):
                self.store.event("Webhook 通知配置无效，入库任务不受影响")
            return

        def _deliver():
            try:
                with self._webhook_sem:
                    for attempt in range(2):
                        if self.stop_event.is_set():
                            return
                        try:
                            code, resp_text = self._post_webhook_once(target_url, body_bytes, headers)
                            ok, err_detail = self._evaluate_webhook_response(provider, code, resp_text)
                            if ok:
                                return
                            if 500 <= code < 600 and attempt == 0 and not self.stop_event.is_set():
                                if self._webhook_retry_delay > 0:
                                    self.stop_event.wait(self._webhook_retry_delay)
                                continue
                            reason = err_detail if provider != "generic" else f"HTTP {code}"
                            self.store.event(f"Webhook 通知未成功（{reason}），入库任务不受影响")
                            return
                        except (httpx.TimeoutException, TimeoutError):
                            if attempt == 0 and not self.stop_event.is_set():
                                if self._webhook_retry_delay > 0:
                                    self.stop_event.wait(self._webhook_retry_delay)
                                continue
                            self.store.event("Webhook 通知发送超时，入库任务不受影响")
                            return
                        except httpx.TransportError:
                            if attempt == 0 and not self.stop_event.is_set():
                                if self._webhook_retry_delay > 0:
                                    self.stop_event.wait(self._webhook_retry_delay)
                                continue
                            self.store.event("Webhook 通知连接失败，请检查接收地址，入库任务不受影响")
                            return
                        except Exception:
                            self.store.event("Webhook 通知发送失败，请检查接收地址，入库任务不受影响")
                            return
            except BaseException:
                pass
            finally:
                with self._webhook_threads_lock:
                    self._webhook_threads.discard(threading.current_thread())

        th = threading.Thread(target=_deliver, daemon=True, name="cue-webhook")
        with self._webhook_threads_lock:
            self._webhook_threads.add(th)
        th.start()

    def _report_auth_expired(self, msg: str):
        now = time.time()
        if now - self._last_auth_event_ts >= 600:
            self._last_auth_event_ts = now
            self.store.event(msg)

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
                if isinstance(exc, P115AuthError):
                    self._report_auth_expired(str(exc))
                if is_safe_user_error(exc):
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
                except Exception as exc:
                    if isinstance(exc, P115AuthError):
                        self._report_auth_expired(str(exc))
                    if is_safe_user_error(exc):
                        with self.lock:
                            self.store.update_task(
                                task["id"],
                                status="failed",
                                message=str(exc).strip() or "115 离线添加失败，请检查配额或登录状态",
                            )
                    else:
                        with self.lock:
                            self.store.update_task(
                                task["id"],
                                status="needs_review",
                                message="提交超时结果待核对，将自动核查远端；不会自动重复提交",
                            )
            finally:
                if remote and hasattr(remote, "close"):
                    remote.close()
        remotes_cache: dict[str, object] = {}
        try:
            for task in self.store.tasks():
                if task["status"] not in ("submitted", "downloading", "downloaded", "needs_review"):
                    self._verify_retries.pop(task["id"], None)
                    continue
                try:
                    did = task["downloader_id"]
                    remote_entry = remotes_cache.get(did)
                    if remote_entry is None:
                        connection = self.store.connection(did, private=True)
                        if not connection or not connection["enabled"]:
                            continue
                        remote = self.downloader_factory(connection)
                        remotes_cache[did] = (remote, connection)
                    else:
                        remote, connection = remote_entry
                    status = remote.status(task["info_hash"], task["folder"])
                    if status["status"] == "finished" or task["status"] == "downloaded":
                        self._safe_update_polled_task(
                            task["id"], status="downloaded", progress=100, message="下载完成，正在验证媒体文件"
                        )
                        files = remote.media_files(task["folder"])
                        fallback_from_existing = False
                        if (
                            not files
                            and status.get("file_id")
                            and hasattr(remote, "media_files_by_cid")
                        ):
                            files = remote.media_files_by_cid(status["file_id"], prefix=task["folder"])
                            fallback_from_existing = bool(files)
                        if files:
                            self._verify_retries.pop(task["id"], None)
                            done_msg = (
                                "115 离线已完成（命中既有离线目录媒体文件）"
                                if fallback_from_existing
                                else "远端下载完成，媒体文件已验证"
                            )
                            if self._safe_update_polled_task(
                                task["id"],
                                status="completed",
                                files=files,
                                message=done_msg,
                            ):
                                self.store.event("任务完成，媒体文件已验证")
                        else:
                            tries = self._verify_retries.get(task["id"], 0) + 1
                            if tries >= 20:
                                self._verify_retries.pop(task["id"], None)
                                self._safe_update_polled_task(
                                    task["id"],
                                    status="needs_review",
                                    message="远端已完成但目标目录未检出媒体文件，请在网盘核对",
                                )
                            else:
                                self._verify_retries[task["id"]] = tries
                    elif status["status"] in ("pending", "downloading"):
                        self._verify_retries.pop(task["id"], None)
                        self._safe_update_polled_task(
                            task["id"], status="downloading", progress=status["progress"], message="远端正在下载"
                        )
                    elif status["status"] == "error":
                        self._verify_retries.pop(task["id"], None)
                        err_msg = (
                            "115 离线下载失败，可稍后重试"
                            if connection.get("kind") == "p115"
                            else "远端下载失败，请先处理 CD2 中的失败任务再重试"
                        )
                        self._safe_update_polled_task(task["id"], status="failed", message=err_msg)
                except P115AuthError as exc:
                    msg = str(exc) or "115 登录态已过期，请重新扫码绑定"
                    self._report_auth_expired(msg)
                    self._safe_update_polled_task(task["id"], message=msg)
                except Exception as exc:
                    msg = (
                        str(exc)
                        if is_safe_user_error(exc)
                        else "暂时无法核对远端状态，将在下一轮重试"
                    )
                    self._safe_update_polled_task(task["id"], message=msg)
        finally:
            for rem_pair in remotes_cache.values():
                rem_obj = rem_pair[0]
                if rem_obj and hasattr(rem_obj, "close"):
                    rem_obj.close()

    def ingest(
        self,
        sid,
        items,
        snapshot=None,
        finalize_init: bool = True,
        nickname: str = "",
        rss_fallback: bool = False,
        incremental_only: bool = False,
        html_checked: bool = False,
    ):
        sub = self.store.subscription(sid)
        if not sub:
            return
        baseline = not sub.get("initialized") and not sub.get("import_history", False)
        base_date_init = (
            datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            if (not sub.get("initialized") and finalize_init)
            else None
        )
        clean_nick = nickname or (snapshot.get("nickname", "") if isinstance(snapshot, dict) else "")
        with self.store.write_db() as db:
            row_now = db.execute("SELECT data FROM subscriptions WHERE id=?", (sid,)).fetchone()
            if not row_now:
                return
            latest_sub = json.loads(row_now[0])
            baseline = not latest_sub.get("initialized") and not latest_sub.get("import_history", False)
            if base_date_init and not latest_sub.get("initialized"):
                latest_sub["baseline_date"] = base_date_init
            if clean_nick:
                latest_sub["nickname"] = clean_nick
            if snapshot and finalize_init and not incremental_only:
                latest_sub["snapshot"] = snapshot
                latest_sub["visibility_guard"] = latest_sub.get("visibility_guard", False) or snapshot.get(
                    "visibility_gap", False
                )
            elif rss_fallback and finalize_init:
                latest_sub["visibility_guard"] = True
            for item in items:
                item_status = "baseline" if baseline else "waiting"
                if not baseline and latest_sub.get("visibility_guard") and not latest_sub.get("import_history"):
                    try:
                        marked = datetime.strptime(item.get("marked_date", ""), "%Y-%m-%d").date().isoformat()
                    except ValueError:
                        marked = ""
                    if not marked or marked == latest_sub.get("baseline_date"):
                        item_status = "needs_review"
                    elif marked < latest_sub.get("baseline_date", ""):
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
                if item.get("title"):
                    # Backfill empty titles from v2.0.0 Douban selector bug without altering baseline/status.
                    db.execute(
                        "UPDATE watchlist SET title=?, year=COALESCE(year, ?) "
                        "WHERE subscription_id=? AND subject_id=? "
                        "AND (title IS NULL OR TRIM(title)='' OR title='未命名影片')",
                        (item["title"], item.get("year"), sid, item["subject_id"]),
                    )
                    db.execute(
                        "UPDATE watchlist SET last_search=0 "
                        "WHERE subscription_id=? AND subject_id=? AND status='waiting' "
                        "AND (best_magnet IS NULL OR best_magnet='')",
                        (sid, item["subject_id"]),
                    )
            if finalize_init:
                now_ts = time.time()
                if html_checked:
                    latest_sub["last_html_poll"] = now_ts
                if rss_fallback and not incremental_only:
                    msg_text = (
                        f"已通过豆瓣官方 RSS 完成绑定（最新 {len(items)} 条）；"
                        "从现在起在豆瓣新点「想看」将自动同步收片"
                    )
                elif incremental_only:
                    prev_vis = (latest_sub.get("snapshot") or {}).get("visible")
                    total_known = db.execute(
                        "SELECT COUNT(*) FROM watchlist WHERE subscription_id=?", (sid,)
                    ).fetchone()[0]
                    vis_num = max(int(prev_vis or 0), int(total_known))
                    msg_text = (
                        f"已通过豆瓣官方 RSS 同步最新动态（累计 {vis_num} 条）"
                        if rss_fallback
                        else f"已同步公开可见 {vis_num} 条"
                    )
                else:
                    msg_text = (
                        f"已同步公开可见 {len(items)} 条"
                        + (
                            f"，页面标注 {snapshot['declared']} 条"
                            if snapshot and snapshot.get("visibility_gap")
                            else ""
                        )
                        + ("；历史基线已保留" if baseline else "")
                    )
                latest_sub.update(
                    initialized=True,
                    last_poll=now_ts,
                    backoff_until=0,
                    fail_streak=0,
                    message=msg_text,
                )
            else:
                latest_sub.update(
                    message=f"已加载最新 {len(items)} 条，后台正在继续同步其余想看片单…",
                )
            db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(latest_sub), sid))

    def trigger_search_async(self):
        self.wake()

        def _bg():
            with contextlib.suppress(Exception):
                self.search_waiting()
                self.wake()

        threading.Thread(target=_bg, daemon=True, name="cinebridge-search-now").start()

    @staticmethod
    def _can_use_rss(source: DoubanSource) -> bool:
        return type(source).fetch is _ORIG_DOUBAN_FETCH and hasattr(source, "fetch_rss")

    def _known_subject_ids(self, sid: str) -> set[str]:
        return {
            row["subject_id"]
            for row in self.store.watchlist()
            if row.get("subscription_id") == sid and row.get("subject_id")
        }

    def _run_douban_sync(self, sid: str, sub: dict, source: DoubanSource, manual: bool, on_preview=None):
        """Coordinate official RSS incremental sync and HTML baseline/supplement sync."""
        user_id = sub["user_id"]
        statuses = list(sub["statuses"])
        use_rss = self._can_use_rss(source)
        is_initialized = bool(sub.get("initialized"))
        fetch_params = inspect.signature(source.fetch).parameters

        # Path A: Already initialized subscription -> RSS-first lightweight incremental sync
        if is_initialized and use_rss:
            rss_items: list[dict] | None = None
            rss_nick = ""
            try:
                rss_items = source.fetch_rss(user_id, statuses)
                rss_nick = source.nickname
            except DoubanRateLimitError:
                rss_items = None
            except Exception:
                rss_items = None

            known_ids = self._known_subject_ids(sid)
            new_in_rss = (
                sum(1 for it in rss_items if it["subject_id"] not in known_ids)
                if rss_items is not None
                else 0
            )
            now_ts = time.time()
            need_html_head = (
                manual
                or rss_items is None
                or (source.rss_raw_count >= 10 and new_in_rss >= 6)
                or (now_ts - float(sub.get("last_html_poll") or 0) >= _HTML_POLL_INTERVAL)
            )

            merged_by_id: dict[str, dict] = {it["subject_id"]: dict(it) for it in (rss_items or [])}
            html_checked = False
            rss_only_fallback = False

            if need_html_head:
                head_pages = 2 if manual else 1
                try:
                    if "incremental" in fetch_params:
                        head_items = source.fetch(
                            user_id, statuses, max_pages=head_pages, incremental=True
                        )
                    else:
                        head_items = source.fetch(user_id, statuses)
                    html_checked = True
                    for hit in head_items:
                        existing = merged_by_id.get(hit["subject_id"])
                        if existing is None:
                            merged_by_id[hit["subject_id"]] = dict(hit)
                        else:
                            # HTML entry carries exact release year; enrich RSS entry
                            if hit.get("year") and not existing.get("year"):
                                existing["year"] = hit["year"]
                            if hit.get("cover") and not existing.get("cover"):
                                existing["cover"] = hit["cover"]
                except Exception:
                    if rss_items is None:
                        raise
                    rss_only_fallback = True

            final_nick = source.nickname or rss_nick
            with self.lock:
                if self.store.subscription(sid):
                    self.ingest(
                        sid,
                        list(merged_by_id.values()),
                        finalize_init=True,
                        nickname=final_nick,
                        rss_fallback=rss_only_fallback,
                        incremental_only=True,
                        html_checked=html_checked,
                    )
            return

        # Path B: First-time baseline sync (or unit test with monkeypatched DoubanSource.fetch)
        try:
            if on_preview is not None and "on_preview" in fetch_params:
                items = source.fetch(user_id, statuses, on_preview=on_preview)
            else:
                items = source.fetch(user_id, statuses)
            with self.lock:
                if self.store.subscription(sid):
                    self.ingest(
                        sid,
                        items,
                        snapshot=source.snapshot,
                        finalize_init=True,
                        nickname=source.nickname,
                        html_checked=True,
                    )
        except DoubanRateLimitError:
            # If user only wants future wishlist additions (not full historical import), fallback to official RSS!
            if not use_rss or sub.get("import_history", False):
                raise
            rss_items = source.fetch_rss(user_id, statuses)
            rss_snap = {
                "visible": len(rss_items),
                "declared": len(rss_items),
                "visibility_gap": True,
            }
            with self.lock:
                if self.store.subscription(sid):
                    self.ingest(
                        sid,
                        rss_items,
                        snapshot=rss_snap,
                        finalize_init=True,
                        nickname=source.nickname,
                        rss_fallback=True,
                    )

    def sync(self, sid, manual: bool = True):
        cooldown = 15 if manual else 600
        attempt_ts = time.time()
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                raise ValueError("豆瓣片单正在同步中，请稍候")
            if not manual and attempt_ts < sub.get("backoff_until", 0):
                raise ValueError("豆瓣反爬退避冷却中，请稍后再试")
            prev_attempt = sub.get("last_attempt", 0)
            elapsed = attempt_ts - prev_attempt
            if elapsed < cooldown:
                wait_s = max(1, int(cooldown - elapsed))
                if manual:
                    raise ValueError(f"刚刚同步过，请等 {wait_s} 秒后再试")
                raise ValueError("距离上次自动同步不足 10 分钟，请稍后再试")
            self._syncing_sids.add(sid)
            sub_snapshot = dict(sub, last_attempt=attempt_ts)
            self.store.save_subscription(sub_snapshot)

        source = DoubanSource(allow_truncate=True)
        try:
            def _on_sync_preview(preview_items, preview_snap, preview_nick, is_complete):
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

            self._run_douban_sync(sid, sub_snapshot, source, manual=manual, on_preview=_on_sync_preview)
        except Exception as exc:
            # Only our own parser errors are safe for display; upstream exceptions can contain URLs/tokens.
            message = (
                str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
            )
            with self.lock:
                cur_sub = self.store.subscription(sid)
                if cur_sub:
                    updates = {"message": message}
                    if manual:
                        # 手动同步失败回滚 last_attempt，允许用户修复后立即手动重试
                        updates["last_attempt"] = prev_attempt
                    else:
                        # 后台自动同步失败绝不回滚 last_attempt，避免每 30 秒死循环高频刷豆瓣；遇反爬额外指数退避
                        updates["last_attempt"] = attempt_ts
                        if isinstance(exc, DoubanRateLimitError):
                            streak = int(cur_sub.get("fail_streak") or 0) + 1
                            backoff_s = min(7200, 1800 * (2 ** min(streak - 1, 2)))
                            updates["fail_streak"] = streak
                            updates["backoff_until"] = time.time() + backoff_s
                    self.store.save_subscription(dict(cur_sub, **updates))
            raise ValueError(message) from None
        finally:
            source.http.close()
            with self.lock:
                self._syncing_sids.discard(sid)
        if manual:
            with self.store.write_db() as db:
                db.execute("UPDATE watchlist SET last_search=0 WHERE subscription_id=? AND status='waiting'", (sid,))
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
            sub_snapshot = dict(sub, last_attempt=time.time())
            self.store.save_subscription(sub_snapshot)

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
                self._run_douban_sync(
                    sid, sub_snapshot, source, manual=True, on_preview=_on_preview
                )
            except Exception as exc:
                msg = (
                    str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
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

    def promote_ready_magnets_to_drive(self, downloader_id: str) -> int:
        c = self.store.connection(downloader_id, private=True)
        if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            return 0
        root = c["config"].get("root", "/Cue影音")
        promoted = 0
        for row in self.store.watchlist():
            if row["status"] != "ready_magnet" or not row.get("best_magnet"):
                continue
            try:
                task = self.store.enqueue(row["title"], row["best_magnet"], downloader_id, root)
                with self.store.db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='queued', task_id=? WHERE id=?",
                        (task["id"], row["id"]),
                    )
                promoted += 1
            except Exception:
                with self.store.db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='waiting', last_search=0 WHERE id=?",
                        (row["id"],),
                    )
        if promoted:
            self.wake()
        return promoted

    def search_waiting(self):
        self._search_pending = True
        if not self._search_waiting_lock.acquire(blocking=False):
            return
        try:
            while self._search_pending and not self.stop_event.is_set():
                self._search_pending = False
                self._search_waiting_inner()
        finally:
            self._search_waiting_lock.release()

    def _search_waiting_inner(self):
        drive_conns = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
        drive_ids = {c["id"] for c in drive_conns}
        mode = self.store.get_setting("mode", "") or ("115" if drive_conns else "magnet")
        magnet_mode = mode == "magnet"
        for item in self.store.watchlist():
            if self.stop_event.is_set():
                break
            now = time.time()
            if item["status"] != "waiting" or now - item["last_search"] < 6 * 3600:
                continue
            sub = self.store.subscription(item["subscription_id"])
            if not sub or not sub.get("enabled"):
                continue
            want_auto_dl = bool(sub.get("auto_download")) and bool(drive_conns)
            if not want_auto_dl and not magnet_mode:
                continue
            search_res = self.search(item["title"])
            items_found = search_res.get("items") or []
            had_error = bool(search_res.get("errors")) and not items_found
            short_retry_ts = now - 6 * 3600 + 180
            candidate = choose_candidate(
                item["title"], item["year"], items_found, allow_single_episode=False
            )
            cur_wl = self.store.watchlist_item(item["id"])
            cur_sub = self.store.subscription(item["subscription_id"])
            if not cur_wl or cur_wl["status"] != "waiting" or not cur_sub or not cur_sub.get("enabled"):
                continue
            if not candidate:
                next_ts = short_retry_ts if had_error else now
                with self.store.write_db() as db:
                    db.execute("UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'", (next_ts, item["id"]))
                continue
            if want_auto_dl:
                pref_did = cur_sub.get("downloader_id", "")
                target_did = pref_did if pref_did in drive_ids else ""
                try:
                    task = self.enqueue_resource(candidate["id"], target_did)
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='queued',task_id=?,last_search=? WHERE id=? AND status='waiting'",
                            (task["id"], now, item["id"]),
                        )
                    self.wake()
                except Exception:
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                            (short_retry_ts, item["id"]),
                        )
                    self.store.event("订阅下载提交准备失败，保留片单等待下次重试")
            elif magnet_mode:
                try:
                    magnet = self.resolve(candidate["id"])
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='ready_magnet',best_magnet=?,best_name=?,best_resolution=?,last_search=? WHERE id=? AND status='waiting'",
                            (
                                magnet,
                                candidate.get("name", candidate["title"]),
                                int(candidate.get("resolution") or 0),
                                now,
                                item["id"],
                            ),
                        )
                except Exception:
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                            (short_retry_ts, item["id"]),
                        )

    def _arm_empty_title_repair(self):
        """Reset sync cooldown on startup for subscriptions whose watchlist has v2.0.0 empty titles."""
        with self.store.write_db() as db:
            broken_sids = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT subscription_id FROM watchlist "
                    "WHERE title IS NULL OR TRIM(title)='' OR title='未命名影片'"
                ).fetchall()
                if r and r[0]
            ]
            for bsid in broken_sids:
                row = db.execute("SELECT data FROM subscriptions WHERE id=?", (bsid,)).fetchone()
                if not row:
                    continue
                with contextlib.suppress(ValueError):
                    sub = json.loads(row[0])
                    if isinstance(sub, dict):
                        sub["last_attempt"] = 0
                        sub["backoff_until"] = 0
                        db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(sub), bsid))

    def run(self):
        self.store.recover()
        with contextlib.suppress(Exception):
            self._arm_empty_title_repair()
        while not self.stop_event.is_set():
            try:
                self.tick()
                for sub in self.store.subscriptions():
                    now = time.time()
                    if (
                        sub.get("enabled")
                        and now >= sub.get("backoff_until", 0)
                        and now - sub.get("last_attempt", 0) >= 600
                    ):
                        with contextlib.suppress(ValueError):
                            self.sync(sub["id"], manual=False)
                self.search_waiting()
                self.store.cleanup_resources()
                self.worker_error = ""
            except Exception:
                self.worker_error = "后台任务出错，下一轮重试"
            self.wake_event.wait(30)
            self.wake_event.clear()
