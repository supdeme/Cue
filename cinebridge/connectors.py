"""Public protocol adapters. No bundled resource endpoints or user credentials."""

import hashlib
import json
import posixpath
import re
import ssl
import threading
import time
import unicodedata
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .core import magnet_hash, torrent_magnet

_POOL_LIMITS = httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=60)
_POOL_TIMEOUT = httpx.Timeout(22.0, connect=8.0)
_POOL_LOCK = threading.Lock()
_SHARED_CLIENT: httpx.Client | None = None


def _compact_tls_context() -> ssl.SSLContext:
    """Avoid OpenSSL 3.5+ oversized PQ (MLKEM768) fragmented ClientHello timeouts on Cloudflare edges."""
    ctx = ssl.create_default_context()
    try:
        ctx.set_ecdh_curve("X25519")
    except Exception:
        pass
    return ctx


_TLS_CTX = _compact_tls_context()


def client():
    return httpx.Client(
        verify=_TLS_CTX,
        timeout=_POOL_TIMEOUT,
        limits=_POOL_LIMITS,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "CineBridge/0.1 (self-hosted media organizer)"},
    )


_DEFAULT_CLIENT_FN = client


def _shared_http() -> httpx.Client:
    global _SHARED_CLIENT
    with _POOL_LOCK:
        if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
            _SHARED_CLIENT = _DEFAULT_CLIENT_FN()
        return _SHARED_CLIENT


class _PooledHttpProxy:
    """Thread-safe proxy to the shared keep-alive httpx.Client; .close() is a safe no-op."""

    def get(self, *args, **kwargs):
        return _shared_http().get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return _shared_http().post(*args, **kwargs)

    def stream(self, *args, **kwargs):
        return _shared_http().stream(*args, **kwargs)

    def request(self, *args, **kwargs):
        return _shared_http().request(*args, **kwargs)

    def close(self):
        pass


def pooled_client():
    if client is not _DEFAULT_CLIENT_FN:
        return client()
    return _PooledHttpProxy()


def limited_get(http, url, headers=None, limit=8 * 1024 * 1024):
    with http.stream("GET", url, headers=headers or {}) as response:
        response.raise_for_status()
        if response.is_redirect:
            raise ValueError("资源地址发生重定向，请配置最终地址")
        result = bytearray()
        for block in response.iter_bytes():
            result.extend(block)
            if len(result) > limit:
                raise ValueError("响应超过大小限制")
        return bytes(result)


POSTER_HOST = re.compile(r"img\d*\.doubanio\.com")


def safe_poster_url(value):
    """Return a Douban image CDN URL or an empty string; never raise."""
    try:
        u = urlsplit((value or "").strip())
        if (
            u.scheme != "https"
            or not u.hostname
            or not POSTER_HOST.fullmatch(u.hostname)
            or u.port not in (None, 443)
            or u.username
            or u.password
            or not u.path.startswith("/")
        ):
            return ""
        return u._replace(fragment="").geturl().replace("/s_ratio_poster/", "/m_ratio_poster/")
    except (ValueError, AttributeError):
        return ""


BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)


def fetch_poster(url, http=None, limit=5 * 1024 * 1024):
    """Download a Douban poster. Only validated doubanio hosts are contacted; no redirects."""
    url = safe_poster_url(url)
    if not url:
        raise ValueError("海报地址不受信任")
    own = http is None
    http = http or pooled_client()
    try:
        headers = {"Referer": "https://movie.douban.com/", "User-Agent": BROWSER_UA, "Accept": "image/*"}
        with http.stream("GET", url, headers=headers) as response:
            if response.status_code != 200:
                raise ValueError("海报下载失败")
            ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if not ctype.startswith("image/"):
                raise ValueError("海报类型不正确")
            result = bytearray()
            for block in response.iter_bytes():
                result.extend(block)
                if len(result) > limit:
                    raise ValueError("海报超过大小限制")
            if not result:
                raise ValueError("海报为空")
            return bytes(result)
    finally:
        if own:
            http.close()


