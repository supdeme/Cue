"""Direct 115 Cloud adapter with native QR login, folder browsing, and offline magnet submission.

Eliminates the need for CloudDrive2 (CD2) for everyday users while matching the CD2 downloader interface.
"""

from __future__ import annotations

import json
import posixpath
import re
import time

import httpx

from .connectors import _TLS_CTX, _classify_resolved_ip, _discover_system_http_proxy
from .core import normalize_cloud_path, normalize_magnet


class P115AuthError(ValueError):
    """Raised when 115 cookie/session is invalid, expired, or redirected to a login/WAF page."""


_AUTH_ERRCODES = {99, 990001, 990002, 990009}

MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"
}
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
QR_APPS = ("alipaymini", "wechatmini", "tv", "qandroid", "web", "115ios", "115android")


def _http_client(cookie: str = "", host_hint: str = "qrcodeapi.115.com") -> httpx.Client:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://115.com/",
    }
    if cookie:
        headers["Cookie"] = cookie
    proxy_url = ""
    if _classify_resolved_ip(host_hint) == "fake_ip":
        proxy_url = _discover_system_http_proxy(allow_port_probe=True)
    return httpx.Client(
        verify=_TLS_CTX,
        timeout=httpx.Timeout(12.0, connect=5.0),
        follow_redirects=True,
        trust_env=False,
        proxy=proxy_url or None,
        headers=headers,
    )


