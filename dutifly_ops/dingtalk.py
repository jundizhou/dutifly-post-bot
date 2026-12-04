"""Owner-configured DingTalk alerts for first-time collection robot posts."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import urlencode, urlsplit

from .credentials import atomic_write
from .policy import load_config, now
from .storage import Store


WEBHOOK = re.compile(r"https://oapi\.dingtalk\.com/robot/send\?access_token=[a-zA-Z0-9_-]{1,256}")
SECRET = re.compile(r"SEC[a-zA-Z0-9_-]{1,256}")
PLATFORMS = {"reddit": "Reddit", "x": "X", "linkedin": "LinkedIn"}
UNKNOWN = "发送结果待核对，请查看钉钉群。为避免重复提醒，系统不会自动重发这批帖子。"


def _setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS dingtalk_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER, scope TEXT, destination TEXT,
        next_attempt REAL DEFAULT 0, failures INTEGER DEFAULT 0, last_error TEXT, last_sent_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS dingtalk_posts (
        thread TEXT PRIMARY KEY, platform TEXT, source TEXT, title TEXT, url TEXT,
        state TEXT DEFAULT 'pending', started REAL)""")
    db.execute("CREATE INDEX IF NOT EXISTS dingtalk_state ON dingtalk_posts(state)")
    db.execute("CREATE INDEX IF NOT EXISTS collection_thread ON collection_robot_posts(url)")
    # Both checkpoints and final results upsert canonical thread IDs. Only an
    # actual insert fires this trigger, in the same transaction as collection.
    db.execute("""CREATE TRIGGER IF NOT EXISTS dingtalk_new_post
        AFTER INSERT ON collection_robot_posts
        WHEN json_extract(NEW.record_json,'$.synthetic')=0
          AND EXISTS(SELECT 1 FROM dingtalk_settings WHERE enabled=1
                     AND (scope='all' OR scope=json_extract(NEW.record_json,'$.platform')))
          AND NOT EXISTS(SELECT 1 FROM collection_robot_posts
                         WHERE url=NEW.url AND robot_id<>NEW.robot_id)
        BEGIN
            INSERT INTO dingtalk_posts(thread,platform,source,title,url)
            VALUES(NEW.url,json_extract(NEW.record_json,'$.platform'),NEW.community,
                   json_extract(NEW.record_json,'$.title'),json_extract(NEW.record_json,'$.url'))
            ON CONFLICT(thread) DO NOTHING;
        END""")


