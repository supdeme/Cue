import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet


def magnet_hash(value):
    if len(value) > 16384 or not value.startswith("magnet:?"):
        raise ValueError("需要有效的 BitTorrent v1 磁力链接")
    for xt in parse_qs(urlsplit(value).query).get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            h = xt[9:]
            if re.fullmatch(r"[a-fA-F0-9]{40}", h):
                return h.lower()
            if re.fullmatch(r"[a-zA-Z2-7]{32}", h):
                return base64.b32decode(h.upper()).hex()
    raise ValueError("磁力链接缺少有效的 BTIH；暂不支持纯 v2 种子")


def torrent_magnet(data):
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("种子文件超过 8 MiB")
    info_span = None

    def parse(pos, depth=0):
        nonlocal info_span
        if depth > 64 or pos >= len(data):
            raise ValueError("无效种子")
        start = pos
        kind = data[pos : pos + 1]
        if kind == b"i":
            end = data.find(b"e", pos)
            raw = data[pos + 1 : end]
            if end < 0 or not re.fullmatch(rb"0|-?[1-9][0-9]*", raw):
                raise ValueError("无效整数")
            return int(raw), end + 1
        if kind in (b"d", b"l"):
            value = {} if kind == b"d" else []
            pos += 1
            while pos < len(data) and data[pos : pos + 1] != b"e":
                key, pos = parse(pos, depth + 1)
                if kind == b"d":
                    if not isinstance(key, bytes) or key in value:
                        raise ValueError("无效或重复的字典键")
                    item_start = pos
                    item, pos = parse(pos, depth + 1)
                    value[key] = item
                    if depth == 0 and key == b"info":
                        info_span = (item_start, pos)
                else:
                    value.append(key)
            if pos >= len(data):
                raise ValueError("种子数据不完整")
            return value, pos + 1
        colon = data.find(b":", pos, pos + 20)
        if colon < 0 or not re.fullmatch(rb"0|[1-9][0-9]*", data[start:colon]):
            raise ValueError("无效字符串长度")
        end = colon + 1 + int(data[start:colon])
        if end > len(data):
            raise ValueError("种子数据不完整")
        return data[colon + 1 : end], end

    value, end = parse(0)
    if end != len(data) or not isinstance(value, dict) or not isinstance(value.get(b"info"), dict):
        raise ValueError("缺少 info 字典或有尾随数据")
    if b"pieces" not in value[b"info"]:
        raise ValueError("暂不支持纯 v2 种子")
    return "magnet:?xt=urn:btih:" + hashlib.sha1(data[slice(*info_span)]).hexdigest()


def private_file(path, value):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return Path(path).read_text(encoding="utf-8").strip()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)
    return value


