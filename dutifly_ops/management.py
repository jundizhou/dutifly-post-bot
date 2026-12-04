"""Validated local console mutations and bounded views of durable controller state."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import tomllib

from . import __version__
from .credentials import CredentialVault, atomic_write, credential_name_allowed, path_lock
from .policy import ConfigError, channel_gate, load_config, now, reddit_inspection_gate
from .storage import Store

LIMITS = {"first_replies_per_day", "followups_per_thread_per_day", "replies_per_thread", "model_calls_per_day", "model_budget_usd_per_day", "contact_cooldown_hours", "posts_per_day"}
GENERATOR = {"kind", "timeout_seconds", "estimated_cost_usd", "runner_home", "auth_store"}
CHANNEL_FIELDS = {"id", "platform", "account_id", "community", "mode", "allowed_actions", "topic_keywords", "fixture_path", "outbox_path", "token_env", "client_id_env", "client_secret_env", "refresh_token_env", "owner", "repo", "discussion_numbers", "discover", "subreddit", "keywords", "search_query", "post_ids", "user_agent", "timeout_seconds", "max_pages", "page_size", "max_reply_chars", "authorization", "policy", "eligibility", "transport", "browser_cdp_url", "purpose"}
ACTIONS = {"read", "approved_community_reply", "inbound_reply", "share_requested_resource", "approved_community_post"}
STATUSES = {"unknown", "verified", "expired", "rejected"}
ELIGIBILITY = {"api_access_approved", "commercial_approved", "app_registered", "app_labeled", "dedicated_account", "community_approved", "browser_automation_approved"}
CAPS = {"sources": 200, "conversations": 200, "actions": 200, "events": 200, "activity_days": 30, "conversation_messages": 500}


class APIError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def require(condition, message):
    if not condition:
        raise APIError("validation_error", message)


def object_only(value, allowed, label):
    require(isinstance(value, dict), f"{label} must be an object")
    require(not set(value) - allowed, f"{label} contains unsupported fields")


def text(value, label, *, empty=False, maximum=10000):
    require(isinstance(value, str) and (empty or bool(value.strip())) and len(value) <= maximum and "\x00" not in value, f"{label} must be a valid string")


def number(value, label, minimum=0, maximum=1000000, integer=False):
    require(not isinstance(value, bool) and isinstance(value, (int, float)) and minimum <= value <= maximum and math.isfinite(value) and (not integer or isinstance(value, int)), f"{label} is outside the allowed range")


def strings(value, label):
    require(isinstance(value, list) and len(value) <= 500, f"{label} must be a bounded list")
    for item in value:
        text(item, label, maximum=1000)


def evidence(entry, label, *, authorization=False):
    allowed = {"status", "evidence", "valid_until"} | ({"authorized_by"} if authorization else set())
    object_only(entry, allowed, label)
    require(entry.get("status", "unknown") in STATUSES, f"{label}.status is invalid")
    text(entry.get("evidence", ""), label + ".evidence", empty=True)
    if "authorized_by" in entry:
        text(entry["authorized_by"], label + ".authorized_by", empty=True)
    if entry.get("valid_until"):
        try:
            stamp = datetime.fromisoformat(entry["valid_until"].replace("Z", "+00:00"))
            require(stamp.tzinfo is not None, f"{label}.valid_until needs a timezone")
        except (ValueError, TypeError, AttributeError):
            raise APIError("validation_error", f"{label}.valid_until must be an ISO timestamp with timezone") from None
    if entry.get("status") == "verified":
        require(bool(entry.get("evidence", "").strip()), f"{label} requires actual evidence")
        require(bool(entry.get("valid_until")), f"{label} requires valid_until")
        if authorization:
            require(bool(entry.get("authorized_by", "").strip()), f"{label} requires authorized_by")


def toml_document(document):
    """Serialize the controller's TOML data types without changing relative path values."""
    lines = []
    def key(value):
        return json.dumps(str(value), ensure_ascii=False)
    def scalar(value):
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return repr(value)
        if isinstance(value, list) and all(not isinstance(v, dict) for v in value):
            return "[" + ", ".join(scalar(v) for v in value) + "]"
        raise APIError("validation_error", "configuration contains an unsupported TOML value")
    def section(data, path=(), header=None):
        if header:
            lines.extend(["", header])
        for name, value in data.items():
            if not isinstance(value, dict) and not (isinstance(value, list) and value and isinstance(value[0], dict)):
                lines.append(f"{key(name)} = {scalar(value)}")
        for name, value in data.items():
            child = path + (name,)
            dotted = ".".join(key(p) for p in child)
            if isinstance(value, dict):
                section(value, child, f"[{dotted}]")
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                for item in value:
                    require(isinstance(item, dict), "mixed table arrays are unsupported")
                    section(item, child, f"[[{dotted}]]")
    section(document)
    return ("\n".join(lines).strip() + "\n").encode()


