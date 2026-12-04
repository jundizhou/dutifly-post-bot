"""Executable synthetic acceptance scenario. Never accesses a real platform."""
from __future__ import annotations

import json
from pathlib import Path
from .engine import Controller
from .policy import now


def source(record_id="root-1", *, thread_id="thread-1", parent_id="", author_id="engineer-1", text="Prometheus on-call: is database connection pool wait different from query time?"):
    stamp = now()
    return {"id": record_id, "thread_id": thread_id, "parent_id": parent_id,
            "author_id": author_id, "url": f"https://fixture.invalid/{thread_id}/{record_id}",
            "text": text, "created_at": stamp, "updated_at": stamp, "is_own": False}


def create_fixture(directory: str | Path) -> Path:
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "config.toml"
    if path.exists():
        raise ValueError(f"fixture directory already contains config.toml: {root}")
    (root / "sources.json").write_text(json.dumps({"sources": [source()], "threads": {}}, indent=2))
    claims = {"brand": "Dutifly", "identities": [{"id": "demo-team", "text": "I work on Dutifly. This is a synthetic fixture identity, not a verified real-world claim.",
                "relationship": "team_member", "status": "verified", "evidence": "synthetic local fixture only", "valid_until": "2099-01-01T00:00:00Z", "channels": ["demo"]}],
              "claims": [], "resources": [{"id": "demo-resource", "title": "Synthetic requested resource", "url": "https://fixture.invalid/requested-resource", "status": "verified", "evidence": "synthetic local fixture only", "valid_until": "2099-01-01T00:00:00Z", "channels": ["demo"]}]}
    (root / "claims.json").write_text(json.dumps(claims, indent=2))
    path.write_text('''version = 1
database = "state/ops.sqlite3"
claims_path = "claims.json"
global_stop = false
[generator]
kind = "fixture"
codex_path = "/usr/local/bin/codex-real"
timeout_seconds = 45
estimated_cost_usd = 0.02
[limits]
first_replies_per_day = 3
followups_per_thread_per_day = 2
replies_per_thread = 6
model_calls_per_day = 20
model_budget_usd_per_day = 2.0
contact_cooldown_hours = 168
[[channels]]
id = "demo"
platform = "mock"
account_id = "fixture-bot"
community = "synthetic-sre"
mode = "enabled"
allowed_actions = ["read", "approved_community_reply", "inbound_reply", "share_requested_resource"]
topic_keywords = ["pool", "on-call", "prometheus"]
fixture_path = "sources.json"
outbox_path = "outbox.jsonl"
[channels.authorization]
status = "verified"
evidence = "Synthetic local fixture authorization, never a live authorization"
authorized_by = "local-demo"
valid_until = "2099-01-01T00:00:00Z"
[channels.policy]
status = "verified"
evidence = "Synthetic local fixture policy"
valid_until = "2099-01-01T00:00:00Z"
''')
    return path


def append_inbound(directory, text, record_id, *, author_id="engineer-1"):
    root = Path(directory)
    fixture = json.loads((root / "sources.json").read_text())
    outbox = [json.loads(line) for line in (root / "outbox.jsonl").read_text().splitlines() if line.strip()]
    parent = outbox[-1]["record"]["id"]
    fixture.setdefault("threads", {}).setdefault("thread-1", []).append(source(record_id, parent_id=parent, author_id=author_id, text=text))
    (root / "sources.json").write_text(json.dumps(fixture, indent=2))


def simulate_operator_post(config, action_id):
    """Synthetic stand-in for the operator posting a draft by hand, then pasting its link."""
    from .drafts import mark_reply_posted
    from .storage import Store
    store = Store(config["database"])
    try:
        action = store.db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        thread_id = store.db.execute("SELECT thread_id FROM conversations WHERE id=?", (action["conversation_id"],)).fetchone()[0]
    finally:
        store.close()
    channel = next(c for c in config["channels"] if c["id"] == action["channel_id"])
    record = source(f"posted-{action_id}", thread_id=thread_id, parent_id=action["parent_id"], author_id=channel["account_id"], text=action["body"])
    with open(channel["outbox_path"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"record": record}) + "\n")
    return mark_reply_posted(config, action_id, f"mock://reply/{record['id']}")


