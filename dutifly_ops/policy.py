"""Deterministic authority, intent, and controller-owned wording checks."""
from __future__ import annotations

import hashlib
import html
import json
import os
from pathlib import Path
import re
import tomllib
from datetime import datetime, timezone


class ConfigError(ValueError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def future(value: str | None) -> bool:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.tzinfo is not None and stamp > datetime.now(timezone.utc)
    except (ValueError, TypeError):
        return False


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def load_config(path: str | Path) -> dict:
    path = Path(path).resolve()
    with path.open("rb") as handle:
        config = tomllib.load(handle)
    config["_path"] = str(path)
    config["_base"] = str(path.parent)
    if config.get("version") != 1:
        raise ConfigError("version must be 1")
    for name in ("database", "claims_path"):
        if not isinstance(config.get(name), str) or not config[name]:
            raise ConfigError(f"{name} must be a nonempty path")
        config[name] = str((path.parent / config[name]).resolve())
    config.setdefault("generator", {"kind": "fixture"})
    if config["generator"].get("kind") not in {"fixture", "codex"}:
        raise ConfigError("generator.kind must be fixture or codex")
    config.setdefault("limits", {})
    defaults = {"first_replies_per_day": 3, "followups_per_thread_per_day": 2,
                "replies_per_thread": 6, "model_calls_per_day": 20,
                "model_budget_usd_per_day": 2.0, "contact_cooldown_hours": 168, "posts_per_day": 1}
    for name, default in defaults.items():
        config["limits"].setdefault(name, default)
        value = config["limits"][name]
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise ConfigError(f"limits.{name} must be nonnegative")
    ids = set()
    if not isinstance(config.get("channels"), list):
        raise ConfigError("channels must be an array of tables")
    for channel in config["channels"]:
        for field in ("id", "platform", "account_id", "community", "mode"):
            if not isinstance(channel.get(field), str) or not channel[field]:
                raise ConfigError(f"channel.{field} must be nonempty")
        if channel["id"] in ids:
            raise ConfigError("channel ids must be unique")
        ids.add(channel["id"])
        if channel.get("transport", "api") not in {"api", "browser_use"}:
            raise ConfigError("invalid channel transport")
        if channel.get("transport") == "browser_use":
            if channel["platform"] != "reddit":
                raise ConfigError("browser_use transport supports Reddit only")
            from .reddit_browser import validate_browser_channel
            validate_browser_channel(channel)
        if channel.get("purpose", "commercial") not in {"personal", "commercial"}:
            raise ConfigError("invalid channel purpose")
        if channel["mode"] not in {"disabled", "observe_only", "enabled"}:
            raise ConfigError("invalid channel mode")
        if not isinstance(channel.get("allowed_actions", []), list):
            raise ConfigError("allowed_actions must be a list")
        if not isinstance(channel.get("topic_keywords", []), list):
            raise ConfigError("topic_keywords must be a list")
        from .credentials import credential_name_allowed
        for field in ("token_env", "client_id_env", "client_secret_env", "refresh_token_env"):
            if field in channel and not credential_name_allowed(channel[field]):
                raise ConfigError(f"channel.{field} must reference a permitted platform credential name")
        if any(field in channel for field in ("client_id_env", "client_secret_env", "refresh_token_env")):
            if channel["platform"] != "reddit" or not channel.get("client_id_env") or not channel.get("refresh_token_env"):
                raise ConfigError("Reddit OAuth requires client_id_env and refresh_token_env together")
        for key in ("fixture_path", "outbox_path"):
            if key in channel:
                channel[key] = str((path.parent / channel[key]).resolve())
    try:
        claims = json.loads(Path(config["claims_path"]).read_text())
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot load claims: {exc}") from exc
    for group in ("identities", "claims", "resources"):
        entries = claims.get(group, [])
        if not isinstance(entries, list):
            raise ConfigError(f"claims.{group} must be a list")
        found = set()
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] in found:
                raise ConfigError(f"invalid or duplicate {group} id")
            found.add(item["id"])
    config["_claims"] = claims
    # The version hashes authority and facts, never credentials or model output.
    config["_version"] = digest({k: v for k, v in config.items() if not k.startswith("_")}) + digest(claims)
    return config


def evidence_valid(entry: dict) -> bool:
    evidence = entry.get("evidence")
    return (entry.get("status") == "verified" and isinstance(evidence, str) and bool(evidence.strip())
            and future(entry.get("valid_until")))


