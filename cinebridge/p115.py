"""Direct 115 Cloud adapter with native QR login, folder browsing, and offline magnet submission.

Eliminates the need for CloudDrive2 (CD2) for everyday users while matching the CD2 downloader interface.
"""

from __future__ import annotations

import posixpath
import re
import time

import httpx

MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"
}
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
QR_APPS = ("alipaymini", "wechatmini", "tv", "qandroid", "web", "115ios", "115android")


def _http_client(cookie: str = "") -> httpx.Client:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://115.com/",
    }
    if cookie:
        headers["Cookie"] = cookie
    return httpx.Client(
        timeout=httpx.Timeout(12.0, connect=5.0),
        follow_redirects=True,
        trust_env=False,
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
        except httpx.TimeoutException:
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

        login_r = http.post(
            f"https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode",
            data={"account": uid, "app": app},
        )
        login_r.raise_for_status()
        login_obj = login_r.json()
        ldata = login_obj.get("data") or {}
        cookie_map = ldata.get("cookie") or {}
        if not login_obj.get("state") or not cookie_map.get("UID"):
            raise ValueError("115 登录确认失败，请重新扫码")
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

    def close(self):
        if self._own_http:
            self.http.close()

    @staticmethod
    def _parse_uid(cookie: str) -> str:
        m = re.search(r"(?:^|;\s*)UID=([^;\s]+)", cookie)
        return m.group(1).split("_")[0] if m else ""

    def _offline_sign(self) -> tuple[str, int]:
        now = time.time()
        if self._sign_cache and now - self._sign_cache[2] < 300:
            return self._sign_cache[0], self._sign_cache[1]
        r = self.http.get(
            "https://115.com/",
            params={"ct": "offline", "ac": "space", "_": str(int(now * 1000))},
        )
        r.raise_for_status()
        obj = r.json()
        sign = str(obj.get("sign") or "")
        ts = int(obj.get("time") or int(now))
        if not sign:
            raise ValueError("115 登录态已过期，请重新扫码绑定")
        self._sign_cache = (sign, ts, now)
        return sign, ts

    def user_info(self) -> dict:
        r = self.http.get("https://my.115.com/", params={"ct": "ajax", "ac": "nav"})
        r.raise_for_status()
        obj = r.json()
        data = obj.get("data") or {}
        if not obj.get("state"):
            raise ValueError("115 登录已失效，请重新扫码")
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
            obj = r.json()
            if not obj.get("state") and obj.get("errNo") not in (None, 0):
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
        norm = posixpath.normpath("/" + (path or "/").strip("/"))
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
                mobj = mr.json()
                if mobj.get("state") and mobj.get("cid"):
                    found = str(mobj["cid"])
                else:
                    # Directory may already exist concurrently; re-list to find it.
                    for e in self._list_by_cid(cid, limit=500):
                        if "fid" not in e and str(e.get("n") or "") == part:
                            found = str(e["cid"])
                            break
                    if not found:
                        raise ValueError(f"无法在 115 创建目录 {cur_path}：{mobj.get('error') or '权限不足'}")
            cid = found
            self._cid_cache[cur_path] = cid
        return cid

    def ls(self, path: str = "/", only_dirs: bool = False) -> list[dict]:
        norm = posixpath.normpath("/" + (path or "/").strip("/"))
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
        return self._resolve_cid(folder, create=True)

    def submit(self, magnet: str, folder: str) -> None:
        cid = self._resolve_cid(folder, create=True)
        sign, ts = self._offline_sign()
        r = self.http.post(
            "https://115.com/web/lixian/?ct=lixian&ac=add_task_url",
            data={
                "url": magnet,
                "wp_path_id": cid,
                "uid": self._uid,
                "sign": sign,
                "time": str(ts),
            },
        )
        r.raise_for_status()
        obj = r.json()
        # errcode 10008 = task already exists (treat as idempotent success)
        if not obj.get("state") and int(obj.get("errcode") or 0) != 10008:
            raise ValueError(f"115 离线添加失败：{obj.get('error_msg') or obj.get('errtype') or '请检查 115 离线配额'}")

    def status(self, info_hash: str, folder: str = "") -> dict:
        sign, ts = self._offline_sign()
        target = (info_hash or "").lower()
        for page in (1, 2):
            r = self.http.post(
                "https://115.com/web/lixian/?ct=lixian&ac=task_lists",
                data={"page": str(page), "uid": self._uid, "sign": sign, "time": str(ts)},
            )
            r.raise_for_status()
            obj = r.json()
            tasks = obj.get("tasks") or []
            for t in tasks:
                h = str(t.get("info_hash") or "").lower()
                if h == target:
                    st = int(t.get("status", 0))
                    pct = float(t.get("percentDone") or 0)
                    if st == 2 or pct >= 100:
                        return {"status": "finished", "progress": 100.0}
                    if st == -1:
                        return {"status": "error", "progress": pct}
                    if st == 1:
                        return {"status": "downloading", "progress": pct}
                    return {"status": "pending", "progress": pct}
            if len(tasks) < 30:
                break
        return {"status": "unknown", "progress": 0.0}

    def media_files(self, folder: str) -> list[str]:
        found: list[str] = []

        def walk(path: str, depth: int):
            if depth > 5:
                return
            try:
                items = self.ls(path)
            except Exception:
                return
            for it in items:
                if it["is_dir"]:
                    walk(it["path"], depth + 1)
                else:
                    ext = posixpath.splitext(it["name"])[1].lower()
                    if ext in MEDIA_EXTS:
                        found.append(it["path"])

        walk(folder, 0)
        return found
