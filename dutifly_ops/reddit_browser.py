"""Read-only Reddit DOM operations using browser-use's local BrowserSession.

The LLM never receives a BrowserSession or credentials. Only the controller calls
these bounded reads. Nothing here fills forms or submits content.
No API fallback, stealth options, or challenge solving.
"""
from __future__ import annotations

import asyncio
from contextlib import redirect_stdout
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import quote, urlencode, urlsplit

from .adapters import AdapterError, _order, _utc, reddit_username
from .policy import ConfigError

ORIGIN = "https://old.reddit.com"
DOM = Path(__file__).with_name("static").joinpath("reddit-browser-dom.js").read_text()
_drivers = {}
READ_OPERATIONS = frozenset({"inspect", "sources", "thread"})


def validate_browser_channel(channel):
    try:
        parsed = urlsplit(channel.get("browser_cdp_url", ""))
        valid = (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
                 and parsed.port and 1024 <= parsed.port <= 65535 and not parsed.username
                 and not parsed.password and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ConfigError("browser_cdp_url must be a loopback HTTP endpoint with an explicit port")
    if not re.fullmatch(r"(?:u/)?[A-Za-z0-9_-]{1,100}", channel.get("account_id", "")):
        raise ConfigError("browser account_id must be a Reddit username")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,100}", channel.get("subreddit", "")):
        raise ConfigError("browser subreddit must be a single community")
    for field in ("post_ids", "keywords"):
        value = channel.get(field, [])
        if not isinstance(value, list) or len(value) > 100 or any(not isinstance(v, str) or not v.strip() for v in value):
            raise ConfigError("browser source selection must be bounded strings")
    if any(not re.fullmatch(r"(?:t3_)?[A-Za-z0-9]+", p) for p in channel.get("post_ids", [])):
        raise ConfigError("invalid browser post_ids")
    if "search_query" in channel and (not isinstance(channel["search_query"], str) or not channel["search_query"].strip() or len(channel["search_query"]) > 1000):
        raise ConfigError("invalid browser search_query")
    for key, default, maximum in (("max_pages", 5, 1000), ("page_size", 5, 100), ("timeout_seconds", 60, 120)):
        value = channel.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= maximum or (key != "timeout_seconds" and not isinstance(value, int)):
            raise ConfigError("invalid browser " + key)


def dependency_status():
    return {"installed": importlib.util.find_spec("browser_use") is not None, "required_version": "0.13.14"}