def reddit_inspection_gate(config: dict, channel: dict) -> str | None:
    """Metadata reads need API/use approval, without inventing posting permission."""
    if config.get("global_stop"):
        return "global_stop"
    if channel.get("mode") == "disabled":
        return "channel_disabled"
    if "read" not in channel.get("allowed_actions", []):
        return "action_not_authorized"
    authorization = channel.get("authorization", {})
    if not evidence_valid(authorization) or not authorization.get("authorized_by"):
        return "authorization_unverified_or_expired"
    eligibility = channel.get("eligibility", {})
    required = reddit_requirements(channel)
    if not eligibility.get("evidence") or not all(eligibility.get(k) is True for k in required):
        return "reddit_read_eligibility_unverified"
    return None


def reddit_requirements(channel, *, publishing=False):
    access = "browser_automation_approved" if channel.get("transport") == "browser_use" else "api_access_approved"
    return ((access, "app_registered", "app_labeled", "dedicated_account")
            + (("commercial_approved",) if channel.get("purpose", "commercial") == "commercial" else ())
            + (("community_approved",) if publishing else ()))


def channel_gate(config: dict, channel: dict, action: str) -> str | None:
    if config.get("global_stop"):
        return "global_stop"
    if channel.get("mode") == "disabled":
        return "channel_disabled"
    if not evidence_valid(channel.get("authorization", {})) or not channel.get("authorization", {}).get("authorized_by"):
        return "authorization_unverified_or_expired"
    if not evidence_valid(channel.get("policy", {})):
        return "policy_unverified_or_expired"
    if action not in channel.get("allowed_actions", []):
        return "action_not_authorized"
    platform = channel.get("platform")
    if platform == "reddit":
        eligibility = channel.get("eligibility", {})
        required = reddit_requirements(channel, publishing=True)
        if not eligibility.get("evidence") or not all(eligibility.get(k) is True for k in required):
            return "reddit_eligibility_unverified"
    if platform not in {"mock", "reddit", "github"}:
        return "platform_not_supported_for_automation"
    if action != "read":
        if channel.get("mode") != "enabled":
            return "observe_only"
        if platform != "mock" and config["generator"].get("kind") == "fixture":
            return "fixture_generator_cannot_publish_live"
        if platform != "mock":
            from .adapters import credentials_present
            if not credentials_present(channel):
                return "credentials_missing"
        if platform != "mock" and config["generator"].get("kind") == "codex":
            reason = isolation_gate(config)
            if reason:
                return reason
    return None


def isolation_gate(config: dict) -> str | None:
    """Live generation requires a real, separately provisioned OS identity."""
    gen = config["generator"]
    uid, gid = gen.get("runner_uid"), gen.get("runner_gid")
    if os.geteuid() != 0 or not isinstance(uid, int) or uid <= 0 or not isinstance(gid, int) or gid <= 0:
        return "live_codex_requires_separate_runner_uid"
    home = Path(gen.get("runner_home", "/nonexistent"))
    if not home.is_dir() or home.stat().st_uid != uid:
        return "runner_home_not_provisioned"
    for value in (config["_path"], config["claims_path"], str(Path(config["database"]).parent)):
        item = Path(value)
        if not item.exists():
            return "controller_paths_not_provisioned"
        stat = item.stat()
        if stat.st_uid == uid or stat.st_mode & 0o022:
            return "controller_paths_writable_by_runner"
        # Every ancestor must also resist rename/replacement by the runner.
        for parent in item.parents:
            stat = parent.stat()
            if stat.st_uid == uid or (stat.st_mode & 0o022 and not stat.st_mode & 0o1000):
                return "controller_parent_writable_by_runner"
    return None


STOP = re.compile(r"\b(stop|unsubscribe|not interested|no thanks|don't reply|do not reply|leave me alone|just an ad|ad for your product|stop pitching|no promotion)\b", re.I)
RESOURCE = re.compile(r"\b(link|url|demo|website|resource|try it|trial|documentation|docs)\b", re.I)
PRODUCT = re.compile(r"\b(what tool|which tool|tool name|your tool|your product|working on|building|dutifly)\b", re.I)


def intent(text: str) -> str:
    if STOP.search(text):
        return "stop"
    if RESOURCE.search(text) and ("?" in text or re.search(r"\b(please|share|send|show|can i|could i)\b", text, re.I)):
        return "resource"
    if PRODUCT.search(text) and ("?" in text or "tell me" in text.lower()):
        return "product"
    return "technical"


def verified_entries(claims: dict, group: str, channel_id: str) -> dict:
    return {item["id"]: item for item in claims.get(group, [])
            if evidence_valid(item) and channel_id in item.get("channels", [])}


FIELDS = {"action", "technical_text", "question", "identity_segment_id", "product_segment_ids", "resource_ids", "reason"}
ACTIONS = {"skip", "reply_public", "share_requested_resource", "close", "escalate"}