def douban_cover(item):
    try:
        img = item.select_one(".pic img") or item.select_one('img[src*="doubanio.com"]')
        return safe_poster_url(img.get("src", "")) if img else ""
    except Exception:
        return ""


def parse_release(name):
    name = re.sub(r"\.torrent$", "", name, flags=re.I)
    match = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", name)
    year = int(match[1]) if match else None
    title = name[: match.start()] if match else re.split(r"(?i)\b(?:2160p|1080p|720p|s\d{2})\b", name)[0]
    resolution = re.search(r"(?i)(2160|1080|720)p", name)
    return {
        "title": title.replace(".", " ").strip(" ._-()[]"),
        "year": year,
        "resolution": int(resolution[1]) if resolution else 0,
        "name": name,
    }


class AlistSource:
    _sessions = {}

    def __init__(self, config, http=None):
        self.config = dict(config)
        self.http = http or pooled_client()
        identity = json.dumps([config.get(k, "") for k in ("url", "username", "password", "token")])
        self.session_key = hashlib.sha256(identity.encode()).hexdigest()
        self.token = self._sessions.get(self.session_key, config.get("token", ""))

    def api(self, path, body):
        def request():
            return self.http.post(
                self.config["url"].rstrip("/") + path, json=body, headers={"Authorization": self.token}
            )

        r = request()
        expired = r.status_code == 401 or (r.is_success and r.json().get("code") == 401)
        if expired and self.config.get("username") and "password" in self.config:
            login = self.http.post(
                self.config["url"].rstrip("/") + "/api/auth/login",
                json={k: self.config[k] for k in ("username", "password")},
            )
            login.raise_for_status()
            obj = login.json()
            token = (obj.get("data") or {}).get("token")
            if obj.get("code") != 200 or not token:
                raise ValueError("搜索服务登录已失效，请检查账号配置")
            self.token = token
            if len(self._sessions) > 64:
                self._sessions.clear()
            self._sessions[self.session_key] = token
            r = request()
        r.raise_for_status()
        obj = r.json()
        if obj.get("code") != 200:
            raise ValueError("资源源请求失败，请检查令牌、权限和索引状态")
        return obj.get("data") or {}

    def search(self, query):
        result, fetched = [], 0
        for page in range(1, 51):
            data = self.api(
                "/api/fs/search",
                {
                    "parent": self.config.get("root", "/"),
                    "keywords": query,
                    "scope": 2,
                    "page": page,
                    "per_page": 100,
                    "password": "",
                },
            )
            items = data.get("content") or []
            for item in items:
                if item.get("is_dir") or not item.get("name", "").lower().endswith(".torrent"):
                    continue
                path = posixpath.join(item.get("parent", "/"), item["name"])
                result.append(
                    dict(
                        parse_release(item["name"]),
                        path=path,
                        size=0,
                        torrent_bytes=item.get("size", 0),
                        format="torrent",
                    )
                )
            fetched += len(items)
            if fetched >= data.get("total", fetched) or not items:
                return result
        raise ValueError("搜索结果超过 5000 条，请缩小关键词")

    def resolve(self, resource):
        path = resource["path"]
        prefix = self.config.get("strip_prefix", "").rstrip("/")
        if prefix and path.startswith(prefix + "/"):
            path = path[len(prefix) :]
        data = self.api("/api/fs/get", {"path": path, "password": ""})
        url = data.get("raw_url", "")
        if urlsplit(url).scheme not in ("https", "http"):
            raise ValueError("资源源未返回可下载的种子")
        # Never forward the source API token to a download host.
        return torrent_magnet(limited_get(self.http, url))


