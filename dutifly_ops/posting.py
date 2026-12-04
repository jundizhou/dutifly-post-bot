"""Scheduled original self-post drafts. The operator publishes them by hand (see drafts.py)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from . import reddit_ops
from .generator import codex_candidate, GeneratorError
from .policy import channel_gate, now, render_candidate

POST_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {
    "action": {"type": "string", "enum": ["publish_post", "skip"]}, "title": {"type": "string"},
    "body": {"type": "string"}, "reason": {"type": "string"}}, "required": ["action", "title", "body", "reason"]}
OPEN = ("generating", "draft", "result_unknown")
RESERVED = OPEN + ("confirmed",)


def generate_post(task, settings):
    if settings["kind"] == "fixture":
        return {"action": "publish_post", "title": "A diagnostic checklist for " + task["topic"][:90],
                "body": "For " + task["topic"] + ", separate observations from hypotheses. Compare a baseline and incident window, record latency and saturation independently, and test one change at a time before assigning a cause. What observation would help distinguish the competing explanations?",
                "reason": "synthetic fixture only"}
    return codex_candidate(task, settings, schema=POST_SCHEMA, post=True)


def render_post(candidate, config, channel):
    if not isinstance(candidate, dict) or set(candidate) != {"action", "title", "body", "reason"} or any(not isinstance(v, str) for v in candidate.values()):
        return None, "post_schema"
    if candidate["action"] not in {"publish_post", "skip"}:
        return None, "post_schema"
    if candidate["action"] == "skip":
        return "", None
    title, body = candidate["title"].strip(), candidate["body"].strip()
    if not 10 <= len(title) <= 180 or any(ch in title for ch in "\r\n\x00") or not 80 <= len(body) <= 2300:
        return None, "post_length"
    # Reuse the technical-only wording contract for both title and body.
    reply = {"action": "reply_public", "technical_text": title + "\n\n" + body, "question": "", "identity_segment_id": None,
             "product_segment_ids": [], "resource_ids": [], "reason": candidate["reason"]}
    _, reason = render_candidate(reply, config, channel, {"text": ""}, True)
    if reason:
        return None, reason
    return (title, body), None


def gate(controller, channel):
    if channel.get("platform") != "reddit":
        return "original_posts_require_reddit"
    return channel_gate(controller.config, channel, "approved_community_post") or reddit_ops.ensure_fresh(controller.config, channel, controller.store) or reddit_ops.observation_gate(channel, controller.store, "approved_community_post")


def quota(controller, exclude=None):
    rows = controller.store.db.execute("SELECT id,status FROM post_actions WHERE created_at>=?", (now()[:10],))
    return sum(r["status"] in RESERVED and r["id"] != exclude for r in rows) >= controller.config["limits"]["posts_per_day"]


def cycle(controller, ttl):
    db = controller.store.db
    plans = db.execute("SELECT * FROM post_plans WHERE enabled=1 AND next_run_at<=? ORDER BY next_run_at,id LIMIT 20", (now(),)).fetchall()
    for plan in plans:
        controller.refresh()
        channel = next((c for c in controller.config["channels"] if c["id"] == plan["channel_id"]), None)
        if channel is None:
            continue
        reason = gate(controller, channel)
        if reason:
            controller._skip(reason, channel, operation="post")
            continue
        marks = ",".join("?" for _ in OPEN)
        if db.execute(f"SELECT 1 FROM post_actions WHERE account_id=? AND status IN ({marks})", (channel["account_id"], *OPEN)).fetchone() or quota(controller):
            continue
        topics = json.loads(plan["topics_json"])
        number = db.execute("SELECT COUNT(*) FROM post_actions WHERE plan_id=?", (plan["id"],)).fetchone()[0]
        topic = topics[number % len(topics)]
        # One durable row per scheduled slot; restarts never generate it twice.
        with controller.store.transaction():
            changed = db.execute("INSERT OR IGNORE INTO post_actions(plan_id,scheduled_for,channel_id,account_id,topic,contract_version,status,created_at) VALUES(?,?,?,?,?,?,'generating',?)",
                                 (plan["id"], plan["next_run_at"], channel["id"], channel["account_id"], topic, controller.config["_version"], now())).rowcount
            if not changed:
                continue
            next_run = (datetime.now(timezone.utc) + timedelta(hours=plan["interval_hours"])).isoformat()
            db.execute("UPDATE post_plans SET next_run_at=? WHERE id=? AND updated_at=?", (next_run, plan["id"], plan["updated_at"]))
        row = db.execute("SELECT * FROM post_actions WHERE plan_id=? AND scheduled_for=?", (plan["id"], plan["next_run_at"])).fetchone()
        reason = controller.store.reserve_model(controller.config)
        if reason:
            db.execute("UPDATE post_actions SET status='blocked',error=? WHERE id=?", (reason, row["id"]))
            continue
        controller.store.renew(ttl)
        task = {"topic": topic, "community_rules": reddit_ops.channel_state(controller.config, channel, controller.store)["community"].get("rules", []), "purpose": "non-promotional technical discussion"}
        try:
            candidate = generate_post(task, controller.config["generator"])
            rendered, reason = render_post(candidate, controller.config, channel)
        except (GeneratorError, OSError, ValueError):
            db.execute("UPDATE post_actions SET status='generation_failed',error='post_generation_failed' WHERE id=?", (row["id"],))
            continue
        if reason or rendered == "":
            db.execute("UPDATE post_actions SET status=?,error=? WHERE id=?", ("candidate_rejected" if reason else "skipped", reason or candidate["reason"][:500], row["id"]))
            continue
        title, body = rendered
        if db.execute("SELECT 1 FROM post_actions WHERE id!=? AND title=? AND body=? AND status IN ('draft','confirmed','result_unknown')", (row["id"], title, body)).fetchone():
            db.execute("UPDATE post_actions SET status='blocked',error='duplicate_post_content' WHERE id=?", (row["id"],))
            continue
        db.execute("UPDATE post_actions SET status='draft',title=?,body=?,candidate_json=? WHERE id=?", (title, body, json.dumps(candidate), row["id"]))
        controller.store.event("post_draft_created", {"post_action_id": row["id"], "plan_id": plan["id"]}, channel["id"])
