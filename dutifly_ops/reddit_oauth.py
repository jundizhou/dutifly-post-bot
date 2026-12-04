"""Official Reddit code flow. Only the controller handles codes and credentials."""
from __future__ import annotations

import base64
from copy import deepcopy
import hmac
import http.client
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import adapters
from .credentials import atomic_write
from .policy import digest, now, reddit_inspection_gate
from .storage import Store

CALLBACK = "/oauth/reddit/callback"
AUTHORIZE = "/oauth/reddit/authorize"
FLOW_COOKIE = "dutifly_reddit_oauth"
FLOW_SECONDS = 600


class OAuthError(ValueError):
    """Fixed diagnostic codes only; never interpolate a remote response."""


def _json_request(request):
    try:
        with adapters._token_request(request, 20) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise OAuthError("invalid_response")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise OAuthError("invalid_response")
        return result
    except OAuthError:
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        raise OAuthError("reddit_request_rejected") from None
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException, ValueError, UnicodeError):
        raise OAuthError("reddit_unavailable") from None


def exchange_code(channel, values, code, redirect_uri, scopes):
    client = values[channel["client_id_env"]]
    secret = values.get(channel.get("client_secret_env", ""), "")
    basic = base64.b64encode((client + ":" + secret).encode()).decode()
    request = urllib.request.Request("https://www.reddit.com/api/v1/access_token",
        data=urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}).encode(),
        headers={"Authorization": "Basic " + basic, "User-Agent": channel["user_agent"],
                 "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    result = _json_request(request)
    def token(value):
        return isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]{1,8192}", value)
    expiry = result.get("expires_in")
    if (not token(result.get("access_token")) or not token(result.get("refresh_token"))
            or str(result.get("token_type", "")).casefold() != "bearer"
            or isinstance(expiry, bool) or not isinstance(expiry, (int, float))
            or not math.isfinite(expiry) or not 0 < expiry <= 86400):
        raise OAuthError("invalid_token_response")
    returned = result.get("scope")
    if not isinstance(returned, str) or set(returned.replace(",", " ").split()) != set(scopes):
        raise OAuthError("scope_mismatch")
    me = _json_request(urllib.request.Request("https://oauth.reddit.com/api/v1/me",
        headers={"Authorization": "Bearer " + result["access_token"], "User-Agent": channel["user_agent"], "Accept": "application/json"}))
    if not isinstance(me.get("name"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", me["name"]):
        raise OAuthError("invalid_identity")
    if adapters.reddit_username(me["name"]) != adapters.reddit_username(channel["account_id"]):
        raise OAuthError("account_mismatch")
    return result["refresh_token"], me["name"]


class RedditOAuth:
    def __init__(self, management):
        self.management = management
        self.origin = None
        self.owner_valid = lambda owner: False
        self.lock = threading.RLock()
        self.flows = {}
        self.last_results = {}

    def configure(self, origin, owner_valid):
        self.origin, self.owner_valid = origin, owner_valid

    def _channel(self, identifier):
        config = self.management._load()
        channel = next((c for c in config["channels"] if c["id"] == identifier and c["platform"] == "reddit"), None)
        if self.management.demo or channel is None:
            raise OAuthError("demo_or_channel_unavailable")
        return config, channel

    def _values(self):
        return {**os.environ, **self.management.vault.environment()}

    def _scopes(self, channel):
        return ["identity", "read"] + (["submit"] if any(a != "read" for a in channel.get("allowed_actions", [])) else [])

    def _gate(self, config, channel, values):
        reasons = []
        if channel.get("transport") == "browser_use":
            return ["browser_transport_uses_browser_session"]
        if not self.origin:
            reasons.append("callback_unconfigured")
        for field in ("client_id_env", "refresh_token_env"):
            if not channel.get(field):
                reasons.append("app_not_configured")
        if not values.get(channel.get("client_id_env", "")):
            reasons.append("client_id_missing")
        if channel.get("client_secret_env") and not values.get(channel["client_secret_env"]):
            reasons.append("client_secret_missing")
        if not channel.get("user_agent"):
            reasons.append("user_agent_missing")
        # Connecting does not activate a channel. API/use approval is still required
        # before exchanging the code and checking the actual Reddit identity.
        metadata = {**channel, "mode": "observe_only"}
        reason = reddit_inspection_gate(config, metadata)
        if reason:
            reasons.append(reason)
        return list(dict.fromkeys(reasons))

    def _app_binding(self, config, channel, values):
        return digest({"version": config["_version"], "channel": channel,
                       "client": values.get(channel.get("client_id_env", "")),
                       "secret": values.get(channel.get("client_secret_env", "")),
                       "previous_refresh": values.get(channel.get("refresh_token_env", ""))})

    def _discard(self, token):
        flow = self.flows.pop(token, None)
        if flow:
            self.management.vault.private_secrets.discard(token)
            self.management.vault.private_secrets.discard(flow["state"])

    def _prune(self):
        for token, flow in list(self.flows.items()):
            if flow["expires"] <= time.monotonic() or not self.owner_valid(flow["owner"]):
                self.last_results[flow["channel_id"]] = {"status": "expired", "at": now()}
                self._discard(token)

    def status(self, config, channel, store):
        values = self._values()
        reasons = ["demo_only"] if self.management.demo else self._gate(config, channel, values)
        row = store.db.execute("SELECT * FROM reddit_connections WHERE credential_name=?", (channel.get("refresh_token_env", ""),)).fetchone()
        connected = bool(row and row["binding_digest"] == adapters.reddit_credential_binding(channel, values)
                         and adapters.reddit_username(row["username"]) == adapters.reddit_username(channel["account_id"]))
        with self.lock:
            self._prune()
            pending = any(f["channel_id"] == channel["id"] for f in self.flows.values())
            last = deepcopy(self.last_results.get(channel["id"]))
        return {"status": "awaiting_authorization" if pending else "connected" if connected else "not_connected",
                "username": row["username"] if connected else None, "connected_at": row["connected_at"] if connected else None,
                "scopes": json.loads(row["scopes_json"]) if connected else self._scopes(channel),
                "requested_scopes": self._scopes(channel),
                "can_connect": not reasons, "blocked_reasons": reasons, "last_result": last,
                "redirect_uri": self.origin + CALLBACK if self.origin else None,
                "app_configured": bool(channel.get("client_id_env") and values.get(channel["client_id_env"])),
                "app_type": "web" if channel.get("client_secret_env") else "installed"}

    def start(self, identifier, owner):
        with self.management.lock:
            config, channel = self._channel(identifier)
            values = self._values()
            reasons = self._gate(config, channel, values)
            if reasons:
                raise OAuthError(reasons[0])
            scopes = self._scopes(channel)
            token, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            flow = {"owner": owner, "state": state, "channel_id": identifier, "expires": time.monotonic() + FLOW_SECONDS,
                    "binding": self._app_binding(config, channel, values), "redirect_uri": self.origin + CALLBACK,
                    "scopes": scopes, "handed_off": False}
        with self.lock:
            self._prune()
            for previous, item in list(self.flows.items()):
                if item["owner"] == owner:
                    self._discard(previous)
            if len(self.flows) >= 32:
                raise OAuthError("too_many_pending_logins")
            self.flows[token] = flow
            self.management.vault.private_secrets.update((token, state))
        return token

    def authorize(self, token, owner):
        with self.lock:
            self._prune()
            flow = self.flows.get(token)
            if not flow or flow["owner"] != owner or flow["handed_off"]:
                raise OAuthError("login_expired")
            flow["handed_off"] = True
            current = dict(flow)
        config, channel = self._channel(current["channel_id"])
        values = self._values()
        if self._gate(config, channel, values) or current["binding"] != self._app_binding(config, channel, values):
            raise OAuthError("configuration_changed")
        return "https://www.reddit.com/api/v1/authorize?" + urllib.parse.urlencode({
            "client_id": values[channel["client_id_env"]], "response_type": "code", "state": current["state"],
            "redirect_uri": current["redirect_uri"], "duration": "permanent", "scope": " ".join(current["scopes"])})

    def cancel(self, identifier, owner):
        with self.lock:
            for token, flow in list(self.flows.items()):
                if flow["channel_id"] == identifier and flow["owner"] == owner:
                    self._discard(token)
            self.last_results[identifier] = {"status": "cancelled", "at": now()}
        return {"ok": True}

    def cancel_owner(self, owner):
        with self.lock:
            for token, flow in list(self.flows.items()):
                if flow["owner"] == owner:
                    self._discard(token)

    def callback(self, token, query):
        if len(query) > 8192:
            raise OAuthError("invalid_callback")
        try:
            params = urllib.parse.parse_qs(query, keep_blank_values=True, max_num_fields=6, strict_parsing=True)
        except ValueError:
            raise OAuthError("invalid_callback") from None
        if set(params) - {"state", "code", "error"} or any(len(v) != 1 for v in params.values()):
            raise OAuthError("invalid_callback")
        state = params.get("state", [""])[0]
        with self.lock:
            self._prune()
            flow = self.flows.get(token)
            if not flow or not flow["handed_off"] or not hmac.compare_digest(state.encode(), flow["state"].encode()):
                raise OAuthError("invalid_state")
            flow = dict(flow)
            self._discard(token)  # A code or denial can be processed only once.
        identifier = flow["channel_id"]
        try:
            if "error" in params:
                raise OAuthError("cancelled" if params["error"][0] == "access_denied" else "authorization_failed")
            code = params.get("code", [""])[0]
            if not re.fullmatch(r"[\x21-\x7e]{1,2048}", code):
                raise OAuthError("invalid_callback")
            with self.management.lock:
                config, channel = self._channel(identifier)
                values = self._values()
                if self._gate(config, channel, values) or flow["binding"] != self._app_binding(config, channel, values):
                    raise OAuthError("configuration_changed")
            refresh, username = exchange_code(channel, values, code, flow["redirect_uri"], flow["scopes"])
            with self.management.lock, self.management.vault.lock:
                current_config, current_channel = self._channel(identifier)
                current_values = self._values()
                if (not self.owner_valid(flow["owner"]) or self._gate(current_config, current_channel, current_values)
                        or flow["binding"] != self._app_binding(current_config, current_channel, current_values)):
                    raise OAuthError("configuration_changed")
                old = self.management.vault._read()
                store = Store(current_config["database"])
                try:
                    with store.transaction():
                        self.management.vault.put(channel["refresh_token_env"], refresh)
                        binding = adapters.reddit_credential_binding(current_channel, self._values())
                        store.db.execute("INSERT OR REPLACE INTO reddit_connections VALUES(?,?,?,?,?)",
                                         (channel["refresh_token_env"], binding, username, json.dumps(flow["scopes"]), now()))
                        store.event("reddit_connected", {"username": username, "scopes": flow["scopes"], "channel_mode": current_channel["mode"], "scheduler_started": False}, identifier)
                except Exception:
                    atomic_write(self.management.vault.path, json.dumps(old).encode())
                    raise OAuthError("storage_failed") from None
                finally:
                    store.close()
            with self.lock:
                self.last_results[identifier] = {"status": "connected", "at": now()}
            return "connected"
        except OAuthError as exc:
            with self.lock:
                self.last_results[identifier] = {"status": str(exc), "at": now()}
            raise

    def close(self):
        with self.lock:
            for token in list(self.flows):
                self._discard(token)