def _settings(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='dingtalk_settings'").fetchone():
        return db.execute("SELECT * FROM dingtalk_settings WHERE id=1").fetchone()


def _path(config_path):
    return Path(config_path).resolve().parent / ".env.dutifly-dingtalk.json"


def _credentials(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "", ""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("钉钉凭据文件须归控制器所有，权限为 0600")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _validate(data["webhook"], data["secret"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("钉钉凭据文件格式错误") from None


def _validate(webhook, secret):
    if not isinstance(webhook, str) or webhook and not WEBHOOK.fullmatch(webhook):
        raise ValueError("请填写钉钉群自定义机器人的 HTTPS Webhook")
    if not isinstance(secret, str) or secret and (not webhook or not SECRET.fullmatch(secret)):
        raise ValueError("请填写 Webhook 和以 SEC 开头的钉钉加签密钥")
    return webhook, secret


def _destination(webhook):
    return hashlib.sha256(webhook.encode()).hexdigest()


def status(store, config_path):
    result = {"enabled": False, "scope": "reddit", "webhook_present": False, "secret_present": False,
              "pending": 0, "sent": 0, "unknown": 0, "last_sent_at": None, "last_error": None}
    settings = _settings(store.db)
    if settings is None:
        return result
    counts = dict(store.db.execute("SELECT state, count(*) FROM dingtalk_posts GROUP BY state"))
    result.update(enabled=bool(settings["enabled"]), scope=settings["scope"],
                  pending=counts.get("pending", 0) + counts.get("sending", 0),
                  sent=counts.get("sent", 0), unknown=counts.get("unknown", 0),
                  last_error=settings["last_error"], last_sent_at=settings["last_sent_at"])
    try:
        webhook, secret = _credentials(_path(config_path))
        if _destination(webhook) != settings["destination"]:
            result["last_error"] = "钉钉凭据与配置不一致，请重新保存"
        else:
            result.update(webhook_present=bool(webhook), secret_present=bool(secret))
    except (OSError, ValueError):
        result["last_error"] = "无法读取钉钉凭据，请检查文件权限和配置"
    return result


def save_config(store, config_path, body):
    if (not isinstance(body, dict) or set(body) - {"enabled", "scope", "webhook", "secret"}
            or type(body.get("enabled")) is not bool):
        raise ValueError("钉钉提醒配置无效")
    path = _path(config_path)
    with store.transaction():
        _setup(store.db)
        settings = _settings(store.db)
        scope = body.get("scope", settings["scope"] if settings else "reddit")
        if scope not in ("all", "reddit"):
            raise ValueError("请选择支持的采集平台")
        old_webhook, old_secret = _credentials(path)
        webhook = body.get("webhook", old_webhook)
        secret = body.get("secret", old_secret if webhook == old_webhook else "")
        _validate(webhook, secret)
        if body["enabled"] and not webhook:
            raise ValueError("请先填写钉钉 Webhook")
        destination = _destination(webhook)
        if settings and settings["destination"] != destination:
            store.db.execute("UPDATE dingtalk_posts SET state='cancelled' WHERE state='pending'")
        elif scope != "all":
            store.db.execute("UPDATE dingtalk_posts SET state='cancelled' WHERE state='pending' AND platform<>?", (scope,))
        store.db.execute("""INSERT INTO dingtalk_settings(id,enabled,scope,destination) VALUES(1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, scope=excluded.scope,
            destination=excluded.destination, failures=0, last_error=NULL,
            next_attempt=min(next_attempt,?)""", (body["enabled"], scope, destination, time.time() + 5))
        # A destination mismatch after a crash blocks delivery until reconfigured.
        atomic_write(path, json.dumps({"webhook": webhook, "secret": secret}).encode())
    return status(store, config_path)


def _post_text(row):
    platform = row["platform"]
    url = row["url"]
    parsed = urlsplit(url)
    if platform not in PLATFORMS or parsed.scheme != "https" or parsed.query:
        return None
    if platform == "reddit" and len(parsed.path.strip("/").split("/")) > 5:
        return None  # A Reddit comment permalink includes an extra comment ID.
    source = PLATFORMS[platform]
    if platform == "reddit":
        source += " " + row["source"]
    title = " ".join(row["title"].split())[:240]
    if len(url.encode()) > 2500:
        url = row["thread"]
    return f"{source}\n{title}\n{url}"


def _send(webhook, secret, content):
    path = webhook.removeprefix("https://oapi.dingtalk.com")
    if secret:
        stamp = str(int(time.time() * 1000))
        signature = hmac.digest(secret.encode(), f"{stamp}\n{secret}".encode(), "sha256")
        path += "&" + urlencode({"timestamp": stamp, "sign": base64.b64encode(signature)})
    body = json.dumps({"msgtype": "text", "text": {"content": content}}, ensure_ascii=False).encode()
    # A fixed HTTPS destination, no redirects, and no raw URL/response in errors.
    connection = http.client.HTTPSConnection("oapi.dingtalk.com", timeout=10)
    try:
        try:
            connection.connect()
        except OSError:
            return "pending", "无法连接钉钉，将自动重试"
        connection.request("POST", path, body, {"Content-Type": "application/json; charset=utf-8"})
        response = connection.getresponse()
        if 400 <= response.status < 500 and response.status != 408:
            return "pending", f"钉钉拒绝请求（HTTP {response.status}），将自动重试"
        data = json.loads(response.read(8192))
        code = data.get("errcode") if isinstance(data, dict) else None
        if type(code) is int and code != 0:
            return "pending", f"钉钉返回错误码 {code}，将自动重试"
        if response.status == 200 and type(code) is int and code == 0:
            return "sent", None
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return "unknown", UNKNOWN


def deliver_pending(store, config_path):
    db = store.db
    with store.transaction():
        settings = _settings(db)
        if settings is None:
            return
        started = time.time()
        expired = db.execute("UPDATE dingtalk_posts SET state='unknown' WHERE state='sending' AND started<?",
                             (started - 120,))
        if expired.rowcount:
            db.execute("UPDATE dingtalk_settings SET last_error=?", (UNKNOWN,))
        if (not settings["enabled"] or settings["next_attempt"] > started
                or db.execute("SELECT 1 FROM dingtalk_posts WHERE state='sending'").fetchone()):
            return
        rows = db.execute("SELECT * FROM dingtalk_posts WHERE state='pending' ORDER BY rowid LIMIT 10").fetchall()
        if not rows:
            return
        webhook, secret = _credentials(_path(config_path))
        if not webhook or _destination(webhook) != settings["destination"]:
            return
        message = "采集机器人 · 新帖"
        for row in rows:
            item = _post_text(row)
            if item is None:
                db.execute("UPDATE dingtalk_posts SET state='cancelled' WHERE thread=?", (row["thread"],))
                continue
            if len((message + item).encode()) > 3900:
                break
            message += "\n\n" + item
            db.execute("UPDATE dingtalk_posts SET state='sending', started=? WHERE thread=?", (started, row["thread"]))
        if not db.execute("SELECT 1 FROM dingtalk_posts WHERE state='sending'").fetchone():
            return
        db.execute("UPDATE dingtalk_settings SET next_attempt=?", (started + 5,))

    state, error = _send(webhook, secret, message)
    with store.transaction():
        current = _settings(db)
        if state == "pending" and current["destination"] != settings["destination"]:
            state = "cancelled"
        db.execute("UPDATE dingtalk_posts SET state=? WHERE started=? AND state IN ('sending','unknown')",
                   (state, started))
        if state == "pending" and current["scope"] != "all":
            db.execute("UPDATE dingtalk_posts SET state='cancelled' WHERE state='pending' AND platform<>?",
                       (current["scope"],))
        failures = min(settings["failures"] + 1, 7) if state == "pending" else 0
        delay = min(3600, 30 * 2 ** failures) if failures else 5
        db.execute("""UPDATE dingtalk_settings SET failures=?, next_attempt=?, last_error=?,
                      last_sent_at=coalesce(?,last_sent_at) WHERE destination=?""",
                   (failures, time.time() + delay, error, now() if state == "sent" else None, settings["destination"]))


def run(config_path, closed):
    """Keep network traffic off the collection scheduler and SQLite write lock."""
    while not closed.is_set():
        try:
            if _path(config_path).exists():
                config = load_config(config_path)
                if not config.get("global_stop"):
                    store = Store(config["database"])
                    try:
                        deliver_pending(store, config_path)
                    finally:
                        store.close()
        except (OSError, ValueError, sqlite3.Error):
            # Storage/credential errors leave the durable queue for recovery.
            pass
        closed.wait(5)
