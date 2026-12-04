"""Persisted Reddit observations and controller-owned participation gates."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from . import adapters
from .policy import channel_gate, digest, future, now, reddit_inspection_gate

TTL_SECONDS = 900
ACTIONS = ("read", "approved_community_reply", "inbound_reply", "share_requested_resource")


def _binding(channel):
    return {"channel_id": channel["id"], "subreddit": channel.get("subreddit", channel.get("community", "")).casefold(),
            "account_id": adapters.reddit_username(channel["account_id"])}


def _row(store, channel_id):
    row = store.db.execute("SELECT * FROM reddit_state WHERE channel_id=?", (channel_id,)).fetchone()
    return dict(row) if row else None


def _save(store, channel_id, snapshot, *, cooldown_until=None):
    previous = _row(store, channel_id)
    store.db.execute("INSERT INTO reddit_state(channel_id,snapshot_json,confirmed_rules_hash,confirmed_at,cooldown_until) VALUES(?,?,?,?,?) ON CONFLICT(channel_id) DO UPDATE SET snapshot_json=excluded.snapshot_json,cooldown_until=excluded.cooldown_until",
                     (channel_id, json.dumps(snapshot), None, None, cooldown_until or (previous or {}).get("cooldown_until")))


def _cached(store, channel):
    row = _row(store, channel["id"])
    snapshot = json.loads(row["snapshot_json"]) if row else {
        "binding": _binding(channel), "synthetic": False,
        "inspection": {"status": "unchecked", "checked_at": None, "expires_at": None, "error": None},
        "account": {}, "community": {"name": channel.get("subreddit", channel.get("community", "")), "rules": []}, "rules_hash": None}
    return snapshot, row


def _account_cooldown(store, channel):
    account = adapters.reddit_username(channel["account_id"])
    active = []
    for row in store.db.execute("SELECT snapshot_json,cooldown_until FROM reddit_state WHERE cooldown_until IS NOT NULL"):
        if future(row["cooldown_until"]) and json.loads(row["snapshot_json"]).get("binding", {}).get("account_id") == account:
            active.append(row["cooldown_until"])
    return max(active, key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))) if active else None


def observation_gate(channel, store, action="read", credential_binding=None):
    snapshot, row = _cached(store, channel)
    inspection = snapshot["inspection"]
    if snapshot.get("binding") != _binding(channel):
        return "reddit_status_stale"
    if _account_cooldown(store, channel):
        return "reddit_rate_limited"
    if inspection["status"] != "ok":
        return "reddit_" + inspection["status"]
    if not snapshot.get("synthetic") and snapshot.get("_credential_binding") != (credential_binding or adapters.reddit_credential_binding(channel)):
        return "reddit_credentials_changed"
    if not future(inspection.get("expires_at")):
        return "reddit_status_stale"
    if channel.get("refresh_token_env") and channel.get("transport") != "browser_use":
        connection = store.db.execute("SELECT binding_digest,scopes_json FROM reddit_connections WHERE credential_name=?", (channel["refresh_token_env"],)).fetchone()
        binding = credential_binding or adapters.reddit_credential_binding(channel)
        required = {"identity", "read"} | ({"submit"} if action != "read" else set())
        if connection and connection["binding_digest"] == binding and not required.issubset(set(json.loads(connection["scopes_json"]))):
            return "reddit_oauth_scope_missing"
    account, community = snapshot["account"], snapshot["community"]
    if account.get("matches_configured_account") is not True:
        return "reddit_account_mismatch"
    if account.get("is_suspended") is True:
        return "reddit_account_suspended"
    if account.get("is_suspended") is not False:
        return "reddit_account_status_unknown"
    if community.get("user_is_banned") is True:
        return "reddit_community_banned"
    if community.get("user_is_banned") is not False:
        return "reddit_community_status_unknown"
    if community.get("quarantine") is not False:
        return "reddit_community_restricted" if community.get("quarantine") is True else "reddit_community_status_unknown"
    if community.get("subreddit_type") != "public" or community.get("quarantine") is True:
        return "reddit_community_restricted"
    if action != "read" and (not row or row.get("confirmed_rules_hash") != snapshot.get("rules_hash")):
        return "reddit_rules_unconfirmed"
    return None


def channel_state(config, channel, store, synthetic=False, credential_present=None, credential_binding=None):
    snapshot, row = _cached(store, channel)
    result = json.loads(json.dumps(snapshot))
    result.pop("_credential_binding", None)
    result.update(channel_id=channel["id"], synthetic=bool(synthetic or snapshot.get("synthetic")),
                  configured_account=channel["account_id"], mode=channel["mode"],
                  confirmed_rules_hash=(row or {}).get("confirmed_rules_hash"), confirmed_at=(row or {}).get("confirmed_at"),
                  cooldown_until=_account_cooldown(store, channel))
    result["authentication"] = {"mode": "synthetic" if synthetic else "browser_use" if channel.get("transport") == "browser_use" else "refresh_token" if channel.get("refresh_token_env") else "bearer",
                                "credential_references": {field: channel[field] for field in ("token_env", "client_id_env", "client_secret_env", "refresh_token_env") if channel.get(field)}}
    inspect_reason = channel_gate(config, channel, "read") if synthetic else reddit_inspection_gate(config, channel)
    result["can_inspect"] = inspect_reason is None
    checks, effective = [{"code": "inspect", "status": "blocked" if inspect_reason else "pass", "message": inspect_reason or "Read-only inspection is authorized.", "source": "controller"}], []
    for action in ACTIONS + (("approved_community_post",) if "approved_community_post" in channel.get("allowed_actions", []) else ()):
        authority = channel_gate(config, channel, action)
        if authority == "credentials_missing" and credential_present is True:
            # HTTP threads do not inject vault credentials into their environment.
            from .policy import isolation_gate
            authority = isolation_gate(config) if config["generator"].get("kind") == "codex" else None
        reason = authority or observation_gate(channel, store, action, credential_binding)
        checks.append({"code": action, "status": "blocked" if reason else "pass", "message": reason or "Allowed by the current controller gates.", "source": "controller"})
        if not reason:
            effective.append(action)
    result["effective_actions"] = effective
    result["gate_checks"] = checks
    result["stop_signals"] = [{"code": reason, "message": reason} for reason in dict.fromkeys(check["message"] for check in checks if check["status"] != "pass")]
    for event in store.db.execute("SELECT conversation_id,detail_json,created_at FROM events WHERE channel_id=? AND kind IN ('skipped','delivery_blocked') ORDER BY id DESC LIMIT 20", (channel["id"],)):
        reason = json.loads(event["detail_json"]).get("reason", "")
        if reason in {"reddit_thread_locked", "reddit_thread_archived", "reddit_target_removed"}:
            result["stop_signals"].append({"code": reason, "message": reason, "scope": "conversation", "conversation_id": event["conversation_id"], "observed_at": event["created_at"]})
    return result


def inspect_channel(config, channel, store, synthetic=False):
    cached, row = _cached(store, channel)
    if _account_cooldown(store, channel):
        return channel_state(config, channel, store, synthetic)
    stamp = now()
    pending = json.loads(json.dumps(cached))
    pending["_credential_binding"] = adapters.reddit_credential_binding(channel)
    pending["inspection"] = {"status": "refreshing", "checked_at": stamp, "expires_at": None, "error": None}
    _save(store, channel["id"], pending)
    try:
        reason = channel_gate(config, channel, "read") if synthetic else reddit_inspection_gate(config, channel)
        if reason:
            raise adapters.AdapterError(reason, kind="authority_blocked")
        if synthetic:
            observed = {"account": {"username": channel["account_id"], "created_at": "2025-01-01T00:00:00Z", "link_karma": 0, "comment_karma": 0, "is_suspended": False},
                        "community": {"name": channel["community"], "url": "https://fixture.invalid/synthetic-community", "rules_url": "https://fixture.invalid/synthetic-community/rules", "subreddit_type": "public", "user_is_banned": False, "quarantine": False, "description": "Explicit synthetic local community. No Reddit access."},
                        "rules": [{"name": "Synthetic technical discussion", "description": "Keep replies useful. Disclose automation and team affiliation. Stop when asked. Synthetic rule, not a real community permission.", "applies_to": "all"}]}
        else:
            observed = adapters.inspect_reddit(channel)
        account, community = observed["account"], observed["community"]
        account["matches_configured_account"] = adapters.reddit_username(account["username"]) == adapters.reddit_username(channel["account_id"])
        community["rules"] = observed["rules"]
        snapshot = {"binding": _binding(channel), "_credential_binding": adapters.reddit_credential_binding(channel), "synthetic": synthetic, "account": account, "community": community,
                    "inspection": {"status": "ok", "checked_at": stamp, "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=TTL_SECONDS)).isoformat(), "error": None},
                    "rules_hash": digest({"binding": _binding(channel), "actual_account": adapters.reddit_username(account["username"]), "rules": observed["rules"], "description": community.get("description", ""), "subreddit_type": community.get("subreddit_type")})}
        _save(store, channel["id"], snapshot)
        store.event("reddit_inspected", {"synthetic": synthetic, "rules_hash": snapshot["rules_hash"]}, channel["id"])
    except adapters.AdapterError as exc:
        cached["_credential_binding"] = adapters.reddit_credential_binding(channel)
        status = error_status(exc.kind, exc.status_code)
        cached["inspection"] = {"status": status, "checked_at": stamp, "expires_at": None, "error": str(exc)[:500]}
        cached["synthetic"] = synthetic
        cooldown = _cooldown(exc.retry_after) if status == "rate_limited" else None
        _save(store, channel["id"], cached, cooldown_until=cooldown)
        store.event("reddit_inspection_failed", {"status": status, "error": str(exc)[:500]}, channel["id"])
    return channel_state(config, channel, store, synthetic)


def ensure_fresh(config, channel, store):
    cached, _ = _cached(store, channel)
    credentials_changed = cached.get("_credential_binding") != adapters.reddit_credential_binding(channel)
    if cached["inspection"]["status"] == "needs_connection" and not credentials_changed and cached.get("binding") == _binding(channel):
        return observation_gate(channel, store)
    if credentials_changed or cached.get("binding") != _binding(channel) or cached["inspection"]["status"] != "ok" or not future(cached["inspection"].get("expires_at")):
        inspect_channel(config, channel, store)
    return observation_gate(channel, store)


def confirm_rules(config, channel, store, rules_hash, note="", credential_binding=None):
    snapshot, _ = _cached(store, channel)
    if snapshot.get("binding") != _binding(channel) or snapshot["inspection"]["status"] != "ok" or not future(snapshot["inspection"].get("expires_at")):
        raise ValueError("Inspect the current account and community successfully before confirming rules.")
    if not snapshot.get("synthetic") and snapshot.get("_credential_binding") != (credential_binding or adapters.reddit_credential_binding(channel)):
        raise ValueError("Credentials changed. Inspect the current account before confirming rules.")
    if not rules_hash or rules_hash != snapshot.get("rules_hash"):
        raise ValueError("Rules changed. Refresh and review the current rules before confirming.")
    store.db.execute("UPDATE reddit_state SET confirmed_rules_hash=?,confirmed_at=? WHERE channel_id=?", (rules_hash, now(), channel["id"]))
    store.event("reddit_rules_confirmed", {"rules_hash": rules_hash, "note": note[:2000], "permission_granted": False}, channel["id"])
    return {"ok": True, "channel": channel_state(config, channel, store, bool(snapshot.get("synthetic")), credential_binding=credential_binding)}


def _cooldown(value):
    import re
    from email.utils import parsedate_to_datetime
    seconds = 300.0
    if value is not None:
        try:
            seconds = max(1.0, float(value))
        except (TypeError, ValueError):
            try:
                seconds = max(1.0, (parsedate_to_datetime(str(value)) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                match = re.search(r"\b(\d+)\s*(second|minute|hour)s?\b", str(value), re.I)
                if match:
                    seconds = int(match[1]) * {"second": 1, "minute": 60, "hour": 3600}[match[2].lower()]
    return (datetime.now(timezone.utc) + timedelta(seconds=min(seconds, 86400))).isoformat()


def record_read_error(channel, store, error):
    snapshot, _ = _cached(store, channel)
    status = error_status(error.kind, error.status_code)
    snapshot["inspection"] = {"status": status, "checked_at": now(), "expires_at": None, "error": str(error)[:500]}
    _save(store, channel["id"], snapshot, cooldown_until=_cooldown(error.retry_after) if status == "rate_limited" else None)


def error_status(kind, code=None):
    if kind == "browser_challenge":
        return "challenge_required"
    if code == 401 or kind in {"credentials", "browser_login_required"}:
        return "needs_connection"
    if code == 403 or kind in {"browser_access_denied", "browser_account_suspended", "browser_community_banned", "browser_account_mismatch"}:
        return "access_denied"
    return "rate_limited" if kind == "rate_limited" else "error"


def thread_gate(context, parent_id):
    for record in context:
        if record["id"] == record["thread_id"] or record["id"] == parent_id:
            reason = adapters.reddit_target_stop(record)
            if reason:
                return reason
    return None
