"""A scoped task bridge for the desktop Codex agent, not a browser implementation.

The local web app cannot summon the desktop Browser from codex exec. It exposes
WebMCP tasks which an active Codex desktop conversation can claim and fulfill.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import uuid
from urllib.parse import urlsplit

from .policy import now, future
from .research import prepare_previews

COMMUNITIES = ("r/devops", "r/sre", "r/sysadmin", "r/kubernetes")
DEFAULT_QUERY = "SRE DevOps AI tools incident investigation agents"


def create(store, query, kind="research"):
    if not isinstance(kind, str) or kind not in {"research", "community_scouting"}:
        raise ValueError("unsupported Codex browser task kind")
    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 240 or any(ord(c) < 32 for c in query):
        raise ValueError("query must contain 2-240 printable characters")
    identifier, stamp = uuid.uuid4().hex, now()
    with store.transaction():
        if store.db.execute("SELECT COUNT(*) FROM codex_browser_tasks WHERE status IN ('queued','running')").fetchone()[0] >= 50:
            raise ValueError("at most 50 unfinished Codex browser tasks")
        store.db.execute("INSERT INTO codex_browser_tasks(id,query,status,created_at,updated_at,kind) VALUES(?,?,'queued',?,?,?)", (identifier, query.strip(), stamp, stamp, kind))
        store.event("codex_browser_task_created", {"task_id": identifier, "kind": kind, "executor": "codex_desktop_browser", "auto_dispatch": False})
    return {"ok": True, "task_id": identifier, "status": "queued", "auto_dispatch": False}


def list_tasks(store):
    tasks = []
    for row in store.db.execute("SELECT * FROM codex_browser_tasks ORDER BY created_at DESC LIMIT 50"):
        item = dict(row)
        item.pop("claim_id", None)
        item.pop("payload_json", None)
        item["evidence"] = json.loads(item.pop("evidence_json"))
        scouting = item["kind"] == "community_scouting"
        item.update(executor="codex_desktop_browser", communities=[] if scouting else list(COMMUNITIES),
                    scope="read_only_community_scouting" if scouting else "read_only_research", lease_expired=item["status"] == "running" and not future(item["lease_until"]))
        if item["kind"] == "reply":
            from .codex_reply_tasks import view
            item.update(view(row))
        tasks.append(item)
    return tasks


def _row(store, identifier):
    if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
        raise ValueError("invalid task id")
    row = store.db.execute("SELECT * FROM codex_browser_tasks WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError("task not found")
    return row


def claim(store, identifier):
    with store.transaction():
        task = _row(store, identifier)
        if task["kind"] == "reply":
            raise ValueError("reply tasks require the separate reply tools")
        if task["status"] != "queued" and not (task["status"] == "running" and not future(task["lease_until"])):
            raise ValueError("task is not queued and has no expired lease")
        token = uuid.uuid4().hex
        lease = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
        store.db.execute("UPDATE codex_browser_tasks SET status='running',claim_id=?,lease_until=?,updated_at=? WHERE id=?", (token, lease, now(), identifier))
        store.event("codex_browser_task_claimed", {"task_id": identifier, "executor": "codex_desktop_browser"})
    scouting = task["kind"] == "community_scouting"
    return {"task_id": identifier, "kind": task["kind"], "claim_id": token, "query": task["query"], "communities": [] if scouting else list(COMMUNITIES),
            "scope": "read_only_community_scouting" if scouting else "read_only_research", "max_items": 20 if scouting else 10, "lease_until": lease,
            "browser_tool": "mcp__cua_repl", "required_result": "Record actually read public community rules and exact quotes. No permission grant, moderator contact or publishing." if scouting else "Observed titles/URLs/excerpts with exact reading scope; no publishing or credential access."}


def finish(store, identifier, body, *, blocked=False, scouting=False):
    with store.transaction():
        task = _row(store, identifier)
        if task["kind"] == "reply":
            raise ValueError("reply tasks require the separate reply tools")
        if task["status"] != "running" or body.get("claim_id") != task["claim_id"] or not future(task["lease_until"]):
            raise ValueError("task claim is invalid, expired or already completed")
        if blocked:
            code = body.get("error")
            if code not in {"login_required", "captcha_required", "access_denied", "browser_unavailable", "no_supported_browser", "other_read_failure"}:
                raise ValueError("unsupported browser block reason")
            store.db.execute("UPDATE codex_browser_tasks SET status='blocked',error=?,updated_at=? WHERE id=?", (code, now(), identifier))
            store.event("codex_browser_task_blocked", {"task_id": identifier, "error": code})
            return {"ok": True, "task_id": identifier, "status": "blocked", "saved": 0}
        if (task["kind"] == "community_scouting") != scouting:
            raise ValueError("completion does not match task kind")
        evidence = body.get("evidence")
        if not isinstance(evidence, dict) or set(evidence) != {"tool", "session", "observed_urls"} or evidence["tool"] != "mcp__cua_repl":
            raise ValueError("desktop browser tool evidence is required")
        if not isinstance(evidence["session"], str) or not 1 <= len(evidence["session"]) <= 150:
            raise ValueError("bounded session reference is required")
        urls = evidence["observed_urls"]
        if not isinstance(urls, list) or not 1 <= len(urls) <= 20:
            raise ValueError("provide observed browser URLs")
        for url in urls:
            if not isinstance(url, str) or len(url) > 3000:
                raise ValueError("invalid evidence URL")
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname not in {"www.reddit.com", "reddit.com", "old.reddit.com", "www.google.com", "google.com"} or parsed.username or parsed.password or parsed.port not in {None, 443}:
                raise ValueError("invalid evidence URL")
        if scouting:
            return _finish_scouting(store, identifier, body, evidence)
        items = body.get("items")
        if not isinstance(items, list) or len(items) > 10:
            raise ValueError("at most 10 research previews")
        prepared, stamp = prepare_previews({"items": items, "retrieved_at": now()}) if items else ([], now())
        if any(item["community"].lower() not in COMMUNITIES for item in prepared):
            raise ValueError("result outside task communities")
        if len({item["url"] for item in prepared}) != len(prepared):
            raise ValueError("duplicate research preview URL")
        for record in prepared:
            record.update(acquisition="codex_desktop_browser", collection_task_id=identifier,
                          executor="codex_desktop_browser", evidence_source="desktop_agent_report")
            store.db.execute("INSERT INTO research_items VALUES(?,?,?) ON CONFLICT(url) DO UPDATE SET record_json=excluded.record_json,captured_at=excluded.captured_at",
                             (record["url"], json.dumps(record, ensure_ascii=False), stamp))
        store.db.execute("UPDATE codex_browser_tasks SET status='completed',result_count=?,updated_at=?,evidence_json=? WHERE id=?", (len(prepared), stamp, json.dumps(evidence), identifier))
        store.event("codex_browser_task_completed", {"task_id": identifier, "saved": len(prepared), "executor": "codex_desktop_browser", "external_publications": 0})
    return {"ok": True, "task_id": identifier, "status": "completed", "saved": len(prepared), "external_publications": 0}


def _finish_scouting(store, identifier, body, evidence):
    reviews = body.get("reviews")
    if not isinstance(reviews, list) or not 1 <= len(reviews) <= 20:
        raise ValueError("provide 1-20 community reviews")
    records, seen, stamp = [], set(), now()
    fields = {"community", "url", "decision", "rule_quotes", "reason_zh", "relevance_zh"}
    for review in reviews:
        if not isinstance(review, dict) or set(review) != fields:
            raise ValueError("invalid community review fields")
        community = review["community"]
        if not isinstance(community, str) or not re.fullmatch(r"r/[A-Za-z0-9_]{2,30}", community) or community.casefold() in seen:
            raise ValueError("invalid or duplicate review community")
        seen.add(community.casefold())
        url = review["url"]
        if not isinstance(url, str) or len(url) > 3000:
            raise ValueError("invalid community review URL")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {"www.reddit.com", "reddit.com", "old.reddit.com"} or parsed.username or parsed.password or parsed.port not in {None, 443} or parsed.path.rstrip("/").casefold() != "/" + community.casefold() or parsed.query or parsed.fragment:
            raise ValueError("review requires a matching public subreddit URL")
        if url not in evidence["observed_urls"]:
            raise ValueError("community review URL must have been observed")
        if not isinstance(review["decision"], str) or review["decision"] not in {"excluded", "needs_permission", "permission_evidence_found"}:
            raise ValueError("invalid community review decision")
        quotes = review["rule_quotes"]
        if not isinstance(quotes, list) or not 1 <= len(quotes) <= 10 or any(not isinstance(q, str) or not q.strip() or len(q) > 3000 or "\x00" in q for q in quotes):
            raise ValueError("provide actually observed rule quotes")
        for field, maximum in (("reason_zh", 2000), ("relevance_zh", 1000)):
            value = review[field]
            if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
                raise ValueError("invalid review " + field)
        records.append({**review, "retrieved_at": stamp, "collection_task_id": identifier,
                        "executor": "codex_desktop_browser", "evidence_source": "desktop_agent_report",
                        "permission_granted": False, "synthetic": False})
    for record in records:
        store.db.execute("INSERT INTO community_reviews VALUES(?,?,?) ON CONFLICT(community) DO UPDATE SET record_json=excluded.record_json,captured_at=excluded.captured_at",
                         (record["community"].casefold(), json.dumps(record, ensure_ascii=False), stamp))
    store.db.execute("UPDATE codex_browser_tasks SET status='completed',result_count=?,updated_at=?,evidence_json=? WHERE id=?", (len(records), stamp, json.dumps(evidence), identifier))
    store.event("codex_community_scouting_completed", {"task_id": identifier, "reviews": len(records), "permission_granted": False, "external_publications": 0})
    return {"ok": True, "task_id": identifier, "status": "completed", "saved": len(records), "permission_granted": False, "external_publications": 0}