def contains_link(text: str) -> bool:
    """Technical prose has no external-entry syntax; resources render separately."""
    decoded = html.unescape(text)
    patterns = (
        r"\b[a-z][a-z0-9+.-]*://|\b(?:mailto|data|javascript|tel):",
        r"//[^\s]+",
        r"!?\[[^\]]*\]\s*(?:\(|\[)|(?m:^\s*\[[^\]]+\]\s*:)",
        r"<\s*(?:a|area|link|iframe|img|form|script)\b|\b(?:href|src|action)\s*=",
        # Underscored metric names and decimal values are not bare domains.
        r"(?<![\w@])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}(?![\w.-])",
        r"\b[^\s@]+@[^\s@]+\.[a-z]{2,63}\b",
    )
    return any(re.search(pattern, decoded, re.I) for pattern in patterns)


def render_candidate(candidate: dict, config: dict, channel: dict, inbound: dict, first: bool) -> tuple[str | None, str | None]:
    if not isinstance(candidate, dict) or set(candidate) != FIELDS:
        return None, "candidate_schema_fields"
    if candidate["action"] not in ACTIONS:
        return None, "candidate_schema_action"
    for key in ("technical_text", "question", "reason"):
        if not isinstance(candidate[key], str):
            return None, "candidate_schema_string"
    for key in ("product_segment_ids", "resource_ids"):
        if not isinstance(candidate[key], list) or any(not isinstance(x, str) for x in candidate[key]):
            return None, "candidate_schema_ids"
    if candidate["identity_segment_id"] is not None and not isinstance(candidate["identity_segment_id"], str):
        return None, "candidate_schema_identity"
    if candidate["action"] in {"skip", "close", "escalate"}:
        return "", None
    signal = "technical" if first else intent(inbound["text"])
    selections = bool(candidate["identity_segment_id"] or candidate["product_segment_ids"] or candidate["resource_ids"])
    if selections and signal not in {"product", "resource"}:
        return None, "unsolicited_product_or_resource"
    if candidate["resource_ids"] and (signal != "resource" or candidate["action"] != "share_requested_resource"):
        return None, "resource_not_requested"
    if candidate["action"] == "share_requested_resource" and (signal != "resource" or not candidate["resource_ids"]):
        return None, "resource_not_requested"
    # Any mention of the product or its resources must say who is writing.
    if (candidate["product_segment_ids"] or candidate["resource_ids"]) and not candidate["identity_segment_id"]:
        return None, "affiliation_not_disclosed"
    text = "\n\n".join(x.strip() for x in (candidate["technical_text"], candidate["question"]) if x.strip())
    if len(text) > 2400 or text.count("?") > 1:
        return None, "candidate_length_or_questions"
    # These checks are conservative tripwires, not a proof of arbitrary natural-language truth.
    brand = config["_claims"].get("brand", "Dutifly")
    prohibited = r"https?://|www\.|\b[a-z0-9-]+\.(?:com|io|dev|org|net)\b|\b(?:our|my|this)\s+(?:tool|product|platform)|\bi\s+(?:work on|am building|'m building|built|use in production)|\b(?:we offer|our customers|guarantee|pricing|free trial|sign up)\b"
    if contains_link(text) or re.search(prohibited, text, re.I) or (brand and brand.casefold() in text.casefold()):
        return None, "free_product_claim_or_url"
    parts = [candidate["technical_text"].strip()]
    for group, ids in (("identities", [candidate["identity_segment_id"]] if candidate["identity_segment_id"] else []),
                       ("claims", candidate["product_segment_ids"]), ("resources", candidate["resource_ids"])):
        available = verified_entries(config["_claims"], group, channel["id"])
        for entry_id in ids:
            entry = available.get(entry_id)
            if not entry:
                return None, "fact_unverified_or_out_of_scope"
            if group == "identities" and entry.get("relationship") not in {"team_member", "operator"}:
                return None, "identity_relationship_unverified"
            if group == "resources":
                if not re.fullmatch(r"https://[^\s]+", entry.get("url", "")):
                    return None, "resource_url_invalid"
                parts.append(f"{entry.get('title', 'Requested resource')}: {entry['url']}")
            else:
                if not isinstance(entry.get("text"), str) or not entry["text"].strip():
                    return None, "fact_wording_missing"
                parts.append(entry["text"])
    if candidate["question"].strip():
        parts.append(candidate["question"].strip())
    body = "\n\n".join(p for p in parts if p)
    if not body or (first and not candidate["technical_text"].strip()):
        return None, "empty_technical_reply"
    if len(body) > int(channel.get("max_reply_chars", 4000)):
        return None, "rendered_length"
    return body, None
