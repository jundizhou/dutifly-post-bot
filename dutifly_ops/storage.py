"""SQLite state, durable drafts, reservations, and a controller lease."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
import uuid
from contextlib import contextmanager
from .policy import now

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_policies (channel_id TEXT PRIMARY KEY, version TEXT NOT NULL, policy_json TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (channel_id TEXT NOT NULL, remote_id TEXT NOT NULL, thread_id TEXT NOT NULL, content_hash TEXT NOT NULL, record_json TEXT NOT NULL, captured_at TEXT NOT NULL, PRIMARY KEY(channel_id, remote_id));
CREATE TABLE IF NOT EXISTS participants (platform TEXT NOT NULL, participant_id TEXT NOT NULL, marketing_stop INTEGER NOT NULL DEFAULT 0, stop_reason TEXT, last_first_contact_at TEXT, PRIMARY KEY(platform,participant_id));
CREATE TABLE IF NOT EXISTS conversations (id INTEGER PRIMARY KEY, channel_id TEXT NOT NULL, thread_id TEXT NOT NULL, root_id TEXT NOT NULL, participant_id TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'discovered', last_inbound_id TEXT, last_outbound_id TEXT, turn_count INTEGER NOT NULL DEFAULT 0, closed_reason TEXT, UNIQUE(channel_id,thread_id));
CREATE TABLE IF NOT EXISTS claims (entry_id TEXT NOT NULL, entry_group TEXT NOT NULL, entry_json TEXT NOT NULL, PRIMARY KEY(entry_id,entry_group));
CREATE TABLE IF NOT EXISTS actions (id INTEGER PRIMARY KEY, conversation_id INTEGER NOT NULL REFERENCES conversations(id), channel_id TEXT NOT NULL, platform TEXT NOT NULL, account_id TEXT NOT NULL, participant_id TEXT NOT NULL, parent_id TEXT NOT NULL, inbound_id TEXT NOT NULL, is_first INTEGER NOT NULL, candidate_json TEXT NOT NULL, contract_version TEXT NOT NULL, context_hash TEXT NOT NULL, body TEXT NOT NULL, payload_hash TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL, remote_id TEXT, remote_url TEXT, error TEXT, created_at TEXT NOT NULL, submitted_at TEXT, confirmed_at TEXT, reconciled_at TEXT, UNIQUE(conversation_id,inbound_id));
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, channel_id TEXT, conversation_id INTEGER, detail_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS budgets (day TEXT PRIMARY KEY, model_calls INTEGER NOT NULL DEFAULT 0, reserved_usd REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS leases (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reddit_state (channel_id TEXT PRIMARY KEY, snapshot_json TEXT NOT NULL, confirmed_rules_hash TEXT, confirmed_at TEXT, cooldown_until TEXT);
CREATE TABLE IF NOT EXISTS reddit_connections (credential_name TEXT PRIMARY KEY, binding_digest TEXT NOT NULL, username TEXT NOT NULL, scopes_json TEXT NOT NULL, connected_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS actions_day ON actions(created_at,status);
CREATE TABLE IF NOT EXISTS post_plans (id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, topics_json TEXT NOT NULL, interval_hours REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, next_run_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS research_items (url TEXT PRIMARY KEY, record_json TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS codex_browser_tasks (id TEXT PRIMARY KEY, query TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, claim_id TEXT, lease_until TEXT, result_count INTEGER NOT NULL DEFAULT 0, error TEXT, evidence_json TEXT NOT NULL DEFAULT '{}', kind TEXT NOT NULL DEFAULT 'research', payload_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS community_reviews (community TEXT PRIMARY KEY, record_json TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection_robot_config (id INTEGER PRIMARY KEY CHECK(id=1), record_json TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection_robot_tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, claim_id TEXT, lease_until TEXT, result_count INTEGER NOT NULL DEFAULT 0, error TEXT, evidence_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS collection_robot_posts (url TEXT PRIMARY KEY, community TEXT NOT NULL, record_json TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS post_actions (id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, channel_id TEXT NOT NULL, account_id TEXT NOT NULL, topic TEXT NOT NULL, title TEXT, body TEXT, candidate_json TEXT, contract_version TEXT NOT NULL, status TEXT NOT NULL, error TEXT, remote_id TEXT, remote_url TEXT, created_at TEXT NOT NULL, submitted_at TEXT, confirmed_at TEXT, UNIQUE(plan_id,scheduled_for));
"""


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(conversations)")}
        for column in ("pending_inbound_id", "pending_fact_version"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE conversations ADD COLUMN {column} TEXT")
        task_columns = {row[1] for row in self.db.execute("PRAGMA table_info(codex_browser_tasks)")}
        if "kind" not in task_columns:
            self.db.execute("ALTER TABLE codex_browser_tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'research'")
        if "payload_json" not in task_columns:
            self.db.execute("ALTER TABLE codex_browser_tasks ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}'")
        self._migrate_collection_robots()
        self.owner = uuid.uuid4().hex

    def _migrate_collection_robots(self):
        # Serialize and recheck so concurrent console/worker startups cannot race.
        with self.transaction():
            self.db.execute("CREATE TABLE IF NOT EXISTS collection_robots (id TEXT PRIMARY KEY,record_json TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS collection_executor_state (id INTEGER PRIMARY KEY CHECK(id=1),record_json TEXT NOT NULL)")
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(collection_robot_tasks)")}
            if "robot_id" not in columns:
                self.db.execute("ALTER TABLE collection_robot_tasks ADD COLUMN robot_id TEXT NOT NULL DEFAULT 'default'")
            if "execution_json" not in columns:
                self.db.execute("ALTER TABLE collection_robot_tasks ADD COLUMN execution_json TEXT NOT NULL DEFAULT '{}'")
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(collection_robot_posts)")}
            if "robot_id" not in columns:
                self.db.execute("ALTER TABLE collection_robot_posts RENAME TO collection_robot_posts_legacy")
                self.db.execute("CREATE TABLE collection_robot_posts (url TEXT NOT NULL,community TEXT NOT NULL,record_json TEXT NOT NULL,captured_at TEXT NOT NULL,robot_id TEXT NOT NULL DEFAULT 'default',PRIMARY KEY(robot_id,url))")
                self.db.execute("INSERT INTO collection_robot_posts(url,community,record_json,captured_at) SELECT url,community,record_json,captured_at FROM collection_robot_posts_legacy")
                self.db.execute("DROP TABLE collection_robot_posts_legacy")
            self.db.execute("CREATE INDEX IF NOT EXISTS collection_task_robot_status ON collection_robot_tasks(robot_id,status,created_at)")

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def event(self, kind: str, detail: dict, channel_id=None, conversation_id=None):
        self.db.execute("INSERT INTO events(kind,channel_id,conversation_id,detail_json,created_at) VALUES(?,?,?,?,?)",
                        (kind, channel_id, conversation_id, json.dumps(detail, sort_keys=True), now()))

    def acquire(self, duration: float = 180) -> bool:
        with self.transaction():
            row = self.db.execute("SELECT * FROM leases WHERE name='controller'").fetchone()
            if row and row["expires_at"] > time.time():
                return False
            self.db.execute("INSERT OR REPLACE INTO leases VALUES('controller',?,?)", (self.owner, time.time() + duration))
            # Rows left by the removed auto-sender: never-submitted work becomes a draft for the
            # operator; a possibly-submitted row stays unknown until the operator checks it.
            self.db.execute("UPDATE actions SET status='draft' WHERE status IN ('queued','preflight')")
            self.db.execute("UPDATE post_actions SET status='draft' WHERE status='queued'")
            self.db.execute("UPDATE actions SET status='result_unknown',error='legacy_auto_submit_interrupted' WHERE status='submitting'")
            self.db.execute("UPDATE post_actions SET status='result_unknown',error='legacy_auto_submit_interrupted' WHERE status='submitting'")
            self.db.execute("UPDATE post_actions SET status='blocked',error='controller_interrupted_during_generation' WHERE status='generating'")
        return True

    def renew(self, duration=180):
        changed = self.db.execute("UPDATE leases SET expires_at=? WHERE name='controller' AND owner=? AND expires_at>?", (time.time() + duration, self.owner, time.time())).rowcount
        if not changed:
            raise RuntimeError("controller_lease_lost")

    def release(self):
        self.db.execute("DELETE FROM leases WHERE name='controller' AND owner=?", (self.owner,))

    def sync_authority(self, config):
        for c in config["channels"]:
            # References only; raw token values are never serialized.
            self.db.execute("INSERT OR REPLACE INTO channel_policies VALUES(?,?,?,?)", (c["id"], config["_version"], json.dumps(c), now()))
        self.db.execute("DELETE FROM claims")
        for group in ("identities", "claims", "resources"):
            for entry in config["_claims"].get(group, []):
                self.db.execute("INSERT INTO claims VALUES(?,?,?)", (entry["id"], group, json.dumps(entry)))

    def reserve_model(self, config) -> str | None:
        day = now()[:10]
        amount = float(config["generator"].get("estimated_cost_usd", 0.02)) if config["generator"]["kind"] == "codex" else 0.0
        with self.transaction():
            self.db.execute("INSERT OR IGNORE INTO budgets(day) VALUES(?)", (day,))
            budget = self.db.execute("SELECT * FROM budgets WHERE day=?", (day,)).fetchone()
            if budget["model_calls"] >= config["limits"]["model_calls_per_day"]:
                return "model_call_quota"
            if budget["reserved_usd"] + amount > config["limits"]["model_budget_usd_per_day"]:
                return "model_budget_exhausted"
            self.db.execute("UPDATE budgets SET model_calls=model_calls+1,reserved_usd=reserved_usd+? WHERE day=?", (amount, day))
            self.event("model_reserved", {"estimated_cost_usd": amount, "cost_is_estimate": True})
        return None

    def counts(self) -> dict:
        return {
            "actions": {row["status"]: row["n"] for row in self.db.execute("SELECT status,COUNT(*) AS n FROM actions GROUP BY status")},
            "conversations": {row["stage"]: row["n"] for row in self.db.execute("SELECT stage,COUNT(*) AS n FROM conversations GROUP BY stage")},
            "sources": self.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
            "participants_stopped": self.db.execute("SELECT COUNT(*) FROM participants WHERE marketing_stop=1").fetchone()[0],
            "budgets": [dict(r) for r in self.db.execute("SELECT * FROM budgets ORDER BY day DESC LIMIT 7")],
        }