def open_browser(channel, config_path):
    """Explicit operator action: open a dedicated Chrome profile, no cookie copying."""
    validate_browser_channel(channel)
    executable = next((p for p in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser")) if p and Path(p).is_file()), None)
    if not executable:
        raise ConfigError("Chrome/Chromium is not installed; configure an existing local CDP browser")
    port = urlsplit(channel["browser_cdp_url"]).port
    # Never use the user's ordinary profile. CDP controls the entire dedicated profile.
    profile = Path(config_path).resolve().parent / f"browser-use-user-data-dir-{port}"
    profile.mkdir(mode=0o700, exist_ok=True)
    profile.chmod(0o700)
    # If CDP is already present, do not spawn a second process or close its tabs.
    import socket
    with socket.socket() as sock:
        sock.settimeout(0.5)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            return {"status": "already_listening", "external_publications": 0}
    subprocess.Popen([executable, "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={port}",
                      f"--user-data-dir={profile}", "--no-first-run", ORIGIN],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
    return {"status": "opened", "message": "Sign in manually in the dedicated browser, then inspect identity.", "external_publications": 0}


def _path(channel, url, *, listing=False):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in {"old.reddit.com", "www.reddit.com", "reddit.com"} or parsed.port not in {None, 443} or parsed.username or parsed.password:
        raise AdapterError("Browser left the permitted Reddit origin", kind="browser_wrong_origin")
    prefix = "/r/" + channel["subreddit"].lower() + "/"
    if not parsed.path.lower().startswith(prefix):
        raise AdapterError("Browser target is outside the configured community", kind="invalid_target")
    return ORIGIN + parsed.path + ("?" + parsed.query if parsed.query else "")


def thread_from_url(channel, url):
    canonical = _path(channel, url)
    match = re.match(r"/r/[^/]+/comments/([A-Za-z0-9]+)/", urlsplit(canonical).path, re.I)
    if not match:
        raise AdapterError("No post identifier in browser URL", kind="invalid_target")
    return "t3_" + match[1]


class BrowserReddit:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.runner = asyncio.Runner()
        self.session = self.page = None

    async def start(self):
        if self.session is not None:
            return
        os.environ["ANONYMIZED_TELEMETRY"] = "false"
        os.environ.setdefault("BROWSER_USE_LOGGING_LEVEL", "error")
        os.environ.setdefault("BROWSER_USE_SETUP_LOGGING", "false")
        logging.getLogger("browser_use").setLevel(logging.CRITICAL)
        try:
            from browser_use import BrowserSession
        except ImportError:
            raise AdapterError("Install the browser extra: pip install -e '.[browser]'", kind="browser_dependency_missing") from None
        self.session = BrowserSession(cdp_url=self.endpoint, keep_alive=True, allowed_domains=["old.reddit.com", "www.reddit.com", "reddit.com"],
                                      enable_default_extensions=False, disable_security=False, highlight_elements=False)
        await self.session.start()
        # Never claim or act in existing user tabs.
        self.page = await self.session.new_page()

    async def snapshot(self, channel, mode="status"):
        raw = await self.page.evaluate(DOM, mode, {"account": channel["account_id"]})
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            raise AdapterError("Unsupported browser document", kind="browser_dom_changed") from None
        if not isinstance(value, dict):
            raise AdapterError("Unsupported browser document", kind="browser_dom_changed")
        if value.get("ready"):
            _path(channel, value.get("url", ""))
            blocked = value.get("blocked")
            if blocked:
                raise AdapterError(blocked, kind=blocked, status_code=429 if blocked == "rate_limited" else None)
        return value

    async def navigate(self, channel, url, mode="status"):
        await self.page.goto(_path(channel, url))
        for _ in range(40):
            value = await self.snapshot(channel, mode)
            if value.get("ready") and value.get("url", "").split("?", 1)[0].rstrip("/") == url.split("?", 1)[0].rstrip("/"):
                return value
            await asyncio.sleep(0.1)
        raise AdapterError("Browser navigation did not settle", kind="browser_navigation_timeout")

    def thread_url(self, channel, fullname):
        if not re.fullmatch(r"t3_[A-Za-z0-9]+", fullname):
            raise AdapterError("Invalid browser thread identifier", kind="invalid_target")
        return f"{ORIGIN}/r/{channel['subreddit']}/comments/{fullname[3:]}/?sort=new&limit=500"

    async def thread(self, channel, thread_id):
        url = self.thread_url(channel, thread_id)
        value = await self.navigate(channel, url, "thread")
        for _ in range(channel.get("max_pages", 5)):
            if value.get("threadReady") and not value.get("more"):
                break
            elements = await self.page.get_elements_by_css_selector('.morechildren a, .deepthread a')
            if not elements:
                raise AdapterError("Browser comment history is incomplete", kind="partial_history")
            await elements[0].click()
            await asyncio.sleep(0.25)
            value = await self.snapshot(channel, "thread")
        if value.get("more") or not value.get("threadReady"):
            raise AdapterError("Browser comment history exceeds configured bound", kind="pagination_limit")
        records = value.get("records", [])
        if not records or not any(r.get("id") == thread_id for r in records):
            raise AdapterError("Configured Reddit thread was not found", kind="invalid_target")
        for record in records:
            if not re.fullmatch(r"t[13]_[A-Za-z0-9]+", record.get("id", "")) or record.get("thread_id") != thread_id or not isinstance(record.get("text"), str):
                raise AdapterError("Unsupported browser comment markup", kind="browser_dom_changed")
            record["created_at"] = record["updated_at"] = _utc(record.get("created_at")) if record.get("created_at") else None
            if not record["created_at"]:
                raise AdapterError("Comment timestamp unavailable", kind="browser_dom_changed")
            record["url"] = _path(channel, record["url"])
        return _order(records)

    async def inspect(self, channel):
        value = await self.navigate(channel, f"{ORIGIN}/r/{channel['subreddit']}/about/rules/", "inspect")
        if not value.get("communityReady"):
            raise AdapterError("Community rules UI unavailable", kind="browser_dom_changed")
        rules = value.get("rules", [])
        if not rules and not value.get("description"):
            raise AdapterError("Community rules could not be read", kind="browser_dom_changed")
        return {"account": {"username": value["username"], "created_at": None, "link_karma": None, "comment_karma": None,
                            "is_suspended": False, "status_source": "visible_browser_ui"},
                "community": {"name": channel["subreddit"], "url": f"{ORIGIN}/r/{channel['subreddit']}/", "rules_url": value["url"],
                              "subreddit_type": "public", "user_is_banned": False, "quarantine": False,
                              "description": value.get("description", ""), "status_source": "visible_browser_ui"}, "rules": rules}

    async def sources(self, channel):
        ids = ["t3_" + p.removeprefix("t3_") for p in channel.get("post_ids", [])]
        if not ids:
            query = channel.get("search_query") or " OR ".join('"' + k.replace('"', '') + '"' for k in channel.get("keywords", []))
            if not query:
                raise AdapterError("Configure a browser search or post_ids", kind="configuration")
            url = f"{ORIGIN}/r/{channel['subreddit']}/search/?" + urlencode({"q": query, "restrict_sr": "on", "sort": "new"})
            for _ in range(channel.get("max_pages", 5)):
                value = await self.navigate(channel, url, "links")
                if not value.get("listingReady"):
                    raise AdapterError("Search UI unavailable", kind="browser_dom_changed")
                for link in value.get("links", []):
                    ids.append(thread_from_url(channel, link))
                if not value.get("next") or len(set(ids)) >= channel.get("page_size", 5):
                    break
                url = _path(channel, value["next"])
        records = []
        for thread_id in list(dict.fromkeys(ids))[:channel.get("page_size", 5)]:
            records.extend(r for r in await self.thread(channel, thread_id) if r["id"] == thread_id)
        return _order(records)

    async def execute(self, channel, operation, kwargs):
        await self.start()
        return await getattr(self, operation)(channel, **kwargs)

    def close(self):
        async def cleanup():
            if self.page:
                await self.session.close_page(self.page)
            if self.session:
                await self.session.stop()
        try:
            self.runner.run(asyncio.wait_for(cleanup(), 10))
        finally:
            self.runner.close()


def call(channel, operation, **kwargs):
    if operation not in READ_OPERATIONS:
        raise AdapterError("Browser operation is not a read; publish drafts by hand", kind="configuration")
    validate_browser_channel(channel)
    driver = _drivers.setdefault(channel["browser_cdp_url"], None)
    if driver is None:
        driver = _drivers[channel["browser_cdp_url"]] = BrowserReddit(channel["browser_cdp_url"])
    try:
        # browser-use diagnostics never enter the CLI JSON protocol or public reports.
        with open(os.devnull, "w") as sink, redirect_stdout(sink):
            return driver.runner.run(asyncio.wait_for(driver.execute(channel, operation, kwargs), float(channel.get("timeout_seconds", 60))))
    except Exception as exc:
        error = exc if isinstance(exc, AdapterError) else AdapterError("Browser operation unavailable; inspect the dedicated browser", kind="browser_unavailable")
        raise error from None


def close_all():
    for driver in list(_drivers.values()):
        if driver:
            try:
                with open(os.devnull, "w") as sink, redirect_stdout(sink):
                    driver.close()
            except Exception:
                pass
    _drivers.clear()