def _latest_draft(controller):
    row = controller.store.db.execute("SELECT id,body FROM actions WHERE status='draft' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "expected a draft"
    return row


def run_demo(directory):
    path = create_fixture(directory)
    outbox = Path(directory) / "outbox.jsonl"
    results = []
    controller = Controller(path)
    try:
        assert controller.cycle()["actions"] == {"draft": 1}
        assert not outbox.exists()
        draft = _latest_draft(controller)
        assert "Dutifly" not in draft["body"] and "http" not in draft["body"] and "automated" not in draft["body"]
        results.append({"check": "technical_first_draft_not_sent", "passed": True})
        assert controller.cycle()["actions"] == {"draft": 1}
        results.append({"check": "open_draft_blocks_another", "passed": True})
        simulate_operator_post(controller.config, draft["id"])
        assert controller.cycle()["actions"] == {"confirmed": 1}
        results.append({"check": "operator_publish_recorded_no_followup", "passed": True})
        controller.close()
        controller = Controller(path)
        assert controller.cycle()["actions"] == {"confirmed": 1}
        results.append({"check": "restart_no_duplicate", "passed": True})
        append_inbound(directory, "Our trace has separate pool wait and query spans. How should I compare them?", "inbound-tech")
        assert controller.cycle()["actions"] == {"confirmed": 1, "draft": 1}
        simulate_operator_post(controller.config, _latest_draft(controller)["id"])
        results.append({"check": "new_inbound_technical_followup_draft", "passed": True})
        append_inbound(directory, "What tool are you working on? Could you share a link?", "inbound-resource")
        assert controller.cycle()["actions"] == {"confirmed": 2, "draft": 1}
        draft = _latest_draft(controller)
        assert "I work on Dutifly" in draft["body"] and "https://fixture.invalid/requested-resource" in draft["body"]
        simulate_operator_post(controller.config, draft["id"])
        results.append({"check": "requested_resource_draft_discloses_identity", "passed": True})
        append_inbound(directory, "No thanks. Stop pitching and do not reply.", "inbound-stop")
        stop = controller.cycle()
        assert stop["participants_stopped"] == 1 and stop["actions"] == {"confirmed": 3}
        assert controller.cycle()["actions"] == {"confirmed": 3}
        results.append({"check": "rejection_stops_participant", "passed": True})
    finally:
        controller.close()
    # Independent cases avoid claiming that one stopped conversation tested every gate.
    for case, replacement, expected in (
        ("disabled", ('mode = "enabled"', 'mode = "disabled"'), "channel_disabled"),
        ("expired", ('evidence = "Synthetic local fixture policy"\nvalid_until = "2099-01-01T00:00:00Z"', 'evidence = "Synthetic local fixture policy"\nvalid_until = "2000-01-01T00:00:00Z"'), "policy_unverified_or_expired"),
        ("quota", ('first_replies_per_day = 3', 'first_replies_per_day = 0'), "first_reply_quota"),
        ("budget", ('model_calls_per_day = 20', 'model_calls_per_day = 0'), "model_call_quota"),
    ):
        case_path = create_fixture(Path(directory) / case)
        case_path.write_text(case_path.read_text().replace(*replacement))
        c = Controller(case_path)
        try:
            assert c.cycle()["actions"] == {}
            assert c.store.db.execute("SELECT 1 FROM events WHERE detail_json LIKE ?", (f'%"{expected}"%',)).fetchone()
            results.append({"check": case + "_gate", "passed": True})
        finally:
            c.close()
    case_path = create_fixture(Path(directory) / "discarded")
    c = Controller(case_path)
    try:
        from .drafts import discard_reply
        c.cycle()
        discard_reply(c.config, _latest_draft(c)["id"], "not useful")
        assert c.cycle()["actions"] == {"discarded": 1}
        assert c.store.counts()["conversations"] == {"closed": 1}
        results.append({"check": "discarded_draft_closes_thread", "passed": True})
    finally:
        c.close()
    result = {"status": "passed", "synthetic": True, "external_publications": 0, "directory": str(Path(directory).resolve()), "checks": results}
    (Path(directory) / "demo-result.json").write_text(json.dumps(result, indent=2))
    return result
