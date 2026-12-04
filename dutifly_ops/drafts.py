"""Operator-published drafts. The controller never submits content to a platform.

The operator copies a draft, posts it by hand, then pastes the public URL here.
The URL is checked against the draft's channel and thread before it is recorded.
"""
from __future__ import annotations

import re
import urllib.parse

from .policy import now
from .storage import Store

OPEN_REPLY = ("draft", "result_unknown")
OPEN_POST = ("draft", "result_unknown")

_REDDIT_HOSTS = {"reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com"}
# /r/<sub>/comments/<post>[/<slug>[/<comment>]] and /r/<sub>/comments/<post>/comment/<comment>
_REDDIT_PATH = re.compile(r"/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)(?:/comment/([a-z0-9]+)|/[^/]*(?:/([a-z0-9]+))?)?/?")
_GITHUB_PATH = re.compile(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/discussions/(\d+)/?")


class DraftError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _reddit(channel, url, thread_id, *, post):
    parts = urllib.parse.urlsplit(url)
    match = _REDDIT_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.hostname not in _REDDIT_HOSTS or not match:
        raise DraftError("invalid_url", "paste the https://www.reddit.com/r/.../comments/... link of the published item")
    subreddit, post_id, comment_a, comment_b = match.groups()
    comment = comment_a or comment_b
    expected = channel.get("subreddit") or channel.get("community", "").removeprefix("r/")
    if expected and subreddit.casefold() != expected.casefold():
        raise DraftError("wrong_community", f"link is in r/{subreddit}, draft belongs to r/{expected}")
    if post:
        if comment:
            raise DraftError("invalid_url", "an original post link must not point to a comment")
        return "t3_" + post_id
    if thread_id and thread_id.removeprefix("t3_") != post_id:
        raise DraftError("wrong_thread", "link belongs to a different Reddit thread")
    if not comment:
        raise DraftError("invalid_url", "paste the permalink of your comment, not the thread")
    return "t1_" + comment


def _github(channel, url):
    parts = urllib.parse.urlsplit(url)
    match = _GITHUB_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.hostname != "github.com" or not match:
        raise DraftError("invalid_url", "paste the https://github.com/<owner>/<repo>/discussions/<n>#discussioncomment-<id> link")
    owner, repo, number = match.groups()
    if owner.casefold() != channel.get("owner", "").casefold() or repo.casefold() != channel.get("repo", "").casefold():
        raise DraftError("wrong_community", "link is outside the configured repository")
    numbers = channel.get("discussion_numbers")
    if numbers is not None and int(number) not in numbers:
        raise DraftError("wrong_thread", "link is outside the configured discussions")
    if not re.fullmatch(r"discussioncomment-\d+", parts.fragment):
        raise DraftError("invalid_url", "paste the link of your comment (it ends with #discussioncomment-<id>)")
    return parts.fragment


def _mock(url):
    match = re.fullmatch(r"mock://(?:reply|post)/([A-Za-z0-9_-]+)", url)
    if not match:
        raise DraftError("invalid_url", "synthetic channels accept mock://reply/<id> links only")
    return match[1]


def published_id(channel, url, thread_id="", *, post=False):
    """Validate an operator-pasted URL and return the platform ID it identifies."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2000 or any(ch in url for ch in "\r\n\x00 "):
        raise DraftError("invalid_url", "url must be a single link")
    url = url.strip()
    platform = channel["platform"]
    if platform == "mock":
        return _mock(url)
    if platform == "reddit":
        return _reddit(channel, url, thread_id, post=post)
    if platform == "github" and not post:
        return _github(channel, url)
    raise DraftError("unsupported_platform", f"manual publishing is not supported for {platform}")


def _open(store, table, identifier, statuses):
    row = store.db.execute(f"SELECT * FROM {table} WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise DraftError("not_found", "draft not found", 404)
    if table == "actions":
        from .codex_reply_tasks import busy
        if busy(store, identifier):
            raise DraftError("codex_task_active", "this draft is reserved by a Codex reply task; reconcile it there", 409)
    if row["status"] not in statuses:
        raise DraftError("draft_closed", f"draft is already {row['status']}", 409)
    return row


def _channel(config, channel_id):
    channel = next((c for c in config["channels"] if c["id"] == channel_id), None)
    if channel is None:
        raise DraftError("channel_removed", "the draft's channel no longer exists", 409)
    return channel


def mark_reply_posted(config, identifier, url):
    store = Store(config["database"])
    try:
        action = _open(store, "actions", identifier, OPEN_REPLY)
        conversation = store.db.execute("SELECT * FROM conversations WHERE id=?", (action["conversation_id"],)).fetchone()
        remote_id = published_id(_channel(config, action["channel_id"]), url, conversation["thread_id"])
        if store.db.execute("SELECT 1 FROM actions WHERE remote_id=? AND id!=?", (remote_id, identifier)).fetchone():
            raise DraftError("duplicate_url", "this link is already recorded for another draft", 409)
        with store.transaction():
            action = _open(store, "actions", identifier, OPEN_REPLY)
            store.db.execute("UPDATE actions SET status='confirmed',remote_id=?,remote_url=?,error=NULL,confirmed_at=? WHERE id=?",
                             (remote_id, url.strip(), now(), identifier))
            store.db.execute("UPDATE conversations SET stage=CASE WHEN stage='closed' THEN stage ELSE 'waiting_for_reply' END,last_outbound_id=?,turn_count=turn_count+1 WHERE id=?",
                             (remote_id, action["conversation_id"]))
            if action["is_first"]:
                store.db.execute("INSERT INTO participants(platform,participant_id,last_first_contact_at) VALUES(?,?,?) ON CONFLICT(platform,participant_id) DO UPDATE SET last_first_contact_at=excluded.last_first_contact_at",
                                 (action["platform"], action["participant_id"], now()))
            store.event("draft_posted_manually", {"action_id": identifier, "remote_id": remote_id}, action["channel_id"], action["conversation_id"])
        return {"ok": True, "action_id": identifier, "status": "confirmed", "remote_id": remote_id}
    finally:
        store.close()


def discard_reply(config, identifier, reason=""):
    store = Store(config["database"])
    try:
        action = _open(store, "actions", identifier, OPEN_REPLY)
        with store.transaction():
            action = _open(store, "actions", identifier, OPEN_REPLY)
            store.db.execute("UPDATE actions SET status='discarded',error=? WHERE id=?", (reason[:500] or "operator_discarded", identifier))
            # A discarded first reply ends the thread; a discarded follow-up waits for the next inbound.
            store.db.execute("UPDATE conversations SET stage=CASE WHEN stage='closed' THEN stage WHEN ?=1 THEN 'closed' ELSE 'waiting_for_reply' END,closed_reason=CASE WHEN ?=1 AND stage!='closed' THEN 'draft_discarded' ELSE closed_reason END WHERE id=?",
                             (action["is_first"], action["is_first"], action["conversation_id"]))
            store.event("draft_discarded", {"action_id": identifier, "reason": reason[:500]}, action["channel_id"], action["conversation_id"])
        return {"ok": True, "action_id": identifier, "status": "discarded"}
    finally:
        store.close()


def mark_post_posted(config, identifier, url):
    store = Store(config["database"])
    try:
        row = _open(store, "post_actions", identifier, OPEN_POST)
        remote_id = published_id(_channel(config, row["channel_id"]), url, post=True)
        if store.db.execute("SELECT 1 FROM post_actions WHERE remote_id=? AND id!=?", (remote_id, identifier)).fetchone():
            raise DraftError("duplicate_url", "this link is already recorded for another draft", 409)
        with store.transaction():
            store.db.execute("UPDATE post_actions SET status='confirmed',remote_id=?,remote_url=?,error=NULL,confirmed_at=? WHERE id=?",
                             (remote_id, url.strip(), now(), identifier))
            # A published root is an owned outbound message; only actual inbound replies trigger follow-ups.
            store.db.execute("INSERT OR IGNORE INTO conversations(channel_id,thread_id,root_id,participant_id,stage,last_outbound_id,turn_count) VALUES(?,?,?,?,'waiting_for_reply',?,1)",
                             (row["channel_id"], remote_id, remote_id, row["account_id"], remote_id))
            store.event("post_draft_posted_manually", {"post_action_id": identifier, "remote_id": remote_id}, row["channel_id"])
        return {"ok": True, "post_action_id": identifier, "status": "confirmed", "remote_id": remote_id}
    finally:
        store.close()


def discard_post(config, identifier, reason=""):
    store = Store(config["database"])
    try:
        row = _open(store, "post_actions", identifier, OPEN_POST)
        with store.transaction():
            store.db.execute("UPDATE post_actions SET status='discarded',error=? WHERE id=?", (reason[:500] or "operator_discarded", identifier))
            store.event("post_draft_discarded", {"post_action_id": identifier, "reason": reason[:500]}, row["channel_id"])
        return {"ok": True, "post_action_id": identifier, "status": "discarded"}
    finally:
        store.close()