class JsonSource:
    def __init__(self, config, http=None):
        self.config = config
        self.http = http or pooled_client()

    def search(self, query):
        headers = {"Authorization": "Bearer " + self.config["token"]} if self.config.get("token") else {}
        data = json.loads(limited_get(self.http, self.config["url"], headers))
        items = data.get("items", []) if isinstance(data, dict) else data
        if not isinstance(items, list) or len(items) > 10000:
            raise ValueError("资源目录格式错误或超过 10000 条")
        result = []
        for item in items:
            if query.casefold() not in str(item.get("title", "")).casefold():
                continue
            magnet_hash(item.get("magnet", ""))
            result.append(
                {
                    "title": str(item["title"])[:200],
                    "name": str(item.get("name", item["title"]))[:500],
                    "year": int(item["year"]) if item.get("year") else None,
                    "resolution": int(item.get("resolution", 0)),
                    "size": int(item.get("size", 0)),
                    "magnet": item["magnet"],
                    "format": "magnet",
                }
            )
        return result

    def resolve(self, resource):
        magnet_hash(resource["magnet"])
        return resource["magnet"]


class GatewaySource:
    """Client for the public search/resolve protocol; no upstream configuration."""

    def __init__(self, config, http=None):
        self.config = config
        self.http = http or pooled_client()

    def api(self, path, body):
        tok = (self.config.get("token") or "").strip()
        req_headers = {"Authorization": "Bearer " + tok} if tok else {}
        url = self.config["url"].rstrip("/") + path
        for attempt in range(2):
            try:
                with self.http.stream("POST", url, json=body, headers=req_headers) as response:
                    messages = {
                        401: "网关授权已失效，请更新访问令牌",
                        410: "资源已过期，请重新搜索后再试",
                        429: "请求过于频繁，请稍后再试",
                        422: "结果过多，请缩小搜索关键词",
                    }
                    if response.status_code in messages:
                        raise ValueError(messages[response.status_code])
                    response.raise_for_status()
                    if response.is_redirect:
                        raise ValueError("网关地址发生重定向")
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 8 * 1024 * 1024:
                            raise ValueError("网关响应超过大小限制")
                    return json.loads(raw)
            except (httpx.ConnectTimeout, httpx.ConnectError, httpx.RemoteProtocolError):
                if attempt == 0:
                    time.sleep(0.15)
                    continue
                raise ValueError("云端网关暂不可用，请稍后重试") from None
            except httpx.HTTPError:
                raise ValueError("云端网关暂不可用，请稍后重试") from None

    def search(self, query):
        data = self.api("/v1/search", {"query": query})
        items = data.get("items")
        if not isinstance(items, list) or len(items) > 5000:
            raise ValueError("网关资源列表格式错误")
        result = []
        for item in items:
            if not isinstance(item.get("ref"), str) or not 1 <= len(item["ref"]) <= 8192:
                raise ValueError("网关资源标识无效")
            entry = {
                "title": str(item["title"])[:200],
                "name": str(item.get("name", item["title"]))[:500],
                "year": int(item["year"]) if item.get("year") else None,
                "resolution": int(item.get("resolution", 0)),
                "size": int(item.get("size", 0)),
                "torrent_bytes": int(item.get("torrent_bytes", 0)),
                "format": "torrent",
                "ref": item["ref"],
            }
            raw_mag = item.get("magnet")
            if isinstance(raw_mag, str) and raw_mag.startswith("magnet:?"):
                try:
                    magnet_hash(raw_mag)
                    entry["magnet"] = raw_mag
                except ValueError:
                    pass
            result.append(entry)
        return result

    def resolve(self, resource):
        value = self.api("/v1/resolve", {"ref": resource["ref"]}).get("magnet", "")
        magnet_hash(value)
        return value


def normalize(text):
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", text or "").casefold())


def is_valid_douban_uid(uid: str) -> bool:
    if not uid or not (1 <= len(uid) <= 80):
        return False
    if uid.startswith(".") or uid.endswith(".") or ".." in uid:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,80}", uid))


