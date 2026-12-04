"""A single policy-bound controller owns discovery and draft generation.

It never submits content to a platform: the operator publishes drafts by hand (see drafts.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from . import adapters, reddit_ops
from .generator import GeneratorError, generate, task_snapshot
from .policy import channel_gate, digest, intent, load_config, now, render_candidate
from .storage import Store

PENDING = ("draft", "result_unknown")
RESERVED = ("draft", "result_unknown", "confirmed")


class Controller:
    def __init__(self, config_path):
        self.config_path = str(config_path)
        self.config = load_config(config_path)
        self.store = Store(self.config["database"])

    def close(self):
        self.store.close()
        from .reddit_browser import close_all
        close_all()

    def refresh(self):
        fresh = load_config(self.config_path)
        if fresh["database"] != self.config["database"]:
            raise ValueError("database path changed; restart controller")
        self.config = fresh
        self.store.sync_authority(fresh)

    def quota_gate(self, channel, conversation, participant, first):
        db = self.store.db
        limits = self.config["limits"]
        stopped = db.execute("SELECT marketing_stop FROM participants WHERE platform=? AND participant_id=?", (channel["platform"], participant)).fetchone()
        if stopped and stopped[0]:
            return "participant_stop"
        day = now()[:10]
        marks = ",".join("?" for _ in RESERVED)
        if first:
            count = db.execute(f"SELECT COUNT(*) FROM actions WHERE is_first=1 AND created_at>=? AND status IN ({marks})", (day, *RESERVED)).fetchone()[0]
            if count >= limits["first_replies_per_day"]:
                return "first_reply_quota"
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=limits["contact_cooldown_hours"])).isoformat()
            known = db.execute(f"SELECT 1 FROM actions WHERE platform=? AND participant_id=? AND is_first=1 AND created_at>=? AND status IN ({marks}) LIMIT 1", (channel["platform"], participant, cutoff, *RESERVED)).fetchone()
            if known:
                return "participant_cooldown"
        else:
            count = db.execute(f"SELECT COUNT(*) FROM actions WHERE conversation_id=? AND is_first=0 AND created_at>=? AND status IN ({marks})", (conversation["id"], day, *RESERVED)).fetchone()[0]
            if count >= limits["followups_per_thread_per_day"]:
                return "followup_quota"
        count = db.execute(f"SELECT COUNT(*) FROM actions WHERE conversation_id=? AND status IN ({marks})", (conversation["id"], *RESERVED)).fetchone()[0]
        if count >= limits["replies_per_thread"]:
            return "thread_reply_quota"
        return None

    def archive(self, channel, records):
        for source in records:
            self.store.db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?)", (channel["id"], source["id"], source["thread_id"], digest(source), json.dumps(source), now()))

    def _skip(self, reason, channel, conversation=None, **detail):
        self.store.event("skipped", {"reason": reason, **detail}, channel["id"], conversation["id"] if conversation else None)

    def _stop(self, channel, conversation, source, *, close_conversation=True):
        db = self.store.db
        already_stopped = db.execute("SELECT marketing_stop FROM participants WHERE platform=? AND participant_id=?", (channel["platform"], source["author_id"])).fetchone()
        db.execute("INSERT INTO participants(platform,participant_id,marketing_stop,stop_reason) VALUES(?,?,1,?) ON CONFLICT(platform,participant_id) DO UPDATE SET marketing_stop=1,stop_reason=excluded.stop_reason", (channel["platform"], source["author_id"], "explicit_rejection"))
        if close_conversation:
            db.execute("UPDATE conversations SET stage='closed',closed_reason='participant_stop',last_inbound_id=?,pending_inbound_id=NULL,pending_fact_version=NULL WHERE id=?", (source["id"], conversation["id"]))
        if not already_stopped or not already_stopped[0]:
            self.store.event("participant_stopped", {"participant_id": source["author_id"], "source_id": source["id"]}, channel["id"], conversation["id"])

    def cycle(self):
        self.refresh()
        gen_timeout = max(1, min(float(self.config["generator"].get("timeout_seconds", 45)), 60))
        ttl = max(300, gen_timeout + max((float(c.get("timeout_seconds", 20)) * int(c.get("max_pages", 10)) * 3 for c in self.config["channels"]), default=0) + 60)
        if not self.store.acquire(ttl):
            return {"status": "lease_busy", **self.store.counts()}
        try:
            for channel in self.config["channels"]:
                self.store.renew(ttl)
                reason = channel_gate(self.config, channel, "read")
                if reason:
                    self._skip(reason, channel)
                    continue
                if channel["platform"] == "reddit":
                    reason = reddit_ops.ensure_fresh(self.config, channel, self.store)
                    if reason:
                        self._skip(reason, channel)
                        continue
                try:
                    records = adapters.load_sources(channel)
                    self.archive(channel, records)
                    for source in records:
                        if not source["is_own"] and not source["parent_id"]:
                            self.store.db.execute("INSERT OR IGNORE INTO conversations(channel_id,thread_id,root_id,participant_id) VALUES(?,?,?,?)", (channel["id"], source["thread_id"], source["id"], source["author_id"]))
                    conversations = self.store.db.execute("SELECT * FROM conversations WHERE channel_id=? AND stage!='closed' ORDER BY id", (channel["id"],)).fetchall()
                    for conversation in conversations:
                        self.store.renew(ttl)
                        self.process(channel, conversation, ttl)
                except adapters.AdapterError as exc:
                    if channel["platform"] == "reddit":
                        reddit_ops.record_read_error(channel, self.store, exc)
                    self.store.event("adapter_error", {"operation": "read", "kind": getattr(exc, "kind", "read_error"), "error": str(exc)[:500]}, channel["id"])
            from .posting import cycle
            cycle(self, ttl)
            return {"status": "ok", **self.store.counts()}
        finally:
            self.store.release()

    def process(self, channel, conversation, ttl):
        db = self.store.db
        context = adapters.fetch_thread(channel, conversation["thread_id"])
        self.archive(channel, context)
        first = conversation["turn_count"] == 0
        own_ids = {s["id"] for s in context if s["is_own"]}
        seen_index = next((i for i, s in enumerate(context) if s["id"] == conversation["last_inbound_id"]), -1)
        incoming = [s for i, s in enumerate(context) if i > seen_index and not s["is_own"]
                    and not s.get("is_bot", False) and s["author_id"] != channel["account_id"] and s["parent_id"] in own_ids]
        # Apply every addressed control event, including while delivery is unknown.
        stops = [s for s in incoming if intent(s["text"]) == "stop"]
        for stopped in stops:
            self._stop(channel, conversation, stopped, close_conversation=False)
        if db.execute(f"SELECT 1 FROM actions WHERE conversation_id=? AND status IN ({','.join('?' for _ in PENDING)})", (conversation["id"], *PENDING)).fetchone():
            self._skip("draft_awaiting_operator", channel, conversation)
            return
        facts_changed = (conversation["stage"] == "hold_fact_gap" and conversation["pending_inbound_id"]
                         and conversation["pending_fact_version"] != digest(self.config["_claims"]))
        if first:
            source = next((s for s in context if s["id"] == conversation["root_id"] and not s["is_own"]), None)
            if not source or (conversation["last_inbound_id"] == source["id"] and not facts_changed):
                return
            keywords = channel.get("topic_keywords", [])
            if not keywords or not any(str(k).casefold() in source["text"].casefold() for k in keywords):
                self._skip("topic_out_of_scope", channel, conversation)
                return
        else:
            candidates = [s for s in incoming if intent(s["text"]) != "stop" and not db.execute(
                "SELECT 1 FROM participants WHERE platform=? AND participant_id=? AND marketing_stop=1",
                (channel["platform"], s["author_id"])).fetchone()]
            if not candidates and facts_changed:
                pending = next((s for s in context if s["id"] == conversation["pending_inbound_id"]
                                and not s["is_own"] and s["parent_id"] in own_ids), None)
                if pending and intent(pending["text"]) != "stop" and not db.execute(
                        "SELECT 1 FROM participants WHERE platform=? AND participant_id=? AND marketing_stop=1",
                        (channel["platform"], pending["author_id"])).fetchone():
                    candidates = [pending]
            if not candidates:
                if stops:
                    db.execute("UPDATE conversations SET last_inbound_id=? WHERE id=?", (incoming[-1]["id"], conversation["id"]))
                    root_stop = next((s for s in reversed(stops) if s["author_id"] == conversation["participant_id"]), None)
                    if root_stop:
                        self._stop(channel, conversation, root_stop)
                self._skip("no_new_inbound", channel, conversation)
                return
            source = candidates[-1]
        if intent(source["text"]) == "stop":
            self._stop(channel, conversation, source)
            return
        action = "approved_community_reply" if first else "inbound_reply"
        reason = channel_gate(self.config, channel, action) or self.quota_gate(channel, conversation, source["author_id"], first)
        if not reason and channel["platform"] == "reddit":
            reason = reddit_ops.observation_gate(channel, self.store, action) or reddit_ops.thread_gate(context, source["id"])
        if reason:
            self._skip(reason, channel, conversation)
            return
        if not first and intent(source["text"]) == "resource":
            reason = channel_gate(self.config, channel, "share_requested_resource")
            if reason:
                self._skip(reason, channel, conversation)
                return
        reason = self.store.reserve_model(self.config)
        if reason:
            self._skip(reason, channel, conversation)
            return
        # Record the input before generation: polling/restart never invents another turn.
        if not db.execute("UPDATE conversations SET last_inbound_id=?,stage='candidate_generated' WHERE id=? AND stage!='closed'", (source["id"], conversation["id"])).rowcount:
            return
        self.store.event("inbound_received" if not first else "opportunity_selected", {"source_id": source["id"]}, channel["id"], conversation["id"])
        task = task_snapshot(self.config, channel, source, context, first)
        if channel["platform"] == "reddit":
            task["community_rules"] = reddit_ops.channel_state(self.config, channel, self.store)["community"].get("rules", [])
        self.store.renew(ttl)
        try:
            candidate = generate(task, self.config["generator"])
        except (GeneratorError, OSError, ValueError) as exc:
            db.execute("UPDATE conversations SET stage='generation_failed' WHERE id=? AND stage!='closed'", (conversation["id"],))
            self.store.event("generation_failed", {"error": str(exc)[:500]}, channel["id"], conversation["id"])
            return
        body, reason = render_candidate(candidate, self.config, channel, source, first)
        if reason:
            self.store.event("candidate_rejected", {"reason": reason}, channel["id"], conversation["id"])
            db.execute("UPDATE conversations SET stage='candidate_rejected' WHERE id=? AND stage!='closed'", (conversation["id"],))
            return
        if candidate["action"] in {"skip", "close", "escalate"}:
            stage = "hold_fact_gap" if candidate["action"] == "escalate" else "closed"
            db.execute("UPDATE conversations SET stage=?,closed_reason=?,pending_inbound_id=?,pending_fact_version=? WHERE id=? AND stage!='closed'",
                       (stage, candidate["reason"], source["id"] if stage == "hold_fact_gap" else None,
                        digest(self.config["_claims"]) if stage == "hold_fact_gap" else None, conversation["id"]))
            # Merged fact-gap event key prevents one notification per poll.
            self.store.event(stage, {"reason": candidate["reason"]}, channel["id"], conversation["id"])
            return
        payload_hash = digest(body)
        if db.execute(f"SELECT 1 FROM actions WHERE conversation_id=? AND payload_hash=? AND status IN ({','.join('?' for _ in RESERVED)})", (conversation["id"], payload_hash, *RESERVED)).fetchone():
            self._skip("duplicate_body_in_conversation", channel, conversation)
            return
        key = digest([channel["account_id"], channel["platform"], source["id"], source["id"], payload_hash])
        try:
            db.execute("""INSERT INTO actions(conversation_id,channel_id,platform,account_id,participant_id,parent_id,inbound_id,is_first,candidate_json,contract_version,context_hash,body,payload_hash,idempotency_key,status,created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'draft',?)""", (conversation["id"], channel["id"], channel["platform"], channel["account_id"], source["author_id"], source["id"], source["id"], int(first), json.dumps(candidate), self.config["_version"], digest(context), body, payload_hash, key, now()))
        except sqlite3.IntegrityError:
            self._skip("input_already_drafted", channel, conversation)
            return
        draft = db.execute("SELECT id FROM actions WHERE idempotency_key=?", (key,)).fetchone()
        db.execute("UPDATE conversations SET stage=CASE WHEN stage='closed' THEN stage ELSE 'draft_ready' END,pending_inbound_id=NULL,pending_fact_version=NULL,closed_reason=CASE WHEN stage='closed' THEN closed_reason ELSE NULL END WHERE id=?", (conversation["id"],))
        self.store.event("draft_created", {"action_id": draft["id"], "source_id": source["id"]}, channel["id"], conversation["id"])
