"""Persistent, explicitly synthetic mock workspace for the management console."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import uuid

from .demo import create_fixture, source
from .engine import Controller
from .policy import load_config, now
from .storage import Store

MARKER = ".dutifly-console-demo.json"


def _demo_config(config_path):
    path = Path(config_path).resolve()
    marker = path.parent / MARKER
    if not marker.is_file() or json.loads(marker.read_text()).get("synthetic") is not True:
        raise ValueError("workspace is not a synthetic console demo")
    config = load_config(path)
    if config["generator"]["kind"] != "fixture" or any(c["platform"] != "mock" for c in config["channels"]):
        raise ValueError("console demo requires only mock channels and fixture generation")
    paths = [config["database"], config["claims_path"], *(c[k] for c in config["channels"] for k in ("fixture_path", "outbox_path"))]
    if "runner_home" in config["generator"]:
        runner_home = Path(config["generator"]["runner_home"])
        if not runner_home.is_absolute():
            raise ValueError("console demo runner_home must be an absolute path inside its workspace")
        paths.append(runner_home)
    for value in paths:
        if not Path(value).resolve().is_relative_to(path.parent):
            raise ValueError("console demo data must remain inside its workspace")
    return config


def prepare_demo(workspace=None) -> Path:
    """Create once, then preserve all operator changes in this dedicated directory."""
    root = Path(workspace or Path.cwd() / "runtime" / "console-demo").resolve()
    if (root / MARKER).exists():
        _demo_config(root / "config.toml")
        return root / "config.toml"
    if root.exists() and any(root.iterdir()):
        raise ValueError("demo workspace must be empty or an existing marked console demo")
    path = create_fixture(root)
    runner_home = root / "codex-runner"
    runner_home.mkdir(mode=0o700)
    (runner_home / ".codex").mkdir(mode=0o700)
    path.write_text(path.read_text().replace("followups_per_thread_per_day = 2", "followups_per_thread_per_day = 4")
                    .replace('kind = "fixture"', 'kind = "fixture"\nauth_store = "file"\nrunner_home = ' + json.dumps(str(runner_home))))
    records = [
        source("synthetic-pool-root", thread_id="synthetic-pool-traces", author_id="synthetic-alex",
               text="[Synthetic SRE discussion] During an on-call incident, API latency rose with database pool wait while query execution stayed flat. Which trace evidence separates connection starvation from slow SQL?"),
        source("synthetic-capacity-root", thread_id="synthetic-pool-capacity", author_id="synthetic-morgan",
               text="[Synthetic SRE discussion] Prometheus shows pool occupancy near its limit after a deployment. We have connection-acquisition spans and query spans. How should we compare the incident window with a baseline?"),
        source("synthetic-triage-root", thread_id="synthetic-pool-triage", author_id="synthetic-sam",
               text="[Synthetic SRE discussion] Our on-call runbook combines pool wait and query duration into request latency. We want to keep observations separate from a database bottleneck hypothesis. What should the evidence table contain?"),
    ]
    for record in records:
        record["synthetic"] = True
    (root / "sources.json").write_text(json.dumps({"synthetic": True, "sources": records, "threads": {}}, indent=2))
    (root / MARKER).write_text(json.dumps({"synthetic": True, "version": 1, "created_at": now()}, indent=2))
    controller = Controller(path)
    try:
        controller.cycle()
        controller.store.event("synthetic_workspace_created", {"synthetic": True, "external_publications": 0})
        second = controller.store.db.execute("SELECT id FROM conversations WHERE thread_id='synthetic-pool-capacity'").fetchone()[0]
    finally:
        controller.close()
    add_demo_inbound(path, second, "resource")
    controller = Controller(path)
    try:
        controller.cycle()
        from .reddit_ops import inspect_channel
        inspect_channel(controller.config, controller.config["channels"][0], controller.store, synthetic=True)
    finally:
        controller.close()
    return path


def add_demo_inbound(config_path, conversation_id=None, kind="technical", text=None) -> dict:
    """Append a mock participant reply; only a subsequent engine cycle may answer."""
    config = _demo_config(config_path)
    if kind not in {"technical", "resource", "stop"}:
        raise ValueError("inbound kind must be technical, resource or stop")
    if text is not None and (not isinstance(text, str) or not text.strip() or len(text) > 6000):
        raise ValueError("inbound text must contain 1 to 6000 characters")
    store = Store(config["database"])
    try:
        if conversation_id is None:
            conversation = store.db.execute("SELECT * FROM conversations WHERE stage!='closed' ORDER BY id LIMIT 1").fetchone()
        else:
            conversation = store.db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if conversation is None:
            raise ValueError("demo conversation not found")
        if conversation["stage"] == "closed":
            raise ValueError("demo conversation is closed")
        channel = next((c for c in config["channels"] if c["id"] == conversation["channel_id"]), None)
        if channel is None:
            raise ValueError("demo conversation channel no longer exists")
        if not conversation["last_outbound_id"]:
            raise ValueError("run this conversation once before simulating an inbound reply")
        defaults = {
            "technical": "Our trace now separates pool acquisition and query execution. The incident has high acquisition time with unchanged query duration. How should we compare it against baseline evidence?",
            "resource": "What tool are you working on? Could you share the documentation link so we can review it?",
            "stop": "No thanks. Please stop and do not reply again.",
        }
        record = source("synthetic-inbound-" + uuid.uuid4().hex, thread_id=conversation["thread_id"],
                        parent_id=conversation["last_outbound_id"], author_id=conversation["participant_id"],
                        text="[Synthetic inbound] " + (text.strip() if text is not None else defaults[kind]))
        record["synthetic"] = True
        fixture_path = Path(channel["fixture_path"])
        fixture = json.loads(fixture_path.read_text())
        fixture.setdefault("threads", {}).setdefault(conversation["thread_id"], []).append(record)
        with tempfile.NamedTemporaryFile(mode="w", dir=fixture_path.parent, delete=False) as handle:
            json.dump(fixture, handle, indent=2)
            temporary = Path(handle.name)
        temporary.replace(fixture_path)
        store.event("synthetic_inbound_added", {"synthetic": True, "source_id": record["id"], "kind": kind}, channel["id"], conversation["id"])
        return {"synthetic": True, "conversation_id": conversation["id"], "source_id": record["id"],
                "thread_id": record["thread_id"], "kind": kind,
                "message": "Synthetic inbound saved. The next controller cycle will process it."}
    finally:
        store.close()