def _resolve_douban_shortlink(short_url: str, http=None) -> str:
    own = http is None
    client_inst = http or httpx.Client(
        timeout=httpx.Timeout(5.0, connect=3.0),
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": BROWSER_UA},
    )
    try:
        resp = client_inst.get(short_url)
        loc = (resp.headers.get("location") or "").strip()
        if not loc:
            return ""
        u = urlsplit(loc)
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not (host == "douban.com" or host.endswith(".douban.com")):
            raise ValueError("短链目标不是有效的豆瓣主页地址")
        return loc
    except ValueError:
        raise
    except Exception:
        return ""
    finally:
        if own:
            client_inst.close()


def extract_douban_user_id(raw: str, http=None) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("没识别出豆瓣 ID，直接粘贴豆瓣主页链接或数字 ID 就行")

    short_m = re.search(r"https?://douc\.cc/[A-Za-z0-9_-]{1,32}", text)
    if short_m:
        expanded = _resolve_douban_shortlink(short_m.group(0), http=http)
        if expanded:
            text = f"{expanded} {text}"

    # 1) 手机豆瓣 App dispatch 分享链接: douban.com/doubanapp/dispatch?uri=/user/123456 或 %2Fpeople%2Fmy.name
    for url_m in re.finditer(r"https?://[^\s\"'<>]+", text):
        u = urlsplit(url_m.group(0))
        host = (u.hostname or "").lower()
        if host == "douban.com" or host.endswith(".douban.com"):
            for uri_val in parse_qs(u.query).get("uri", []):
                decoded_uri = unquote(uri_val)
                dm = re.search(r"/(?:people|user)/([A-Za-z0-9._-]{1,80})", decoded_uri)
                if dm:
                    cand = dm.group(1).strip(".")
                    if is_valid_douban_uid(cand):
                        return cand

    # 2) URL 编码形态兜底、douban:// 协议与常规网页/移动版 /people/ 或 /user/
    decoded_text = unquote(text)
    for target in (text, decoded_text):
        for pat in (
            r"douban://douban\.com/(?:people|user)/([A-Za-z0-9._-]{1,80})",
            r"(?:^|https?://)(?:[A-Za-z0-9-]+\.)?douban\.com/(?:people|user)/([A-Za-z0-9._-]{1,80})",
        ):
            m = re.search(pat, target)
            if m:
                cand = m.group(1).strip(".")
                if is_valid_douban_uid(cand):
                    return cand

    # 3) 若含非豆瓣网址，直接拒绝而不是误当成 ID
    if "://" in text or "/" in text.strip("/"):
        raise ValueError("没识别出豆瓣 ID，直接粘贴豆瓣主页链接或数字 ID 就行")

    cleaned = text.strip("/@ \t\r\n")
    if is_valid_douban_uid(cleaned):
        return cleaned
    raise ValueError("没识别出豆瓣 ID，直接粘贴豆瓣主页链接或数字 ID 就行")


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _parse_cn_or_int(token: str) -> int | None:
    t = (token or "").strip()
    if not t:
        return None
    if t.isdigit():
        return int(t)
    if t == "十":
        return 10
    if "十" in t:
        parts = t.split("十", 1)
        tens = _CN_DIGITS.get(parts[0], 1) if parts[0] else 1
        ones = _CN_DIGITS.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    if len(t) == 1 and t in _CN_DIGITS:
        return _CN_DIGITS[t]
    return None