def qr_start(app: str = "alipaymini") -> dict:
    app = app if app in QR_APPS else "alipaymini"
    with _http_client() as http:
        r = http.get(f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/token")
        r.raise_for_status()
        obj = r.json()
    data = obj.get("data") or {}
    if not obj.get("state") or not data.get("uid"):
        raise ValueError("无法获取 115 登录二维码，请稍后重试")
    return {
        "uid": str(data["uid"]),
        "time": int(data.get("time") or 0),
        "sign": str(data.get("sign") or ""),
        "app": app,
    }


def qr_image(uid: str, app: str = "alipaymini") -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", uid or ""):
        raise ValueError("无效的二维码标识")
    app = app if app in QR_APPS else "alipaymini"
    with _http_client() as http:
        r = http.get(f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/qrcode", params={"uid": uid})
        r.raise_for_status()
        if not r.content.startswith(b"\x89PNG"):
            raise ValueError("二维码图片加载失败")
        return r.content


def qr_poll(uid: str, time_val: int, sign: str, app: str = "alipaymini") -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", uid or ""):
        raise ValueError("无效的二维码标识")
    app = app if app in QR_APPS else "alipaymini"
    with _http_client() as http:
        try:
            r = http.get(
                "https://qrcodeapi.115.com/get/status/",
                params={"uid": uid, "time": str(time_val), "sign": sign, "_": str(int(time.time() * 1000))},
                timeout=12,
            )
            r.raise_for_status()
            obj = r.json()
        except (httpx.HTTPError, json.JSONDecodeError):
            return {"state": "waiting", "message": "等待手机扫码"}

        if not obj.get("state"):
            return {"state": "expired", "message": "二维码已过期，请刷新重试"}

        data = obj.get("data") or {}
        status = int(data.get("status", 0))
        if status == 0:
            return {"state": "waiting", "message": "打开 115 App 扫一扫"}
        if status == 1:
            return {"state": "scanned", "message": "已扫码，请在手机上点确认登录"}
        if status == -1:
            return {"state": "expired", "message": "二维码已过期，请点击刷新"}
        if status == -2:
            return {"state": "cancelled", "message": "你取消了登录，请重试"}
        if status != 2:
            return {"state": "waiting", "message": "等待确认"}

        try:
            login_r = http.post(
                f"https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode",
                data={"account": uid, "app": app},
            )
            login_r.raise_for_status()
            login_obj = login_r.json()
        except Exception:
            return {"state": "expired", "message": "115 登录确认超时，请点击刷新重试"}
        ldata = login_obj.get("data") or {}
        cookie_map = ldata.get("cookie") or {}
        if not login_obj.get("state") or not cookie_map.get("UID"):
            err_hint = str(login_obj.get("error") or login_obj.get("message") or "").strip()
            suffix = f"（{err_hint}）" if err_hint else ""
            return {
                "state": "expired",
                "message": f"115 登录确认未通过{suffix}，请刷新二维码或切换登录通道重试",
            }
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_map.items() if v)
        user_name = str(ldata.get("user_name") or ldata.get("user_id") or "我的 115")
        user_id = str(ldata.get("user_id") or str(cookie_map.get("UID", "")).split("_")[0])
        return {
            "state": "confirmed",
            "cookie": cookie_str,
            "account": user_name,
            "user_id": user_id,
        }


class P115Direct:
    """Native 115 adapter implementing prepare / submit / status / media_files / ls / user_info."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.cookie = str(self.config.get("cookie") or "").strip()
        if not self.cookie:
            raise ValueError("尚未扫码登录 115 网盘")
        self.http = http or _http_client(self.cookie)
        self._own_http = http is None
        self._uid = self._parse_uid(self.cookie)
        self._cid_cache: dict[str, str] = {"/": "0"}
        self._sign_cache: tuple[str, int, float] | None = None
        self._task_pages_cache: dict[int, tuple[list[dict], int]] = {}

    def close(self):
        if self._own_http:
            self.http.close()

    @staticmethod
    def _parse_uid(cookie: str) -> str:
        m = re.search(r"(?:^|;\s*)UID=([^;\s]+)", cookie, re.I)
        return m.group(1).split("_")[0] if m else ""

    @staticmethod
    def _parse_json(r: httpx.Response, action: str) -> dict:
        if "passport.115.com" in str(r.url):
            raise P115AuthError("115 登录态已过期，请重新扫码绑定")
        try:
            obj = r.json()
        except json.JSONDecodeError:
            raise P115AuthError(f"{action}失败：115 登录态可能已失效或触发网页验证，请重新扫码绑定") from None
        if not isinstance(obj, dict):
            raise ValueError(f"{action}返回格式异常")
        return obj

    @staticmethod
    def _err_code(obj: dict) -> int:
        for k in ("errcode", "errno", "errNo"):
            v = obj.get(k)
            if v is not None and str(v).lstrip("-").isdigit():
                return int(v)
        return 0

    def _offline_sign(self) -> tuple[str, int]:
        now = time.time()
        if self._sign_cache and now - self._sign_cache[2] < 300:
            return self._sign_cache[0], self._sign_cache[1]
        r = self.http.get(
            "https://115.com/",
            params={"ct": "offline", "ac": "space", "_": str(int(now * 1000))},
        )
        r.raise_for_status()
        obj = self._parse_json(r, "获取 115 离线签名")
        sign = str(obj.get("sign") or "")
        ts = int(obj.get("time") or int(now))
        if not sign:
            raise P115AuthError("115 登录态已过期，请重新扫码绑定")
        self._sign_cache = (sign, ts, now)
        return sign, ts

    def user_info(self) -> dict:
        r = self.http.get("https://my.115.com/", params={"ct": "ajax", "ac": "nav"})
        r.raise_for_status()
        obj = self._parse_json(r, "读取 115 账号状态")
        data = obj.get("data") or {}
        if not obj.get("state"):
            raise P115AuthError("115 登录已失效，请重新扫码")
        space = data.get("space_info") or {}
        return {
            "ok": True,
            "account": str(data.get("user_name") or self.config.get("account") or "我的 115"),
            "uid": str(data.get("user_id") or self._uid),
            "space_remain": str((space.get("all_remain") or {}).get("size_format") or ""),
        }

    def _list_by_cid(self, cid: str, limit: int = 300, max_pages: int = 10) -> list[dict]:
        all_rows: list[dict] = []
        offset = 0
        page_limit = max(50, min(limit, 500))
        for _ in range(max_pages):
            r = self.http.get(
                "https://webapi.115.com/files",
                params={
                    "aid": "1",
                    "cid": str(cid),
                    "o": "user_ptime",
                    "asc": "0",
                    "offset": str(offset),
                    "show_dir": "1",
                    "limit": str(page_limit),
                    "snap": "0",
                    "natsort": "1",
                    "record_open_time": "0",
                    "format": "json",
                },
            )
            r.raise_for_status()
            obj = self._parse_json(r, "读取 115 目录")
            code = self._err_code(obj)
            if not obj.get("state") and code != 0:
                if code in _AUTH_ERRCODES:
                    raise P115AuthError("115 登录态已过期，请重新扫码绑定")
                raise ValueError(f"读取 115 目录失败：{obj.get('error') or '请重新扫码登录'}")
            batch = obj.get("data") or []
            all_rows.extend(batch)
            total_count = int(obj.get("count") or 0)
            offset += len(batch)
            if not batch:
                break
            if total_count > 0:
                if offset >= total_count:
                    break
            elif len(batch) < page_limit:
                break
        return all_rows

    def _resolve_cid(self, path: str, create: bool = False) -> str:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm in self._cid_cache:
            return self._cid_cache[norm]
        parts = [p for p in norm.split("/") if p]
        cid = "0"
        cur_path = ""
        for part in parts:
            cur_path = cur_path + "/" + part
            if cur_path in self._cid_cache:
                cid = self._cid_cache[cur_path]
                continue
            entries = self._list_by_cid(cid, limit=500)
            found = None
            for e in entries:
                is_dir = "fid" not in e and bool(e.get("cid"))
                if is_dir and str(e.get("n") or "") == part:
                    found = str(e["cid"])
                    break
            if not found:
                if not create:
                    raise ValueError(f"115 中找不到目录 {cur_path}")
                mr = self.http.post(
                    "https://webapi.115.com/files/add",
                    data={"pid": cid, "cname": part},
                )
                mr.raise_for_status()
                mobj = self._parse_json(mr, "创建 115 目录")
                if self._err_code(mobj) in _AUTH_ERRCODES:
                    raise P115AuthError("115 登录态已过期，请重新扫码绑定")
                if mobj.get("state") and mobj.get("cid"):
                    found = str(mobj["cid"])
                else:
                    # Directory may already exist concurrently; re-list to find it.
                    for e in self._list_by_cid(cid, limit=500):
                        if "fid" not in e and bool(e.get("cid")) and str(e.get("n") or "") == part:
                            found = str(e["cid"])
                            break
                    if not found:
                        raise ValueError(f"无法在 115 创建目录 {cur_path}：{mobj.get('error') or '权限不足'}")
            cid = found
            self._cid_cache[cur_path] = cid
        return cid

    def ls(self, path: str = "/", only_dirs: bool = False) -> list[dict]:
        norm = normalize_cloud_path(path or "/", default="/")
        cid = self._resolve_cid(norm, create=False)
        out = []
        for e in self._list_by_cid(cid, limit=300):
            name = str(e.get("n") or "")
            if not name:
                continue
            is_dir = "fid" not in e and bool(e.get("cid"))
            if only_dirs and not is_dir:
                continue
            full = (norm.rstrip("/") + "/" + name) if norm != "/" else ("/" + name)
            item = {
                "name": name,
                "path": full,
                "is_dir": is_dir,
                "size": int(e.get("s") or 0),
            }
            if is_dir:
                item["cid"] = str(e.get("cid"))
                self._cid_cache[full] = item["cid"]
            out.append(item)
        return out

    def ls_dirs(self, path: str = "/") -> list[dict]:
        return self.ls(path, only_dirs=True)

    def prepare(self, folder: str) -> str:
        return self._resolve_cid(normalize_cloud_path(folder, default="/"), create=True)

    def submit(self, magnet: str, folder: str) -> None:
        canonical_magnet, _ = normalize_magnet(magnet)
        cid = self._resolve_cid(normalize_cloud_path(folder, default="/"), create=True)
        sign, ts = self._offline_sign()
        r = self.http.post(
            "https://115.com/web/lixian/?ct=lixian&ac=add_task_url",
            data={
                "url": canonical_magnet,
                "wp_path_id": cid,
                "uid": self._uid,
                "sign": sign,
                "time": str(ts),
            },
        )
        r.raise_for_status()
        obj = self._parse_json(r, "提交 115 离线任务")
        code = self._err_code(obj)
        # errcode/errno 10008 = task already exists (treat as idempotent success)
        if not obj.get("state") and code != 10008:
            if code in _AUTH_ERRCODES:
                raise P115AuthError("115 登录态已过期，请重新扫码绑定")
            raise ValueError(f"115 离线添加失败：{obj.get('error_msg') or obj.get('errtype') or '请检查 115 离线配额'}")

    def _fetch_task_page(self, page: int) -> tuple[list[dict], int]:
        if page in self._task_pages_cache:
            return self._task_pages_cache[page]
        sign, ts = self._offline_sign()
        r = self.http.post(
            "https://115.com/web/lixian/?ct=lixian&ac=task_lists",
            data={"page": str(page), "uid": self._uid, "sign": sign, "time": str(ts)},
        )
        r.raise_for_status()
        obj = self._parse_json(r, "查询 115 离线进度")
        if obj.get("state") is False:
            code = self._err_code(obj)
            if code in _AUTH_ERRCODES or not obj.get("tasks"):
                if code in _AUTH_ERRCODES:
                    raise P115AuthError("115 登录态已过期，请重新扫码绑定")
                err_txt = str(obj.get("error_msg") or obj.get("error") or "").strip()
                if "登录" in err_txt:
                    raise P115AuthError("115 登录态已过期，请重新扫码绑定")
                raise ValueError(f"查询 115 离线队列失败：{err_txt or '请稍后重试'}")
        tasks = obj.get("tasks") or []
        page_count = max(1, min(int(obj.get("page_count") or 1), 10))
        res = (tasks, page_count)
        self._task_pages_cache[page] = res
        return res

    def status(self, info_hash: str, folder: str = "") -> dict:
        target = (info_hash or "").lower()
        page = 1
        max_page = 10
        while page <= max_page:
            tasks, page_count = self._fetch_task_page(page)
            max_page = min(page_count, 10)
            for t in tasks:
                h = str(t.get("info_hash") or "").lower()
                if h == target:
                    st = int(t.get("status", 0))
                    pct = float(t.get("percentDone") or 0)
                    file_id = str(t.get("file_id") or t.get("delete_file_id") or "")
                    if st == 2 or pct >= 100:
                        return {"status": "finished", "progress": 100.0, "file_id": file_id}
                    if st == -1:
                        return {"status": "error", "progress": pct}
                    if st == 1:
                        return {"status": "downloading", "progress": pct}
                    return {"status": "pending", "progress": pct}
            if not tasks:
                break
            page += 1
        if folder and self.media_files(folder):
            return {"status": "finished", "progress": 100.0}
        return {"status": "unknown", "progress": 0.0}

    def media_files_by_cid(self, cid: str, prefix: str = "") -> list[str]:
        if not cid or cid == "0":
            return []
        found: list[str] = []

        def walk_cid(cur_cid: str, rel_prefix: str, depth: int):
            if depth > 5:
                return
            try:
                rows = self._list_by_cid(cur_cid, limit=300)
            except P115AuthError:
                raise
            except Exception:
                return
            for e in rows:
                name = str(e.get("n") or "")
                if not name:
                    continue
                is_dir = "fid" not in e and bool(e.get("cid"))
                full = f"{rel_prefix}/{name}" if rel_prefix else name
                if is_dir:
                    walk_cid(str(e["cid"]), full, depth + 1)
                else:
                    ext = posixpath.splitext(name)[1].lower()
                    if ext in MEDIA_EXTS and int(e.get("s") or 0) > 0:
                        found.append(full)

        walk_cid(str(cid), prefix.rstrip("/"), 0)
        return found

    def media_files(self, folder: str) -> list[str]:
        found: list[str] = []

        def walk(path: str, depth: int):
            if depth > 5:
                return
            try:
                items = self.ls(path)
            except P115AuthError:
                raise
            except Exception:
                return
            for it in items:
                if it["is_dir"]:
                    walk(it["path"], depth + 1)
                else:
                    ext = posixpath.splitext(it["name"])[1].lower()
                    if ext in MEDIA_EXTS and int(it.get("size") or 0) > 0:
                        found.append(it["path"])

        walk(normalize_cloud_path(folder, default="/"), 0)
        return found