class Management:
    def __init__(self, config_path, *, demo=False, workspace=None, supervisor=None):
        self.config_path = Path(config_path).resolve()
        self.demo = bool(demo)
        self.workspace = str(Path(workspace).resolve() if workspace else self.config_path.parent)
        self.lock = path_lock(self.config_path)
        self.config = load_config(self.config_path)
        if self.demo:
            self._validate_demo_paths(self._raw())
        self.vault = CredentialVault(self.config_path, self.credential_references)
        if supervisor is None:
            from .supervisor import Supervisor
            supervisor = Supervisor(self.config_path, credential_provider=self.vault.environment)
        self.supervisor = supervisor
        if self.demo:
            require(all(c["platform"] == "mock" for c in self.config["channels"]), "demo may only use mock channels")
        store = Store(self.config["database"])
        store.close()
        from .reddit_oauth import RedditOAuth
        self.reddit_oauth = RedditOAuth(self)

    def credential_references(self):
        return [c[field] for c in load_config(self.config_path)["channels"] if c.get("transport") != "browser_use" for field in ("token_env", "client_id_env", "client_secret_env", "refresh_token_env") if c.get(field)]

    def reddit_app(self, identifier, body):
        """Developer app setup; refresh credentials are obtained by the callback."""
        object_only(body, {"app_type", "client_id", "client_secret"}, "Reddit app")
        require(not self.demo, "demo cannot connect a Reddit account")
        require(body.get("app_type") in {"installed", "web"}, "choose an installed or web Reddit app")
        for field in ("client_id", "client_secret"):
            if field in body:
                text(body[field], field, empty=True, maximum=4096)
                require(not any(c in body[field] for c in "\r\n"), "application credentials must be single-line")
        with self.lock, self.vault.lock:
            raw = self._raw()
            channel = next((c for c in raw["channels"] if c["id"] == identifier and c["platform"] == "reddit"), None)
            require(channel is not None, "Reddit channel not found")
            import hashlib
            prefix = "DUTIFLY_REDDIT_" + hashlib.sha256(identifier.encode()).hexdigest()[:12].upper()
            channel.setdefault("client_id_env", prefix + "_CLIENT_ID")
            channel.setdefault("refresh_token_env", prefix + "_REFRESH_TOKEN")
            if body["app_type"] == "web":
                channel.setdefault("client_secret_env", prefix + "_CLIENT_SECRET")
            else:
                channel.pop("client_secret_env", None)
            values = {**os.environ, **self.vault.environment()}
            require(bool(body.get("client_id", "").strip() or values.get(channel["client_id_env"])), "enter the Reddit application Client ID")
            if body["app_type"] == "web":
                require(bool(body.get("client_secret", "").strip() or values.get(channel["client_secret_env"])), "enter the web application's Client Secret")
            require(body["app_type"] == "web" or not body.get("client_secret", "").strip(), "installed apps do not use a Client Secret")
            old_config, old_vault = self.config_path.read_bytes(), self.vault._read()
            try:
                self._save_raw(raw)
                if body.get("client_id", "").strip():
                    self.vault.put(channel["client_id_env"], body["client_id"].strip())
                if body["app_type"] == "web" and body.get("client_secret", "").strip():
                    self.vault.put(channel["client_secret_env"], body["client_secret"].strip())
            except Exception:
                atomic_write(self.config_path, old_config)
                atomic_write(self.vault.path, json.dumps(old_vault).encode())
                raise APIError("storage_error", "Reddit application settings could not be saved", 500) from None
            return {"ok": True, "message": "Application saved. Connect the account on Reddit to authorize it."}

    def _reddit_credentials(self, channel):
        from .adapters import reddit_credential_binding, reddit_credential_fields
        values = {**os.environ, **self.vault.environment()}
        if channel.get("transport") == "browser_use":
            return bool(channel.get("browser_cdp_url")), reddit_credential_binding(channel, values)
        fields = [field for field in reddit_credential_fields(channel) if channel.get(field)]
        present = bool(fields) and all(values.get(channel[field]) for field in fields)
        return present, reddit_credential_binding(channel, values)

    def _load(self):
        self.config = load_config(self.config_path)
        return self.config

    def _raw(self):
        with self.config_path.open("rb") as stream:
            return tomllib.load(stream)

    def _demo_path(self, value, label):
        text(value, label, maximum=2048)
        resolved = (self.config_path.parent / value).resolve()
        require(resolved.is_relative_to(self.config_path.parent), f"{label} must remain inside the marked demo workspace")

    def _validate_demo_paths(self, raw):
        from .console_demo import MARKER
        marker = self.config_path.parent / MARKER
        try:
            marked = marker.is_file() and json.loads(marker.read_text()).get("synthetic") is True
        except (OSError, ValueError, AttributeError):
            marked = False
        require(marked, "demo requires an existing marked synthetic workspace")
        for field in ("database", "claims_path"):
            self._demo_path(raw.get(field), field)
        for channel in raw.get("channels", []):
            require(isinstance(channel, dict), "channel must be an object")
            for field in ("fixture_path", "outbox_path"):
                self._demo_path(channel.get(field), "channel." + field)
        generator = raw.get("generator", {})
        if "runner_home" in generator:
            self._demo_path(generator["runner_home"], "generator.runner_home")

    def _validate_channel(self, channel, *, activation=False):
        object_only(channel, CHANNEL_FIELDS, "channel")
        for field in ("id", "platform", "account_id", "community", "mode"):
            text(channel.get(field), "channel." + field, maximum=256)
        require(bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", channel["id"])), "channel.id contains invalid characters")
        platform = channel["platform"]
        require(channel.get("transport", "api") in {"api", "browser_use"}, "invalid transport")
        require(channel.get("purpose", "commercial") in {"personal", "commercial"}, "invalid purpose")
        browser = channel.get("transport") == "browser_use"
        if browser:
            require(platform == "reddit" and not self.demo, "browser transport requires a live Reddit workspace")
            from .reddit_browser import validate_browser_channel
            try:
                validate_browser_channel(channel)
            except ConfigError as exc:
                raise APIError("validation_error", str(exc)) from None
        require(platform in {"mock", "github", "reddit", "x", "linkedin", "hackernews", "hn"}, "unsupported platform")
        require(channel["mode"] in {"disabled", "observe_only", "enabled"}, "invalid channel mode")
        require(platform in {"mock", "github", "reddit"} or channel["mode"] == "disabled", "this platform must remain disabled")
        require(not self.demo or platform == "mock", "demo cannot configure an external platform")
        for field in ("allowed_actions", "topic_keywords", "keywords", "post_ids"):
            if field in channel:
                strings(channel[field], "channel." + field)
        require(not set(channel.get("allowed_actions", [])) - ACTIONS, "unknown allowed action")
        for field in ("fixture_path", "outbox_path", "token_env", "owner", "repo", "subreddit", "search_query", "user_agent"):
            if field in channel:
                text(channel[field], "channel." + field, maximum=2048)
        if "token_env" in channel:
            require(credential_name_allowed(channel["token_env"]), "token_env must name a platform TOKEN, API_KEY, or PAT; execution, routing and model-auth names are reserved")
        for field in ("client_id_env", "client_secret_env", "refresh_token_env"):
            if field in channel:
                require(platform == "reddit" and credential_name_allowed(channel[field]), field + " must reference a permitted Reddit credential")
        if any(field in channel for field in ("client_id_env", "client_secret_env", "refresh_token_env")):
            require(bool(channel.get("client_id_env")) and bool(channel.get("refresh_token_env")), "Reddit refresh credentials require client_id_env and refresh_token_env together")
        for field, maximum in (("timeout_seconds", 120), ("max_pages", 1000), ("page_size", 100), ("max_reply_chars", 10000)):
            if field in channel:
                number(channel[field], "channel." + field, 1, maximum, integer=field != "timeout_seconds")
        if "discussion_numbers" in channel:
            require(isinstance(channel["discussion_numbers"], list), "discussion_numbers must be a list")
            for item in channel["discussion_numbers"]:
                number(item, "discussion number", 1, 100000000, integer=True)
        if "discover" in channel:
            require(isinstance(channel["discover"], bool), "discover must be boolean")
        for group in ("authorization", "policy"):
            if group in channel:
                evidence(channel[group], "channel." + group, authorization=group == "authorization")
        if "eligibility" in channel:
            object_only(channel["eligibility"], ELIGIBILITY | {"evidence"}, "eligibility")
            for field, value in channel["eligibility"].items():
                if field == "evidence":
                    text(value, "eligibility.evidence", empty=True)
                else:
                    require(isinstance(value, bool), "eligibility flags must be boolean")
        if activation and channel["mode"] != "disabled":
            metadata_only = platform == "reddit" and channel["mode"] == "observe_only"
            for group in (("authorization",) if metadata_only else ("authorization", "policy")):
                evidence(channel.get(group, {}), group, authorization=group == "authorization")
                require(channel.get(group, {}).get("status") == "verified", "active channels require verified authorization and policy")
            gate_config = deepcopy(self._load())
            gate_config["global_stop"] = False
            # Evaluate the existing read authority gate; credential/send gates remain controller-owned.
            reason = reddit_inspection_gate(gate_config, channel) if metadata_only else channel_gate(gate_config, channel, "read")
            require(reason is None, "channel authority blocked: " + str(reason))
            if platform == "mock":
                require(bool(channel.get("fixture_path")) and bool(channel.get("outbox_path")), "mock channel paths are required")
            else:
                require(browser or bool(channel.get("token_env")) or (platform == "reddit" and bool(channel.get("refresh_token_env"))), "Bearer token_env or Reddit refresh credentials are required")
                if platform == "github":
                    require(all(isinstance(channel.get(k), str) and re.fullmatch(r"[A-Za-z0-9_.-]+", channel[k]) for k in ("owner", "repo")), "GitHub owner/repo are required")
                    require(bool(channel.get("discussion_numbers")) or channel.get("discover") is True, "set GitHub discussion_numbers or discover=true")
                else:
                    require(bool(re.fullmatch(r"[A-Za-z0-9_]+", channel.get("subreddit", ""))) and (browser or bool(channel.get("user_agent"))), "Reddit subreddit/user_agent are required")
                    require(bool(channel.get("post_ids") or channel.get("search_query") or channel.get("keywords")), "Reddit needs a source selection")

    def _validate_raw(self, raw):
        if self.demo:
            self._validate_demo_paths(raw)
        require(isinstance(raw.get("global_stop", False), bool), "global_stop must be boolean")
        require(isinstance(raw.get("channels"), list) and len(raw["channels"]) <= 100, "channels must be a bounded list")
        ids = set()
        for channel in raw["channels"]:
            self._validate_channel(channel)
            require(channel["id"] not in ids, "channel ids must be unique")
            ids.add(channel["id"])
        for field, value in raw.get("limits", {}).items():
            require(field in LIMITS, "unknown limit")
            number(value, "limits." + field, integer=field not in {"model_budget_usd_per_day", "contact_cooldown_hours"})
        gen = raw.get("generator", {})
        require(gen.get("kind", "fixture") in {"fixture", "codex"}, "generator.kind must be fixture or codex")
        require(not self.demo or gen.get("kind", "fixture") == "fixture", "demo requires fixture generator")
        if "timeout_seconds" in gen:
            number(gen["timeout_seconds"], "generator.timeout_seconds", 1, 120)
        if "estimated_cost_usd" in gen:
            number(gen["estimated_cost_usd"], "generator.estimated_cost_usd", 0, 100)
        if "runner_home" in gen:
            text(gen["runner_home"], "generator.runner_home", maximum=2048)
            require(Path(gen["runner_home"]).is_absolute() and Path(gen["runner_home"]).resolve() != Path.home().resolve(), "runner_home must be an absolute dedicated directory distinct from the controller home")
        if "auth_store" in gen:
            require(gen["auth_store"] == "file", "generator.auth_store must be file")

    def _save_raw(self, raw):
        self._validate_raw(raw)
        content = toml_document(raw)
        fd, filename = tempfile.mkstemp(prefix=".dutifly-config-", suffix=".toml", dir=self.config_path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
            load_config(filename)  # same directory retains the original relative path semantics
        except (ConfigError, ValueError, OSError) as exc:
            raise APIError("validation_error", "configuration could not be validated") from exc
        finally:
            Path(filename).unlink(missing_ok=True)
        atomic_write(self.config_path, content, backup=True)
        config = self._load()
        store = Store(config["database"])
        try:
            with store.transaction():
                store.sync_authority(config)
        finally:
            store.close()

    def channels(self, method, identifier, body):
        with self.lock:
            raw = self._raw()
            existing = next((c for c in raw["channels"] if c["id"] == identifier), None)
            if method != "POST" and existing is None:
                raise APIError("not_found", "channel not found", 404)
            if method == "DELETE":
                require(not body, "DELETE does not accept fields")
                raw["channels"].remove(existing)
            else:
                object_only(body, {"channel"}, "request")
                channel = deepcopy(body.get("channel"))
                require(isinstance(channel, dict), "channel must be an object")
                self._validate_channel(channel, activation=True)
                if method == "POST":
                    require(not any(c["id"] == channel.get("id") for c in raw["channels"]), "channel id already exists")
                    raw["channels"].append(channel)
                else:
                    require(channel.get("id") == identifier, "channel id cannot change")
                    raw["channels"][raw["channels"].index(existing)] = channel
            self._save_raw(raw)
        return {"ok": True}

    def knowledge(self, body):
        object_only(body, {"knowledge"}, "request")
        knowledge = deepcopy(body.get("knowledge"))
        object_only(knowledge, {"brand", "identities", "claims", "resources"}, "knowledge")
        text(knowledge.get("brand"), "brand", maximum=200)
        with self.lock:
            config = self._load()
            channel_ids = {c["id"] for c in config["channels"]}
            for group in ("identities", "claims", "resources"):
                entries = knowledge.get(group, [])
                require(isinstance(entries, list) and len(entries) <= 500, f"{group} must be a bounded list")
                found = set()
                for entry in entries:
                    allowed = {"id", "status", "evidence", "valid_until", "channels", "text"}
                    allowed |= {"relationship"} if group == "identities" else {"title", "url"} if group == "resources" else set()
                    object_only(entry, allowed, group + " entry")
                    text(entry.get("id"), "entry.id", maximum=128)
                    require(entry["id"] not in found, "duplicate entry id")
                    found.add(entry["id"])
                    evidence({k: entry[k] for k in ("status", "evidence", "valid_until") if k in entry}, group)
                    strings(entry.get("channels", []), "entry.channels")
                    require(not set(entry.get("channels", [])) - channel_ids, "entry references unknown channels")
                    if group == "resources":
                        text(entry.get("title"), "resource.title", maximum=300)
                        require(isinstance(entry.get("url"), str) and bool(re.fullmatch(r"https://[^\s]+", entry["url"])) and len(entry["url"]) <= 2048, "resource.url must use https")
                    else:
                        text(entry.get("text"), "entry.text", maximum=5000)
                    if group == "identities":
                        require(entry.get("relationship") in {"operator", "team_member"}, "invalid identity relationship")
                knowledge[group] = entries
            atomic_write(config["claims_path"], (json.dumps(knowledge, ensure_ascii=False, indent=2) + "\n").encode(), backup=True)
            config = self._load()
            store = Store(config["database"])
            try:
                with store.transaction():
                    store.sync_authority(config)
                    store.event("knowledge_updated", {"source": "manual"})
            finally:
                store.close()
        return {"ok": True}

    def settings(self, body):
        object_only(body, {"limits", "generator", "global_stop"}, "settings")
        require(bool(body), "settings update is empty")
        with self.lock:
            raw = self._raw()
            for group, fields in (("limits", LIMITS), ("generator", GENERATOR)):
                if group in body:
                    object_only(body[group], fields, group)
                    raw.setdefault(group, {}).update(body[group])
            if "global_stop" in body:
                require(isinstance(body["global_stop"], bool), "global_stop must be boolean")
                raw["global_stop"] = body["global_stop"]
            self._save_raw(raw)
        if body.get("global_stop") is True:
            self.supervisor.submit("stop")
        return {"ok": True}

    def control(self, body):
        object_only(body, {"action", "interval_seconds", "channel_id"}, "control")
        action = body.get("action")
        require(action in {"run_once", "start", "stop", "emergency_stop", "resume", "codex_status", "codex_smoke", "codex_login_start", "codex_login_cancel", "reddit_inspect", "browser_open"}, "unknown control action")
        if action in {"reddit_inspect", "browser_open"}:
            identifier = body.get("channel_id")
            text(identifier, "channel_id", maximum=100)
            config = self._load()
            require(any(c["id"] == identifier and c["platform"] == ("mock" if self.demo else "reddit") for c in config["channels"]), "Reddit inspection channel not found")
            if action == "browser_open":
                require(not self.demo and any(c["id"] == identifier and c.get("transport") == "browser_use" for c in config["channels"]), "browser channel not found")
        elif "channel_id" in body:
            raise APIError("validation_error", "channel_id applies only to reddit_inspect")
        if "interval_seconds" in body:
            require(action == "start", "interval_seconds applies only to start")
            number(body["interval_seconds"], "interval_seconds", 1, 86400)
        if action in {"emergency_stop", "resume"}:
            self.settings({"global_stop": action == "emergency_stop"})
        result = self.supervisor.submit(action, {k: v for k, v in body.items() if k != "action"})
        if result.get("ok") is False:
            raise APIError("control_rejected", result.get("message", "control rejected"), 409)
        return self.vault.redact(result)

    def post_plans(self, method, identifier, body):
        """Plans schedule draft generation only; the operator publishes each draft by hand."""
        object_only(body, {"id", "channel_id", "topics", "interval_hours", "enabled"}, "post plan")
        with self.lock:
            config = self._load()
            store = Store(config["database"])
            try:
                if method == "DELETE":
                    require(not body, "DELETE does not accept fields")
                    store.db.execute("DELETE FROM post_plans WHERE id=?", (identifier,))
                else:
                    text(body.get("id"), "plan.id", maximum=100)
                    require(bool(re.fullmatch(r"[A-Za-z0-9_-]+", body["id"])), "invalid plan id")
                    require(identifier in {None, body["id"]}, "plan id cannot change")
                    channel = next((c for c in config["channels"] if c["id"] == body.get("channel_id")), None)
                    require(channel is not None and channel.get("platform") == "reddit", "post plans require a Reddit channel")
                    strings(body.get("topics"), "topics")
                    require(0 < len(body["topics"]) <= 20, "provide 1-20 technical topics")
                    number(body.get("interval_hours"), "interval_hours", 1, 8760)
                    require(isinstance(body.get("enabled"), bool), "plan.enabled must be boolean")
                    if method == "POST":
                        require(store.db.execute("SELECT COUNT(*) FROM post_plans").fetchone()[0] < 100, "at most 100 post plans are supported")
                        require(not store.db.execute("SELECT 1 FROM post_plans WHERE id=?", (body["id"],)).fetchone(), "post plan already exists")
                        require(not store.db.execute("SELECT 1 FROM post_actions WHERE plan_id=?", (body["id"],)).fetchone(), "use a new id for a deleted historical plan")
                    else:
                        require(store.db.execute("SELECT 1 FROM post_plans WHERE id=?", (identifier,)).fetchone(), "post plan not found")
                    stamp = now()
                    store.db.execute("INSERT INTO post_plans VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET channel_id=excluded.channel_id,topics_json=excluded.topics_json,interval_hours=excluded.interval_hours,enabled=excluded.enabled,updated_at=excluded.updated_at",
                                     (body["id"], body["channel_id"], json.dumps(body["topics"]), body["interval_hours"], int(body["enabled"]), stamp, stamp))
                store.event("post_plan_updated", {"plan_id": identifier or body.get("id"), "method": method})
            finally:
                store.close()
        return {"ok": True}

    def draft(self, kind, identifier, operation, body):
        """Record what the operator did with a draft. Nothing is sent to a platform."""
        from . import drafts
        require(kind in {"actions", "post-actions"} and operation in {"posted", "discard"}, "unknown draft operation")
        require(isinstance(identifier, str) and identifier.isdigit(), "draft id must be numeric")
        if operation == "posted":
            object_only(body, {"url"}, "posted")
            text(body.get("url"), "url", maximum=2000)
        else:
            object_only(body, {"reason"}, "discard")
            text(body.get("reason", ""), "reason", empty=True, maximum=500)
        handler = {("actions", "posted"): drafts.mark_reply_posted, ("actions", "discard"): drafts.discard_reply,
                   ("post-actions", "posted"): drafts.mark_post_posted, ("post-actions", "discard"): drafts.discard_post}[(kind, operation)]
        with self.lock:
            try:
                return handler(self._load(), int(identifier), body["url"] if operation == "posted" else body.get("reason", ""))
            except drafts.DraftError as error:
                raise APIError(error.code, error.message, error.status) from None

    def reddit_confirm_rules(self, identifier, body):
        from .reddit_ops import confirm_rules
        object_only(body, {"rules_hash", "note"}, "rules confirmation")
        text(body.get("rules_hash"), "rules_hash", maximum=100)
        note = body.get("note", "")
        text(note, "note", empty=True, maximum=2000)
        config = self._load()
        channel = next((c for c in config["channels"] if c["id"] == identifier and c["platform"] == ("mock" if self.demo else "reddit")), None)
        require(channel is not None, "Reddit channel not found")
        store = Store(config["database"])
        try:
            try:
                _, binding = self._reddit_credentials(channel)
                return self.vault.redact(confirm_rules(config, channel, store, body["rules_hash"], note, credential_binding=binding))
            except ValueError as exc:
                raise APIError("rules_conflict", str(exc), 409) from None
        finally:
            store.close()

    def _conversation(self, store, identifier):
        row = store.db.execute("SELECT * FROM conversations WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise APIError("not_found", "conversation not found", 404)
        return dict(row)

    def stop_conversation(self, identifier, body):
        object_only(body, {"reason"}, "stop")
        reason = body.get("reason", "operator_stop")
        text(reason, "reason", maximum=1000)
        config = self._load()
        store = Store(config["database"])
        try:
            conversation = self._conversation(store, identifier)
            channel = next((c for c in config["channels"] if c["id"] == conversation["channel_id"]), None)
            platform = channel["platform"] if channel else next((r[0] for r in store.db.execute("SELECT platform FROM actions WHERE conversation_id=? LIMIT 1", (identifier,))), None)
            require(platform is not None, "conversation platform is unavailable")
            with store.transaction():
                store.db.execute("INSERT INTO participants(platform,participant_id,marketing_stop,stop_reason) VALUES(?,?,1,?) ON CONFLICT(platform,participant_id) DO UPDATE SET marketing_stop=1,stop_reason=excluded.stop_reason", (platform, conversation["participant_id"], reason))
                store.db.execute("UPDATE conversations SET stage='closed',closed_reason='participant_stop',pending_inbound_id=NULL,pending_fact_version=NULL WHERE id=?", (identifier,))
                store.event("participant_stopped", {"source": "manual", "reason": reason, "participant_id": conversation["participant_id"]}, conversation["channel_id"], identifier)
        finally:
            store.close()
        return {"ok": True, "conversation_id": identifier}

    def feedback(self, body):
        object_only(body, {"conversation_id", "kind", "note"}, "feedback")
        identifier = body.get("conversation_id")
        number(identifier, "conversation_id", 1, 2**53, integer=True)
        require(body.get("kind") in {"note", "trial_requested", "first_success", "repeat_run"}, "unknown feedback kind")
        note = body.get("note", "")
        text(note, "note", empty=True, maximum=5000)
        store = Store(self._load()["database"])
        try:
            conversation = self._conversation(store, identifier)
            store.event("manual_feedback", {"source": "manual", "kind": body["kind"], "note": note, "verified": False}, conversation["channel_id"], identifier)
        finally:
            store.close()
        return {"ok": True, "source": "manual", "verified": False}

    def demo_inbound(self, body):
        if not self.demo:
            raise APIError("demo_only", "synthetic inbound is only available in demo mode", 403)
        object_only(body, {"conversation_id", "kind", "text"}, "demo inbound")
        require(body.get("kind", "technical") in {"technical", "resource", "stop"}, "invalid inbound kind")
        if body.get("conversation_id") is not None:
            number(body["conversation_id"], "conversation_id", 1, 2**53, integer=True)
        if "text" in body:
            text(body["text"], "text", maximum=5000)
        if self.supervisor.status().get("active_job"):
            raise APIError("job_active", "wait for the current job before adding synthetic inbound", 409)
        from .console_demo import add_demo_inbound
        return add_demo_inbound(self.config_path, **body)

    def bootstrap(self, csrf_token):
        return {"csrf_token": csrf_token, "version": __version__, "mode": "demo" if self.demo else "live", "workspace": self.workspace}

    def robot(self, operation="state", body=None, identifier=None, robot_id="default"):
        from . import collection_robot as robot
        body = {} if body is None else body
        with self.lock:
            config = self._load()
            store = Store(config["database"])
            try:
                stopped = config.get("global_stop", False)
                if operation == "report":
                    if self.demo or stopped:
                        raise APIError("reporting_disabled", "post reporting is disabled", 403)
                    return robot.report_post(store, body)
                if operation == "list":
                    return robot.list_robots(store, global_stop=stopped)
                if operation in {"dingtalk", "save_dingtalk"}:
                    from . import dingtalk
                    require(not self.demo, "演示模式无法配置钉钉通知")
                    if operation == "save_dingtalk":
                        return dingtalk.save_config(store, self.config_path, body)
                    return dingtalk.status(store, self.config_path)
                if operation == "create":
                    return robot.create_robot(store, body)
                if operation == "state":
                    return robot.state(store, global_stop=stopped, robot_id=robot_id)
                if operation == "config":
                    return robot.save_config(store, body, robot_id)
                if operation == "control":
                    object_only(body, {"action"}, "collection robot control")
                    return robot.control(store, body.get("action"), global_stop=stopped, synthetic=self.demo, robot_id=robot_id)
                if operation == "dispatcher":
                    return robot.dispatcher(store, body)
                if operation == "tasks":
                    robot.tick(store, global_stop=stopped, synthetic=self.demo)
                    return {"tasks": robot.tasks(store), "executor": "codex_desktop_browser", "mode": "draft_only", "auto_dispatch": False}
                if operation == "next":
                    object_only(body, set(), "robot worker next")
                    return robot.next_task(store, global_stop=stopped, synthetic=self.demo)
                if operation == "claim":
                    object_only(body, set(), "robot claim")
                    return robot.claim(store, identifier, global_stop=stopped)
                if operation in {"complete", "block"}:
                    return robot.finish(store, identifier, body, blocked=operation == "block", global_stop=stopped)
                raise ValueError("unknown collection robot operation")
            except ValueError as exc:
                if isinstance(exc, APIError):
                    raise
                raise APIError("validation_error", str(exc)) from None
            finally:
                store.close()

    def codex_browser_tasks(self, method, identifier=None, operation=None, body=None):
        from . import codex_browser_tasks as tasks
        body = {} if body is None else body
        if method != "GET":
            require(not self.demo, "demo cannot queue desktop browser work")
        allowed = {"query", "kind"} if identifier is None else {"claim_id", "reviews", "evidence"} if operation == "complete-scouting" else {"claim_id", "items", "evidence"} if operation == "complete" else {"claim_id", "error"} if operation == "block" else set()
        object_only(body, allowed, "Codex browser task")
        with self.lock:
            config = self._load()
            store = Store(config["database"])
            try:
                if method == "GET":
                    return {"tasks": [t for t in tasks.list_tasks(store) if t["kind"] != "reply"], "executor": "codex_desktop_browser", "auto_dispatch": False}
                require(not config.get("global_stop"), "global_stop")
                if identifier is None:
                    return tasks.create(store, body.get("query", tasks.DEFAULT_QUERY), body.get("kind", "research"))
                if operation == "claim":
                    return tasks.claim(store, identifier)
                if operation in {"complete", "complete-scouting", "block"}:
                    return tasks.finish(store, identifier, body, blocked=operation == "block", scouting=operation == "complete-scouting")
                raise APIError("validation_error", "unknown Codex task operation")
            except ValueError as exc:
                if isinstance(exc, APIError):
                    raise
                raise APIError("validation_error", str(exc)) from None
            finally:
                store.close()

    def codex_reply_tasks(self, method, identifier=None, operation=None, body=None):
        from . import codex_reply_tasks as replies
        from .codex_browser_tasks import list_tasks
        body = {} if body is None else body
        allowed = {"action_id"} if identifier is None else {"claim_id", "observation", "evidence"} if operation == "authorize" else {"claim_id", "submission_id", "receipt", "evidence"} if operation == "complete" else {"claim_id", "submission_id", "error"} if operation == "unknown" else {"claim_id", "error"} if operation == "block" else set()
        object_only(body, allowed, "Codex reply task")
        with self.lock:
            config = self._load()
            store = Store(config["database"])
            try:
                if method == "GET":
                    return {"tasks": [t for t in list_tasks(store) if t["kind"] == "reply"], "auto_dispatch": False}
                if identifier is None:
                    return replies.create(config, store, body.get("action_id"))
                if operation == "claim":
                    return replies.claim(config, store, identifier)
                if operation == "authorize":
                    return replies.authorize(config, store, identifier, body)
                if operation == "complete":
                    return replies.finish(config, store, identifier, body)
                if operation == "unknown":
                    return replies.finish(config, store, identifier, body, unknown=True)
                if operation == "block":
                    return replies.block(store, identifier, body)
                raise ValueError("unknown Codex reply operation")
            except ValueError as exc:
                raise APIError("validation_error", str(exc)) from None
            finally:
                store.close()

    def _source(self, row):
        record = json.loads(row["record_json"])
        return {"id": row["remote_id"], "channel_id": row["channel_id"], "thread_id": row["thread_id"], "parent_id": record.get("parent_id", ""), "text": record.get("text", ""), "author": record.get("author_id", ""), "author_id": record.get("author_id", ""), "created_at": record.get("created_at", row["captured_at"]), "updated_at": record.get("updated_at"), "url": record.get("url", ""), "is_own": bool(record.get("is_own")), "synthetic": self.demo or bool(record.get("synthetic"))}

    def _action(self, row):
        item = dict(row)
        item["candidate"] = json.loads(item.pop("candidate_json"))
        item["is_first"] = bool(item["is_first"])
        item["synthetic"] = self.demo
        return item

    def _event(self, row):
        item = dict(row)
        item["detail"] = json.loads(item.pop("detail_json"))
        item["synthetic"] = self.demo
        return item

    def _channel(self, channel, config):
        item = {k: deepcopy(v) for k, v in channel.items() if k in CHANNEL_FIELDS}
        item["status"] = item["mode"]
        item["gates"] = {action: channel_gate(config, channel, action) for action in sorted(ACTIONS)}
        item["synthetic"] = self.demo
        return item

    def _conversation_view(self, conversation, sources, config):
        item = dict(conversation)
        matching = [s for s in sources if s["channel_id"] == item["channel_id"] and s["thread_id"] == item["thread_id"]]
        root = next((s for s in matching if s["id"] == item["root_id"]), matching[0] if matching else {})
        channel = next((c for c in config["channels"] if c["id"] == item["channel_id"]), {})
        item.update(status=item["stage"], title=root.get("text", "")[:160], latest_text=matching[0].get("text", "") if matching else "", url=root.get("url", ""), platform=channel.get("platform"), synthetic=self.demo)
        return item

    def state(self):
        config = self._load()
        store = Store(config["database"])
        try:
            db = store.db
            sources = [self._source(r) for r in db.execute("SELECT * FROM sources ORDER BY captured_at DESC LIMIT ?", (CAPS["sources"],))]
            conversations = [self._conversation_view(r, sources, config) for r in db.execute("SELECT * FROM conversations ORDER BY id DESC LIMIT ?", (CAPS["conversations"],))]
            actions = [self._action(r) for r in db.execute("SELECT * FROM actions ORDER BY id DESC LIMIT ?", (CAPS["actions"],))]
            events = [self._event(r) for r in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (CAPS["events"],))]
            counts = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("sources", "conversations", "actions", "events")}
            summary = {"sources": counts["sources"], "conversations": counts["conversations"], "confirmed_replies": db.execute("SELECT COUNT(*) FROM actions WHERE status='confirmed'").fetchone()[0], "pending_actions": db.execute("SELECT COUNT(*) FROM actions WHERE status IN ('draft','result_unknown')").fetchone()[0], "draft_actions": db.execute("SELECT COUNT(*) FROM actions WHERE status='draft'").fetchone()[0], "blocked_actions": db.execute("SELECT COUNT(*) FROM actions WHERE status='blocked'").fetchone()[0], "estimated_cost_usd": db.execute("SELECT COALESCE(SUM(reserved_usd),0) FROM budgets").fetchone()[0]}
            days = [(datetime.now(timezone.utc).date() - timedelta(days=i)).isoformat() for i in reversed(range(CAPS["activity_days"]))]
            source_counts = dict(db.execute("SELECT substr(captured_at,1,10),COUNT(*) FROM sources WHERE captured_at>=? GROUP BY 1", (days[0],)))
            reply_counts = dict(db.execute("SELECT substr(confirmed_at,1,10),COUNT(*) FROM actions WHERE status='confirmed' AND confirmed_at>=? GROUP BY 1", (days[0],)))
            from .reddit_ops import channel_state
            reddit = {"channels": [channel_state(config, c, store, self.demo, *self._reddit_credentials(c))
                                    for c in config["channels"] if c["platform"] == ("mock" if self.demo else "reddit")]}
            for item in reddit["channels"]:
                channel = next(c for c in config["channels"] if c["id"] == item["channel_id"])
                item["oauth"] = self.reddit_oauth.status(config, channel, store)
                if channel.get("transport") == "browser_use":
                    from .reddit_browser import dependency_status
                    item["browser"] = {**dependency_status(), "cdp_url": channel["browser_cdp_url"], "status": item["inspection"]["status"], "identity_verified": item["inspection"]["status"] == "ok" and item["account"].get("matches_configured_account") is True}
            post_plans = [{**dict(r), "topics": json.loads(r["topics_json"]), "enabled": bool(r["enabled"])} for r in db.execute("SELECT * FROM post_plans ORDER BY id LIMIT 100")]
            post_actions = [dict(r) for r in db.execute("SELECT * FROM post_actions ORDER BY id DESC LIMIT 200")]
            summary["confirmed_posts"] = db.execute("SELECT COUNT(*) FROM post_actions WHERE status='confirmed'").fetchone()[0]
            summary["unknown_posts"] = db.execute("SELECT COUNT(*) FROM post_actions WHERE status='result_unknown'").fetchone()[0]
            summary["pending_posts"] = db.execute("SELECT COUNT(*) FROM post_actions WHERE status IN ('generating','draft','result_unknown')").fetchone()[0]
            summary["draft_posts"] = db.execute("SELECT COUNT(*) FROM post_actions WHERE status='draft'").fetchone()[0]
            research = {"items": [json.loads(row["record_json"]) for row in db.execute("SELECT record_json FROM research_items ORDER BY captured_at DESC,url LIMIT 200")],
                        "total": db.execute("SELECT COUNT(*) FROM research_items").fetchone()[0]}
            from .codex_browser_tasks import list_tasks
            all_codex_tasks = list_tasks(store)
            research["codex_tasks"] = [t for t in all_codex_tasks if t["kind"] != "reply"]
            codex_replies = [t for t in all_codex_tasks if t["kind"] == "reply"]
            research["executor"] = "codex_desktop_browser"
            research["auto_dispatch"] = False
            research["community_reviews"] = [json.loads(row["record_json"]) for row in db.execute("SELECT record_json FROM community_reviews ORDER BY captured_at DESC,community LIMIT 100")]
        finally:
            store.close()
        result = {"meta": {"version": __version__, "mode": "demo" if self.demo else "live", "workspace": self.workspace, "updated_at": now(), "limits": CAPS, "truncated": {table: counts[table] > CAPS[table] for table in counts}, "totals": counts}, "summary": summary, "runner": self.supervisor.status(), "codex": self.supervisor.codex_status(), "channels": [self._channel(c, config) for c in config["channels"]], "sources": sources, "conversations": conversations, "actions": actions, "events": events, "knowledge": config["_claims"], "settings": {"global_stop": config.get("global_stop", False), "limits": config["limits"], "generator": {k: v for k, v in config["generator"].items() if k in GENERATOR | {"codex_path", "runner_uid", "runner_gid", "runner_home"}}, "mutable_generator_fields": sorted(GENERATOR)}, "credentials": self.vault.presence(), "activity": [{"date": day, "sources": source_counts.get(day, 0), "replies": reply_counts.get(day, 0)} for day in days]}
        result["reddit"] = reddit
        result["post_plans"], result["post_actions"] = post_plans, post_actions
        result["codex_reply_tasks"] = codex_replies
        result["research"] = research
        result["robot"] = self.robot()
        robot_list = self.robot("list")
        result["robots"] = robot_list["robots"]
        result["robot_executor"] = robot_list["executor"]
        result["robot_report_count"] = robot_list["report_count"]
        return self.vault.redact(result)

    def conversation(self, identifier):
        config = self._load()
        store = Store(config["database"])
        try:
            conversation = self._conversation(store, identifier)
            total = store.db.execute("SELECT COUNT(*) FROM sources WHERE channel_id=? AND thread_id=?", (conversation["channel_id"], conversation["thread_id"])).fetchone()[0]
            sources = [self._source(r) for r in store.db.execute("SELECT * FROM sources WHERE channel_id=? AND thread_id=? ORDER BY captured_at DESC LIMIT ?", (conversation["channel_id"], conversation["thread_id"], CAPS["conversation_messages"]))]
            messages = [{"id": s["id"], "direction": "outbound" if s["is_own"] else "inbound", "author": s["author"], "text": s["text"], "created_at": s["created_at"], "url": s["url"], "synthetic": self.demo or s["synthetic"]} for s in sources]
            actions = [self._action(r) for r in store.db.execute("SELECT * FROM actions WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (identifier, CAPS["actions"]))]
            known = {m["id"] for m in messages}
            for action in actions:
                if action["status"] == "confirmed" and action["remote_id"] not in known:
                    messages.append({"id": action["remote_id"], "direction": "outbound", "author": action["account_id"], "text": action["body"], "created_at": action["confirmed_at"] or action["created_at"], "url": action["remote_url"], "synthetic": self.demo})
            messages.sort(key=lambda m: (m["created_at"] or "", str(m["id"])))
            events = [self._event(r) for r in store.db.execute("SELECT * FROM events WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (identifier, CAPS["events"]))]
            return self.vault.redact({"conversation": self._conversation_view(conversation, sources, config), "messages": messages, "actions": actions, "events": events, "limits": {"messages": CAPS["conversation_messages"], "actions": CAPS["actions"], "events": CAPS["events"]}, "truncated": {"messages": total > CAPS["conversation_messages"]}})
        finally:
            store.close()