def _extract_seasons(text: str) -> set[int]:
    s = unicodedata.normalize("NFKC", text or "")
    seasons: set[int] = set()
    for m in re.finditer(r"第\s*([一二两三四五六七八九十\d]{1,3})\s*季", s):
        n = _parse_cn_or_int(m.group(1))
        if n and 1 <= n <= 50:
            seasons.add(n)
    for m in re.finditer(r"(?i)\bS(\d{1,2})\s*[-~]\s*S?(\d{1,2})\b", s):
        a, b = int(m.group(1)), int(m.group(2))
        if 1 <= a <= b <= 50:
            seasons.update(range(a, b + 1))
    for m in re.finditer(r"(?i)(?:^|[\s._\-\[\]【】()])S(\d{1,2})(?:E\d{1,3}|(?=$|[\s._\-\[\]【】()]))", s):
        n = int(m.group(1))
        if 1 <= n <= 50:
            seasons.add(n)
    for m in re.finditer(r"(?i)\bSeason\s*(\d{1,2})\b", s):
        n = int(m.group(1))
        if 1 <= n <= 50:
            seasons.add(n)
    return seasons


def _strip_season_words(text: str) -> str:
    s = re.sub(r"第\s*[一二两三四五六七八九十\d]{1,3}\s*季", " ", text or "")
    s = re.sub(r"(?i)\b(?:Season\s*\d{1,2}|S\d{1,2}(?:\s*[-~]\s*S?\d{1,2})?)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_CAND_MOD_BRACKET_RE = re.compile(
    r"[\[【][^\]】]*(?:字幕|音轨|国语|国英|粤语|双语|简繁|中字|中英|特效|帧|高码|版本|杜比|HDR|原盘|BDMV|ISO|DIY|全\s*\d+\s*[集期话]|更至|更新|完结|集|4ksj|cmct|rarbg|dreamhd|parkhd|chd|frds|www\.|\.com|\.cn|\.net|\d+(?:\.\d+)?\s*[GGT M]B?)[^\]】]*[\]】]",
    re.I,
)
_CAND_TECH_STOP_RE = re.compile(
    r"(?i)(?:^|[\s._\-()])(?:2160p|1080p|720p|480p|UHD|ULTRAHD|Blu-?Ray|BDMV|BDRip|WEB-?DL|WEBRip|HDTV|REMUX|HEVC|AVC|x264|x265|H\.?26[45]|Atmos|TrueHD|DTS(?:-HD)?|DDP?\d|DoVi|HDR\d*\+?|120fps|60fps|Repack|Proper|Complete)\b"
)
_EDITION_SUFFIX_RE = re.compile(
    r"(?:导演剪辑版|加长版|未删减版|大师修复版|4K修复版|修复版|重制版|纪念版|终极版|剧场版)?$"
)
_RAW_DISC_RE = re.compile(
    r"(?i)(?:\b(?:BDMV|ISO|BDISO|DVDISO|DISC\s*\d+)\b|蓝光原盘|蓝光\s*ISO|\.iso\b)"
)


def _is_raw_disc(name: str) -> bool:
    return bool(_RAW_DISC_RE.search(name or ""))


def _extract_size_bytes(r: dict) -> int:
    sz = int(r.get("size") or 0)
    if sz > 0:
        return sz
    m = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|T|G|M)(?![A-Za-z])", str(r.get("name") or ""), re.I)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper()
    if unit.startswith("T"):
        return int(val * (1024**4))
    if unit.startswith("G"):
        return int(val * (1024**3))
    return int(val * (1024**2))


def _extract_resolution(r: dict) -> int:
    res = int(r.get("resolution") or 0)
    if res > 0:
        return res
    name = str(r.get("name") or "")
    if re.search(r"(?i)\b(?:2160p|4k|uhd)\b", name):
        return 2160
    if re.search(r"(?i)\b1080[pi]\b", name):
        return 1080
    if re.search(r"(?i)\b720p\b", name):
        return 720
    return 0