def acquire_instance_lock(lock_path):
    """Acquire a non-blocking cross-platform single-instance file lock (POSIX fcntl / Windows msvcrt)."""
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write("0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        raise RuntimeError("该数据目录已有 Cue 实例在运行，只支持单进程部署") from None


def safe_folder(title):
    return re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", title).strip(" .")[:100] or "Untitled"


_TECH_CUT_RE = re.compile(
    r"(?i)(?:^|[\s._\-\[\]【】()])(?:2160p|1080p|720p|480p|UHD|ULTRAHD|Blu-?Ray|BDMV|BDRip|WEB-?DL|WEBRip|HDTV|REMUX|HEVC|AVC|x264|x265|H\.?26[45]|Atmos|TrueHD|DTS(?:-HD)?|DDP?\d|DoVi|HDR\d*\+?|120fps|60fps)\b"
)
_BRACKET_MOD_RE = re.compile(
    r"[\[【][^\]】]*(?:字幕|音轨|国语|国英|粤语|双语|简繁|特效|帧率|高码|版本|杜比|HDR|原盘|BDMV|ISO|DIY|4ksj|cmct|rarbg|dreamhd|parkhd|www\.|\.com|\.cn|\.net|\d+(?:\.\d+)?\s*[GM]B?)[^\]】]*[\]】]",
    re.I,
)


def clean_folder_title(title: str) -> str:
    s = str(title or "").strip()
    if not s:
        return "Untitled"
    s = re.sub(r"\.(?:torrent|mkv|mp4|avi|iso|ts|m2ts)$", "", s, flags=re.I)
    s = re.sub(r"^\d{3,6}[\s._-]+(?=[A-Za-z\u4e00-\u9fff\[【])", "", s)
    s = _BRACKET_MOD_RE.sub(" ", s)
    if re.match(r"^[\[【][^\]】]+[\]】]", s):
        s = re.sub(r"^[\[【]([^\]】]+)[\]】]", r"\1 ", s, count=1)
    s = re.sub(r"[\[【][^\]】]*[\]】]", " ", s)
    m_tech = _TECH_CUT_RE.search(s)
    if m_tech and m_tech.start() > 0:
        s = s[: m_tech.start()]
    s = re.sub(r"(?<=[\u4e00-\u9fff])(?:4k|2160p|1080p|uhd|bd)\b", "", s, flags=re.I)
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(r"-\d{4,6}$", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-()[]【】")
    return s or str(title).strip() or "Untitled"


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cipher = Fernet(
            private_file(self.directory / "master.key", Fernet.generate_key().decode()).encode()
        )
        self.token = private_file(self.directory / "admin.token", secrets.token_urlsafe(32))
        self.path = self.directory / "cinebridge.db"
        self._last_resource_cleanup = 0.0
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY, name TEXT NOT NULL,
              kind TEXT NOT NULL, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, title TEXT NOT NULL, magnet TEXT NOT NULL,
              info_hash TEXT NOT NULL, downloader_id TEXT NOT NULL, folder TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'queued', progress REAL NOT NULL DEFAULT 0,
              message TEXT NOT NULL DEFAULT '', files TEXT NOT NULL DEFAULT '[]',
              created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(info_hash,downloader_id));
            CREATE TABLE IF NOT EXISTS resources(id TEXT PRIMARY KEY, source_id TEXT NOT NULL,
              title TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS subscriptions(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS watchlist(id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL,
              subject_id TEXT NOT NULL, title TEXT NOT NULL, year INTEGER, status TEXT NOT NULL,
              task_id TEXT, last_search REAL NOT NULL DEFAULT 0, UNIQUE(subscription_id,subject_id));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,
              created REAL NOT NULL, message TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_resources_source_created ON resources(source_id, created DESC);
            CREATE INDEX IF NOT EXISTS idx_resources_created ON resources(created);
            CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created DESC);
            CREATE INDEX IF NOT EXISTS idx_watchlist_subject ON watchlist(subject_id);
            """)
            columns = {r[1] for r in db.execute("PRAGMA table_info(watchlist)")}
            if "cover" not in columns:
                db.execute("ALTER TABLE watchlist ADD COLUMN cover TEXT NOT NULL DEFAULT ''")
            if "best_magnet" not in columns:
                db.execute("ALTER TABLE watchlist ADD COLUMN best_magnet TEXT NOT NULL DEFAULT ''")
            if "best_name" not in columns:
                db.execute("ALTER TABLE watchlist ADD COLUMN best_name TEXT NOT NULL DEFAULT ''")
            if "best_resolution" not in columns:
                db.execute("ALTER TABLE watchlist ADD COLUMN best_resolution INTEGER NOT NULL DEFAULT 0")
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        self.cleanup_resources()

    def seed_public_gateway(self, url):
        """Connect the public search gateway once on first start; deleting it is respected."""
        marker = self.directory / "public-gateway.seeded"
        if not url or marker.exists():
            return
        if not any(c["kind"] == "gateway" for c in self.connections()):
            self.save_connection({"name": "云端检索", "kind": "gateway", "config": {"url": url, "token": ""}, "enabled": True})
        marker.write_text(url + "\n", encoding="utf-8")

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def event(self, message):
        with self.db() as db:
            db.execute("INSERT INTO events(created,message) VALUES (?,?)", (time.time(), message))
            db.execute("DELETE FROM events WHERE id < (SELECT MAX(id)-1000 FROM events)")

    def events(self):
        with self.db() as db:
            return [dict(x) for x in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30")]

    def get_setting(self, key, default=""):
        with self.db() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (key, str(value)))

    def all_settings(self):
        with self.db() as db:
            return {r[0]: r[1] for r in db.execute("SELECT key,value FROM settings")}

    def save_connection(self, obj):
        cid = obj.get("id") or uuid.uuid4().hex
        kind = obj["kind"]
        if kind not in ("alist", "json", "cd2", "gateway", "p115"):
            raise ValueError("未知连接类型")
        config = dict(obj.get("config", {}))
        if obj.get("id"):
            old = self.connection(cid, private=True)
            if old and old["kind"] == kind:
                if kind == "p115":
                    for field in ("cookie", "account", "uid"):
                        if not config.get(field):
                            config[field] = old["config"].get(field, "")
                else:
                    for field in ("token",) if kind == "gateway" else ("token", "username", "password"):
                        if not config.get(field):
                            config[field] = old["config"].get(field, "")
        if kind == "p115":
            if not config.get("cookie"):
                raise ValueError("请先用 115 App 扫码登录")
            root = str(config.get("root") or "/Cue影音").strip() or "/Cue影音"
            if not root.startswith("/"):
                root = "/" + root
            config["root"] = root
        else:
            url = urlsplit(config.get("url", ""))
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username
                or url.password
                or url.fragment
            ):
                raise ValueError("连接地址须为 HTTP(S)，凭据请填写在令牌字段")
            if kind == "gateway" and (url.scheme != "https" or url.query or set(config) - {"url", "token"}):
                raise ValueError("云端网关须使用 HTTPS，仅填写网关地址和访问令牌")
            if kind in ("alist", "cd2") and url.query:
                raise ValueError("服务地址不能包含查询参数")
        encrypted = self.cipher.encrypt(json.dumps(config).encode()).decode()
        with self.db() as db:
            db.execute(
                "INSERT INTO connections VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "name=excluded.name,kind=excluded.kind,config=excluded.config,enabled=excluded.enabled",
                (cid, obj["name"][:100], kind, encrypted, int(obj.get("enabled", True))),
            )
        return self.connection(cid)

    def _decode_connection(self, row, private=False):
        out = dict(row)
        out["config"] = json.loads(self.cipher.decrypt(out["config"].encode()))
        if not private:
            out["has_token"] = bool(out["config"].pop("token", None))
            out["has_cookie"] = bool(out["config"].pop("cookie", None))
            out["has_login"] = bool(out["config"].pop("username", None))
            out["config"].pop("password", None)
        return out

    def connection(self, cid, private=False):
        with self.db() as db:
            row = db.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone()
        return self._decode_connection(row, private) if row else None

    def connections(self, private=False):
        with self.db() as db:
            rows = db.execute("SELECT * FROM connections ORDER BY rowid").fetchall()
        return [self._decode_connection(row, private) for row in rows]

    def delete_connection(self, cid):
        with self.db() as db:
            if db.execute(
                "SELECT 1 FROM tasks WHERE downloader_id=? AND status NOT IN ('completed','cancelled')",
                (cid,),
            ).fetchone():
                raise ValueError("连接仍有关联任务，请先处理任务")
            for sub in self.subscriptions():
                if sub.get("downloader_id") == cid:
                    raise ValueError("连接仍被订阅使用")
            db.execute("DELETE FROM connections WHERE id=?", (cid,))

    def enqueue(self, title, magnet, downloader_id, root):
        h = magnet_hash(magnet)
        if not root.startswith("/") or ".." in root.split("/") or "\\" in root:
            raise ValueError("目标目录须为绝对云盘路径")
        clean_name = clean_folder_title(title)
        folder = root.rstrip("/") + "/" + safe_folder(clean_name) + " [" + h[:8] + "]"
        now = time.time()
        with self.db() as db:
            existing = db.execute(
                "SELECT id, status FROM tasks WHERE info_hash=? AND downloader_id=?", (h, downloader_id)
            ).fetchone()
            if existing:
                tid, old_status = existing[0], existing[1]
                if old_status in ("cancelled", "failed"):
                    db.execute(
                        "UPDATE tasks SET title=?,magnet=?,folder=?,status='queued',progress=0,message='已重新提交',updated=? WHERE id=?",
                        (title[:200], magnet, folder, now, tid),
                    )
            else:
                tid = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO tasks(id,title,magnet,info_hash,downloader_id,folder,created,updated) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (tid, title[:200], magnet, h, downloader_id, folder, now, now),
                )
        return self.task(tid)

    def delete_task(self, tid):
        with self.db() as db:
            row = db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
            if not row:
                raise ValueError("任务不存在")
            if row[0] == "submitting":
                raise ValueError("任务正在提交中，请稍后再试")
            db.execute("UPDATE watchlist SET task_id=NULL WHERE task_id=?", (tid,))
            db.execute("DELETE FROM tasks WHERE id=?", (tid,))

    def unbind_p115(self):
        now = time.time()
        with self.db() as db:
            p115_ids = [
                r[0] for r in db.execute("SELECT id FROM connections WHERE kind='p115'").fetchall()
            ]
            for cid in p115_ids:
                db.execute(
                    "UPDATE tasks SET status='cancelled',message='已解绑 115 连接',updated=? "
                    "WHERE downloader_id=? AND status='queued'",
                    (now, cid),
                )
                db.execute("DELETE FROM connections WHERE id=?", (cid,))
            subs = [
                json.loads(r[0]) for r in db.execute("SELECT data FROM subscriptions ORDER BY rowid").fetchall()
            ]
            for sub in subs:
                if sub.get("downloader_id") in p115_ids or (not p115_ids and sub.get("auto_download")):
                    sub["auto_download"] = False
                    sub["downloader_id"] = ""
                    db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(sub), sub["id"]))
        return p115_ids

    @staticmethod
    def _decode_task(row):
        out = dict(row)
        out["files"] = json.loads(out["files"])
        return out

    def task(self, tid):
        with self.db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        return self._decode_task(row) if row else None

    def tasks(self):
        with self.db() as db:
            rows = db.execute("SELECT * FROM tasks ORDER BY created DESC").fetchall()
        return [self._decode_task(row) for row in rows]

    def update_task(self, tid, **fields):
        allowed = {"status", "progress", "message", "files"}
        if not fields or not fields.keys() <= allowed:
            raise ValueError("非法任务更新")
        if "files" in fields:
            fields["files"] = json.dumps(fields["files"])
        fields["updated"] = time.time()
        with self.db() as db:
            db.execute(
                "UPDATE tasks SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
                (*fields.values(), tid),
            )

    def claim(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM tasks WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
            if not row:
                return None
            db.execute("UPDATE tasks SET status='submitting',updated=? WHERE id=?", (time.time(), row[0]))
        return self.task(row[0])

    def recover(self):
        with self.db() as db:
            db.execute(
                "UPDATE tasks SET status='needs_review',message='服务重启，正在核对远端提交结果' WHERE status='submitting'"
            )

    @staticmethod
    def _prepare_resource(item, source_id, now):
        value = dict(item, source_id=source_id)
        raw_mag = value.get("magnet")
        if isinstance(raw_mag, str) and raw_mag.startswith("magnet:?"):
            with contextlib.suppress(ValueError):
                value["info_hash"] = magnet_hash(raw_mag)
        rid = hashlib.sha256((source_id + "\n" + json.dumps(item, sort_keys=True)).encode()).hexdigest()[:24]
        value["id"] = rid
        return value, (rid, source_id, item["title"], json.dumps(value), now)

    def cache_resource(self, item, source_id):
        return self.cache_resources([item], source_id)[0]

    def cache_resources(self, items, source_id, ttl_seconds=86400):
        now = time.time()
        values, rows = [], []
        for item in items:
            value, row = self._prepare_resource(item, source_id, now)
            values.append(value)
            rows.append(row)
        if not rows and now - self._last_resource_cleanup < 300:
            return values
        with self.db() as db:
            if rows:
                db.executemany("INSERT OR REPLACE INTO resources VALUES (?,?,?,?,?)", rows)
            if ttl_seconds > 0 and now - self._last_resource_cleanup >= 300:
                db.execute(
                    "DELETE FROM resources WHERE source_id != 'import' AND created < ?",
                    (now - ttl_seconds,),
                )
                self._last_resource_cleanup = now
        return values

    def cleanup_resources(self, max_age=86400):
        now = time.time()
        with self.db() as db:
            cur = db.execute(
                "DELETE FROM resources WHERE source_id != 'import' AND created < ?",
                (now - max_age,),
            )
            self._last_resource_cleanup = now
            return cur.rowcount

    def update_resource_magnet(self, rid, magnet):
        h = magnet_hash(magnet)
        with self.db() as db:
            row = db.execute("SELECT data FROM resources WHERE id=?", (rid,)).fetchone()
            if not row:
                return None
            value = json.loads(row[0])
            if value.get("magnet") == magnet and value.get("info_hash") == h:
                return value
            value["magnet"] = magnet
            value["info_hash"] = h
            db.execute("UPDATE resources SET data=? WHERE id=?", (json.dumps(value), rid))
            return value

    def resource(self, rid):
        with self.db() as db:
            row = db.execute("SELECT data FROM resources WHERE id=?", (rid,)).fetchone()
        return json.loads(row[0]) if row else None

    def imported_resources(self, query):
        with self.db() as db:
            rows = db.execute(
                "SELECT data FROM resources WHERE source_id='import' ORDER BY created DESC"
            ).fetchall()
        needle = query.casefold()
        out = []
        for r in rows:
            obj = json.loads(r[0])
            if needle in obj["title"].casefold():
                out.append(obj)
        return out

    def save_subscription(self, obj):
        sid = obj.get("id") or uuid.uuid4().hex
        old = self.subscription(sid) or {}
        merged = {**old, **obj, "id": sid}
        merged.setdefault("initialized", False)
        merged.setdefault("enabled", True)
        merged.setdefault("last_poll", 0)
        merged.setdefault("message", "")
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?)", (sid, json.dumps(merged)))
        return merged

    def subscription(self, sid):
        with self.db() as db:
            row = db.execute("SELECT data FROM subscriptions WHERE id=?", (sid,)).fetchone()
        return json.loads(row[0]) if row else None

    def subscriptions(self):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT data FROM subscriptions ORDER BY rowid")]

    def delete_subscription(self, sid):
        with self.db() as db:
            db.execute("DELETE FROM watchlist WHERE subscription_id=?", (sid,))
            db.execute("DELETE FROM subscriptions WHERE id=?", (sid,))

    def watchlist_cover(self, subject_id):
        with self.db() as db:
            row = db.execute(
                "SELECT cover FROM watchlist WHERE subject_id=? AND cover!='' ORDER BY rowid DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
        return row[0] if row else ""

    def watchlist(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM watchlist ORDER BY rowid DESC")]

    def watchlist_item(self, wid):
        with self.db() as db:
            row = db.execute("SELECT * FROM watchlist WHERE id=?", (wid,)).fetchone()
            return dict(row) if row else None

    def watch_item(self, wid):
        with self.db() as db:
            row = db.execute("SELECT * FROM watchlist WHERE id=?", (wid,)).fetchone()
            if not row:
                raise ValueError("想看条目不存在")
            if row["status"] in ("baseline", "needs_review", "waiting"):
                db.execute("UPDATE watchlist SET status='waiting', last_search=0 WHERE id=?", (wid,))
            updated = db.execute("SELECT * FROM watchlist WHERE id=?", (wid,)).fetchone()
            return dict(updated)

    def watch_all_baseline(self):
        with self.db() as db:
            cur = db.execute(
                "UPDATE watchlist SET status='waiting', last_search=0 WHERE status IN ('baseline', 'needs_review')"
            )
            count = cur.rowcount
            subs = [
                json.loads(r[0]) for r in db.execute("SELECT data FROM subscriptions ORDER BY rowid").fetchall()
            ]
            for sub in subs:
                sub["import_history"] = True
                db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(sub), sub["id"]))
        return count
