"""Local CLI: policy configuration, autonomous cycles, reports and a synthetic demo."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
import time
from .demo import create_fixture, run_demo, source
from .engine import Controller
from .generator import GeneratorError, codex_candidate, task_snapshot
from .policy import ConfigError, channel_gate, load_config, render_candidate


def parser():
    p = argparse.ArgumentParser(prog="dutifly-ops", description=__doc__)
    p.add_argument("--config", default="examples/config.toml", help="TOML configuration (paths resolve relative to this file)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="initialize SQLite state; never enables a channel")
    sub.add_parser("validate", help="check structure and print authority gates")
    run = sub.add_parser("run", help="perform one discovery and drafting cycle; never publishes")
    run.add_argument("--once", action="store_true", help="explicit single cycle (the default)")
    serve = sub.add_parser("serve", help="poll in a controller loop, reloading policy each cycle")
    serve.add_argument("--interval", type=float, default=60)
    serve.add_argument("--cycles", type=int, default=0, help="0 means continuous")
    sub.add_parser("status", help="print persisted counts")
    sub.add_parser("report", help="print counts, exceptions and evidence without publishing")
    demo = sub.add_parser("demo", help="run a complete synthetic draft-and-manual-publish scenario")
    demo.add_argument("--directory", help="new fixture directory, defaults to a fresh temporary directory")
    fixture = sub.add_parser("fixture-init", help="create an explicitly synthetic mock configuration")
    fixture.add_argument("--directory", required=True)
    smoke = sub.add_parser("codex-smoke", help="real CLI structured generation only, no publishing")
    smoke.add_argument("--output", help="write bounded smoke evidence JSON")
    smoke.add_argument("--timeout", type=float, help="smoke seconds, capped at 120; production generation is capped at 60")
    web = sub.add_parser("web", help="open the local management console; use --demo for synthetic mock data")
    web.add_argument("--host", default="127.0.0.1", help="listen address (loopback only)")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--demo", action="store_true", help="use a persistent synthetic workspace; never a live platform")
    web.add_argument("--workspace", help="dedicated demo directory, defaults to runtime/console-demo")
    inspect = sub.add_parser("reddit-inspect", help="read configured Reddit identity/community/rules; never publish")
    inspect.add_argument("--channel-id", required=True)
    browser = sub.add_parser("browser-open", help="open a dedicated local Chrome profile; sign in manually")
    browser.add_argument("--channel-id", required=True)
    research = sub.add_parser("research-import", help="save labeled research previews without creating reply opportunities")
    research.add_argument("--input", required=True, help="local JSON preview bundle")
    worker = sub.add_parser("robot-worker", help="desktop heartbeat: read-only collection/local draft tasks only")
    worker.add_argument("--url", default="http://127.0.0.1:8766", help="loopback console origin")
    worker.add_argument("operation", choices=("next", "complete", "block"))
    worker.add_argument("--input", help="completion/block JSON containing task_id and task claim")
    return p


def emit(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def main(argv=None):
    args = parser().parse_args(argv)
    controller = None
    try:
        if args.command == "demo":
            directory = args.directory or tempfile.mkdtemp(prefix="dutifly-ops-demo-")
            emit(run_demo(directory))
            return 0
        if args.command == "fixture-init":
            emit({"config": str(create_fixture(args.directory)), "synthetic": True})
            return 0
        if args.command == "web":
            from .console_demo import prepare_demo
            from .web import run_server
            if args.workspace and not args.demo:
                raise ConfigError("--workspace requires --demo; use global --config for a real configuration")
            path = prepare_demo(args.workspace) if args.demo else Path(args.config).resolve()
            run_server(path, host=args.host, port=args.port, demo=args.demo,
                       workspace=path.parent if args.demo else None)
            return 0
        config = load_config(args.config)
        if args.command == "robot-worker":
            from .robot_worker import run
            emit(run(args.config, args.url, args.operation, args.input))
            return 0
        if args.command == "research-import":
            from .research import import_previews
            emit(import_previews(args.config, args.input))
            return 0
        if args.command == "browser-open":
            from .reddit_browser import open_browser
            channel = next((c for c in config["channels"] if c["id"] == args.channel_id and c.get("transport") == "browser_use"), None)
            if channel is None:
                raise ConfigError("browser channel not found")
            emit(open_browser(channel, args.config))
            return 0
        if args.command == "reddit-inspect":
            from . import reddit_ops
            from .console_demo import MARKER, _demo_config
            from .storage import Store
            channel = next((c for c in config["channels"] if c["id"] == args.channel_id), None)
            if channel is None:
                raise ConfigError("inspection channel not found")
            synthetic = (Path(config["_base"]) / MARKER).exists()
            if synthetic:
                _demo_config(args.config)
            if channel["platform"] != ("mock" if synthetic else "reddit"):
                raise ConfigError("inspection requires a Reddit channel or a marked synthetic console demo")
            store = Store(config["database"])
            try:
                state = reddit_ops.inspect_channel(config, channel, store, synthetic)
                emit({"status": "ok" if state["inspection"]["status"] == "ok" else "blocked", "reddit": state, "external_publications": 0})
                return 0 if state["inspection"]["status"] == "ok" else 2
            finally:
                store.close()
        if args.command == "validate":
            emit({"valid": True, "version": config["_version"], "channels": [{"id": c["id"], "mode": c["mode"], "gates": {a: channel_gate(config, c, a) for a in ("read", "approved_community_reply", "inbound_reply", "share_requested_resource")}} for c in config["channels"]], "budget_basis": "estimated reservations, not a supplier billing guarantee"})
            return 0
        if args.command == "codex-smoke":
            channel = {"id": "smoke", "platform": "mock"}
            record = source()
            task = task_snapshot(config, channel, record, [record], True)
            settings = dict(config["generator"])
            if args.output:
                settings["_smoke_diagnostics"] = str(Path(args.output).resolve().with_suffix(""))
            if args.timeout:
                settings["timeout_seconds"] = args.timeout
            try:
                candidate = codex_candidate(task, settings, smoke=True)
                body, reason = render_candidate(candidate, config, channel, record, True)
                evidence = {"status": "passed" if reason is None else "candidate_rejected", "codex_path": settings.get("codex_path", "/usr/local/bin/codex-real"), "external_publications": 0, "production_isolation_verified": False, "candidate": candidate, "validation_error": reason, "body": body}
            except (GeneratorError, OSError) as exc:
                evidence = {"status": "blocked", "codex_path": settings.get("codex_path", "/usr/local/bin/codex-real"), "external_publications": 0, "production_isolation_verified": False, "error": str(exc)}
            if args.output:
                evidence["diagnostics_prefix"] = settings["_smoke_diagnostics"]
                Path(args.output).write_text(json.dumps(evidence, indent=2))
            emit(evidence)
            return 0 if evidence["status"] == "passed" else 2
        controller = Controller(args.config)
        if args.command == "init":
            controller.refresh()
            emit({"status": "initialized", "database": config["database"], **controller.store.counts()})
        elif args.command == "run":
            emit(controller.cycle())
        elif args.command == "serve":
            if args.interval < 0 or args.cycles < 0:
                raise ConfigError("interval and cycles must be nonnegative")
            count = 0
            while True:
                emit(controller.cycle())
                count += 1
                if args.cycles and count >= args.cycles:
                    break
                time.sleep(args.interval)
        elif args.command == "status":
            emit(controller.store.counts())
        elif args.command == "report":
            db = controller.store.db
            skipped = Counter(json.loads(r[0]).get("reason", "unknown") for r in db.execute("SELECT detail_json FROM events WHERE kind='skipped'"))
            exceptions = [dict(r) for r in db.execute("SELECT kind,channel_id,conversation_id,detail_json,created_at FROM events WHERE kind IN ('generation_failed','adapter_error','candidate_rejected','delivery_blocked','hold_fact_gap','participant_stopped') ORDER BY id DESC LIMIT 50")]
            unknown = [dict(r) for r in db.execute("SELECT id,channel_id,parent_id,error,submitted_at FROM actions WHERE status='result_unknown'")]
            emit({**controller.store.counts(), "skipped": dict(skipped), "exceptions": exceptions, "unknown_deliveries": unknown, "budget_basis": "estimated reservations, not actual supplier cost", "conversion_attribution": "not measured", "scope": "counts describe confirmed adapter results; mock confirmation is synthetic"})
        return 0
    except KeyboardInterrupt:
        return 130
    except (ConfigError, OSError, ValueError) as exc:
        emit({"status": "error", "error": str(exc)})
        return 2
    finally:
        if controller is not None:
            controller.close()
        else:
            from .reddit_browser import close_all
            close_all()