def _candidate_title_variants(raw_text: str, target_norm: str) -> list[str]:
    s = unicodedata.normalize("NFKC", str(raw_text or "")).strip()
    if not s:
        return []
    s = re.sub(r"\.(?:torrent|mkv|mp4|avi|iso|ts|m2ts)$", "", s, flags=re.I)
    # 剥离前导论坛帖号（如 2200.沙丘2 / 0835.第九区4k），但保护本身以该数字开头的片名（如 1917 / 2046）
    lead_m = re.match(r"^\s*(\d{3,6})[\s._-]+(?=[A-Za-z\u4e00-\u9fff\[【])", s)
    if lead_m and not target_norm.startswith(lead_m.group(1)):
        s = s[lead_m.end() :]

    s = _CAND_MOD_BRACKET_RE.sub(" ", s)
    # 若开头是 [佐杜洛夫斯基的沙丘].Jodorowskys... 这种片名括号，解开括号保留片名
    if re.match(r"^[\[【][^\]】]+[\]】]", s):
        s = re.sub(r"^[\[【]([^\]】]+)[\]】]", r"\1 ", s, count=1)
    s = re.sub(r"[\[【][^\]】]*[\]】]", " ", s)
    # 剥离紧贴在汉字后面的画质词（如 第九区4k -> 第九区）
    s = re.sub(
        r"(?<=[\u4e00-\u9fff])(?:4k|2160p|1080p|720p|uhd|hdr\d*\+?|dovi|bdmv|remux|bd|hd)(?=$|[\s._\-/]|[A-Za-z])",
        " ",
        s,
        flags=re.I,
    )
    # 在技术规格词处截断
    m_tech = _CAND_TECH_STOP_RE.search(s)
    if m_tech and m_tech.start() > 0:
        s = s[: m_tech.start()]
    # 在年份处截断（仅当目标片名本身不含该年份数字，保护《银翼杀手2049》《1917》）
    for ym in re.finditer(r"(?:^|[\s._\-()])((?:19|20)\d{2})(?=$|[\s._\-()])", s):
        yr_str = ym.group(1)
        if yr_str not in target_norm and ym.start() > 0:
            s = s[: ym.start()]
            break

    s = re.sub(r"-\d{4,6}$", "", s)
    variants: list[str] = []
    for part in s.split("/"):
        seg = re.sub(r"[._]+", " ", part)
        seg = re.sub(r"\s+", " ", seg).strip(" ._-()[]【】")
        if not seg:
            continue
        variants.append(seg)
        # 若含汉字且后面紧跟英文译名段（如 "沙丘2 Dune Part Two" / "第九区 District 9"），拆分出纯中文主标题与英文主标题
        if re.search(r"[\u4e00-\u9fff]", seg):
            zh_split = re.search(r"(?<=[\u4e00-\u9fff\d季部篇）)】])\s+[A-Za-z]{2,}\b", seg)
            if zh_split:
                zh_part = seg[: zh_split.start()].strip()
                en_part = seg[zh_split.start() :].strip()
                if zh_part:
                    variants.append(zh_part)
                if en_part:
                    variants.append(en_part)
    # 增加剥离常见版本修饰词（如导演剪辑版/修复版）的变体，但不剥离数字/续集词
    extra: list[str] = []
    for v in variants:
        stripped_ed = _EDITION_SUFFIX_RE.sub("", v).strip()
        if stripped_ed and stripped_ed != v:
            extra.append(stripped_ed)
    variants.extend(extra)
    return variants


def _candidate_matches(title: str, year: int | None, r: dict) -> bool:
    norm_target = normalize(title)
    if not norm_target:
        return False

    full_cand_text = f"{r.get('title', '')} {r.get('name', '')}"
    t_seasons = _extract_seasons(title)
    c_seasons = _extract_seasons(full_cand_text)

    if t_seasons:
        if c_seasons and not (t_seasons & c_seasons):
            return False
        if not c_seasons and 1 not in t_seasons:
            return False
    else:
        # 目标无季号时，排除明确标为第 2 季及以上的剧集
        if c_seasons and not (1 in c_seasons and len(c_seasons) == 1) and any(x >= 2 for x in c_seasons):
            return False

    # 年份校验：双方均有年份时允许 ±1 年误差（电影节首映年 vs 院线上映年），无年份剧集包兼容
    r_year = r.get("year")
    if not r_year:
        ym = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", str(r.get("name") or ""))
        if ym and ym.group(1) not in norm_target:
            r_year = int(ym.group(1))
    if year and r_year and abs(int(r_year) - int(year)) > 1:
        return False

    norm_base_target = normalize(_strip_season_words(title))
    season_verified = bool(t_seasons and c_seasons and (t_seasons & c_seasons))

    all_variants: list[str] = []
    for field in (r.get("name", ""), r.get("title", "")):
        all_variants.extend(_candidate_title_variants(field, norm_target))

    for v in all_variants:
        nv = normalize(v)
        if not nv:
            continue
        if nv == norm_target:
            return True
        if season_verified and norm_base_target and normalize(_strip_season_words(v)) == norm_base_target:
            return True
    return False


def choose_candidate(title, year, candidates):
    eligible = [r for r in candidates if _candidate_matches(title, year, r)]
    if not eligible:
        return None

    def rank_key(r):
        name = f"{r.get('name', '')} {r.get('title', '')}"
        not_raw_disc = not _is_raw_disc(name)
        not_single_ep = not bool(re.search(r"(?i)\bS\d{1,2}E\d{1,3}\b|第\s*\d+\s*集", name))
        res = _extract_resolution(r)
        r_year = r.get("year")
        exact_year = (int(r_year) == int(year)) if (year and r_year) else False
        has_cn_sub = bool(re.search(r"中字|中文字幕|简繁|双语|国英|国粤|特效字幕", name))
        has_hdr_dv = bool(re.search(r"(?i)杜比视界|dolby\s*vision|\bdovi\b|hdr", name))
        sz = _extract_size_bytes(r)
        # 单文件 4K 倾向合理高码率体积（4GB~65GB 优先于超大或未知 0 字节）
        reasonable_size = 1 if (4 * 1024**3 <= sz <= 65 * 1024**3) else (0 if sz > 0 else -1)
        return (not_raw_disc, not_single_ep, res, exact_year, has_cn_sub, has_hdr_dv, reasonable_size, sz)

    return max(eligible, key=rank_key)


class DoubanSource:
    def __init__(self, http=None, sleep=time.sleep, allow_truncate=False):
        if http is None:
            self.http = httpx.Client(
                verify=_TLS_CTX,
                timeout=_POOL_TIMEOUT,
                limits=_POOL_LIMITS,
                follow_redirects=False,
                trust_env=False,
                headers={
                    "User-Agent": BROWSER_UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            )
        else:
            self.http = http
        self.sleep = sleep
        self.allow_truncate = allow_truncate
        self.snapshot = {}
        self.nickname = ""

    def fetch(self, user_id, statuses, max_pages=100, on_preview=None):
        if not is_valid_douban_uid(user_id):
            raise ValueError("豆瓣用户 ID 格式不正确")
        items = {}
        self.snapshot = {"visible": 0, "declared": 0, "visibility_gap": False}
        self.nickname = ""
        preview_emitted = False
        for status in statuses:
            if status not in ("wish", "do", "collect"):
                raise ValueError("未知豆瓣片单类型")
            url = f"https://movie.douban.com/people/{quote(user_id)}/{status}"
            visited = set()
            status_ids = set()
            declared_total = None
            verified_last_page = False
            for page in range(max_pages):
                if url in visited:
                    raise ValueError("豆瓣分页循环，结果不完整")
                visited.add(url)
                text = limited_get(self.http, url, limit=2 * 1024 * 1024).decode("utf-8", errors="replace")
                soup = BeautifulSoup(text, "html.parser")
                if page == 0:
                    heading = soup.find("h1") or soup.find("title")
                    heading_text = heading.get_text(" ", strip=True) if heading else ""
                    total = re.search(r"(?:想看|在看|看过).*?[（(](\d+)[)）]", heading_text)
                    declared_total = int(total[1]) if total else None
                    nick_m = re.match(
                        r"^(.+?)\s*(?:想看|在看|看过)的(?:电影|影视|电视剧|剧集)", heading_text
                    )
                    if nick_m:
                        nick = nick_m.group(1).strip()
                        if nick and nick != "我":
                            self.nickname = nick[:60]
                if re.search(r"captcha|安全验证|异常请求|访问豆瓣的方式有点像机器人", text, re.I):
                    raise ValueError("豆瓣要求验证，已停止同步；请稍后在豆瓣处理")
                containers = soup.select(".item")
                count = 0
                for item in containers:
                    a = item.select_one('.title a[href*="/subject/"]')
                    if not a:
                        raise ValueError("豆瓣条目解析不完整，未更新基线")
                    match = re.search(r"/subject/(\d+)/", a.get("href", ""))
                    if not match:
                        raise ValueError("豆瓣条目 ID 无效")
                    titles = [v.strip() for v in a.get_text(" ", strip=True).split(" / ")]
                    intro = item.select_one(".intro")
                    year = re.search(r"(?<!\d)((?:19|20)\d{2})(?:-|\b)", intro.get_text() if intro else "")
                    items.setdefault(
                        match[1],
                        {
                            "subject_id": match[1],
                            "title": titles[0],
                            "year": int(year[1]) if year else None,
                            "douban_status": status,
                            "cover": douban_cover(item),
                            "marked_date": (
                                item.select_one(".date").get_text(strip=True)
                                if item.select_one(".date")
                                else ""
                            ),
                        },
                    )
                    status_ids.add(match[1])
                    count += 1
                if not count and not (soup.select_one(".grid-view") or "还没有" in text or "尚未" in text):
                    raise ValueError("无法读取豆瓣公开片单，未更新基线")
                next_link = soup.select_one('.next a[href], a[rel="next"][href]')
                if on_preview and not preview_emitted and (page >= 2 or not next_link):
                    preview_emitted = True
                    on_preview(list(items.values()), dict(self.snapshot), self.nickname, not bool(next_link))
                if not next_link:
                    paginator = soup.select_one(".paginator .thispage[data-total-page]")
                    if paginator:
                        try:
                            total_pages = int(paginator["data-total-page"])
                            current_page = int(paginator.get_text(strip=True))
                        except (ValueError, TypeError):
                            raise ValueError("豆瓣分页信息不完整") from None
                        if current_page != page + 1 or current_page != total_pages:
                            raise ValueError("豆瓣分页提前结束，结果不完整")
                        verified_last_page = True
                    break
                next_url = urljoin(url, next_link["href"])
                u = urlsplit(next_url)
                expected_prefix = f"/people/{user_id}/{status}"
                if (
                    u.scheme != "https"
                    or u.netloc != "movie.douban.com"
                    or not (
                        u.path.startswith(f"/people/{quote(user_id)}/{status}")
                        or unquote(u.path).startswith(expected_prefix)
                    )
                ):
                    raise ValueError("豆瓣分页地址异常")
                url = next_url
                if page + 1 == max_pages:
                    if self.allow_truncate and status_ids:
                        self.snapshot["visibility_gap"] = True
                        self.snapshot["truncated"] = True
                        verified_last_page = True
                        break
                    raise ValueError("豆瓣分页超过限制，结果不完整")
                self.sleep(0.5)
            if declared_total is not None and len(status_ids) != declared_total:
                if not verified_last_page or len(status_ids) > declared_total or not status_ids:
                    raise ValueError("豆瓣页面总数与已解析条目不一致，结果不完整；未更新基线")
                self.snapshot["visibility_gap"] = True
            self.snapshot["declared"] += declared_total if declared_total is not None else len(status_ids)
        self.snapshot["visible"] = len(items)
        return list(items.values())
