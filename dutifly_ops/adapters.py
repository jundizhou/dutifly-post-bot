"""Small, explicit read-only adapters. Nothing here submits content to a platform.

GitHub IDs are GraphQL node IDs; Reddit IDs are fullnames (t3_ / t1_).
Read pagination must finish within max_pages or raises AdapterError instead of
presenting an incomplete history as complete.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

_REDDIT_TOKENS = {}


def reddit_credential_fields(channel):
    if channel.get("transport") == "browser_use":
        return ()
    return ("client_id_env", "client_secret_env", "refresh_token_env") if channel.get("refresh_token_env") else ("token_env",)


def reddit_credential_binding(channel, values=None):
    """Bind cached identity to credentials without storing credential values."""
    values = os.environ if values is None else values
    if channel.get("transport") == "browser_use":
        return hashlib.sha256(json.dumps(["browser_use", channel.get("browser_cdp_url"), channel.get("account_id")]).encode()).hexdigest()
    material = [(field, channel.get(field), values.get(channel.get(field, ""), ""))
                for field in reddit_credential_fields(channel) if channel.get(field)]
    return hashlib.sha256(json.dumps(material).encode()).hexdigest()


def credentials_present(channel):
    if channel.get("transport") == "browser_use":
        # A configured endpoint is not proof of login; inspection/write verify DOM identity.
        return bool(channel.get("browser_cdp_url"))
    required = ("client_id_env", "refresh_token_env") if channel.get("refresh_token_env") else ("token_env",)
    if not all(os.environ.get(channel.get(field, "")) for field in required):
        return False
    return not channel.get("client_secret_env") or bool(os.environ.get(channel["client_secret_env"]))


class _NoTokenRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        raise urllib.error.HTTPError(request.full_url, code, "OAuth redirect rejected", headers, fp)


def _token_request(request, timeout):
    return urllib.request.build_opener(_NoTokenRedirect()).open(request, timeout=timeout)


def _reddit_access_token(channel):
    if not channel.get("refresh_token_env"):
        return os.environ[channel["token_env"]]
    from .policy import reddit_inspection_gate
    reason = reddit_inspection_gate({}, channel)
    if reason:
        raise AdapterError(reason, kind="authority_blocked")
    client = os.environ[channel["client_id_env"]]
    secret = os.environ.get(channel.get("client_secret_env", ""), "")
    refresh = os.environ[channel["refresh_token_env"]]
    cache_key = hashlib.sha256(json.dumps([client, secret, refresh]).encode()).hexdigest()
    cached = _REDDIT_TOKENS.get(cache_key)
    if cached and cached[1] > time.monotonic() + 30:
        return cached[0]
    import base64
    request = urllib.request.Request("https://www.reddit.com/api/v1/access_token",
        data=urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh}).encode(),
        headers={"Authorization": "Basic " + base64.b64encode((client + ":" + secret).encode()).decode(),
                 "User-Agent": channel["user_agent"], "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with _token_request(request, min(float(channel.get("timeout_seconds", 20)), 20)) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        kind = "rate_limited" if exc.code == 429 else "credentials" if exc.code in {400, 401, 403} else "oauth_error"
        code, retry_after = exc.code, exc.headers.get("Retry-After") if exc.headers else None
        exc.close()
        raise AdapterError("Reddit OAuth refresh failed", kind=kind, status_code=code, retry_after=retry_after) from None
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException, ValueError, UnicodeError):
        raise AdapterError("Reddit OAuth refresh unavailable", kind="oauth_error") from None
    if isinstance(result, dict) and result.get("error") == "invalid_grant":
        raise AdapterError("Reddit connection requires a new refresh credential", kind="credentials", status_code=401)
    if not isinstance(result, dict) or not isinstance(result.get("access_token"), str) or not re.fullmatch(r"[\x21-\x7e]{1,8192}", result["access_token"]) or str(result.get("token_type", "")).casefold() != "bearer" or isinstance(result.get("expires_in"), bool) or not isinstance(result.get("expires_in"), (int, float)) or not 0 < result["expires_in"] <= 86400:
        raise AdapterError("Invalid Reddit OAuth token response", kind="oauth_error")
    _REDDIT_TOKENS[cache_key] = (result["access_token"], time.monotonic() + result["expires_in"])
    return result["access_token"]


class AdapterError(RuntimeError):
    """Explicit configuration/read failure; messages never contain credentials."""

    def __init__(self, message, *, kind="read_error", status_code=None,
                 retry_after=None, partial_records=None):
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retry_after = retry_after
        self.partial_records = partial_records or []


def _utc(value=None):
    if value is None:
        value = dt.datetime.now(dt.timezone.utc)
    elif isinstance(value, (int, float)):
        value = dt.datetime.fromtimestamp(value, dt.timezone.utc)
    elif isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise AdapterError("Invalid source timestamp", kind="invalid_response") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _cfg(channel):
    if not isinstance(channel, dict) or channel.get("platform") not in {"mock", "github", "reddit"}:
        raise AdapterError("Unsupported platform", kind="configuration")
    for key, default, maximum in (("max_pages", 10, 1000), ("page_size", 100, 100)):
        value = channel.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise AdapterError(f"Invalid {key}", kind="configuration")
    timeout = channel.get("timeout_seconds", 20)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise AdapterError("Invalid timeout_seconds", kind="configuration")
    if channel["platform"] == "mock":
        if not channel.get("fixture_path") or not channel.get("outbox_path"):
            raise AdapterError("Mock fixture_path and outbox_path are required", kind="configuration")
        return
    if channel.get("transport") == "browser_use":
        from .reddit_browser import validate_browser_channel
        validate_browser_channel(channel)
        return
    account = channel.get("account_id")
    token_env = channel.get("token_env")
    from .credentials import credential_name_allowed
    for field in ("token_env", "client_id_env", "client_secret_env", "refresh_token_env"):
        if field in channel and not credential_name_allowed(channel[field]):
            raise AdapterError("Invalid platform credential reference", kind="configuration")
    if channel.get("refresh_token_env") and (channel["platform"] != "reddit" or not channel.get("client_id_env")):
        raise AdapterError("Reddit OAuth requires client_id_env and refresh_token_env", kind="configuration")
    if not isinstance(account, str) or not account.strip():
        raise AdapterError("Configured account_id is required", kind="configuration")
    if not channel.get("refresh_token_env") and (not isinstance(token_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env)):
        raise AdapterError("token_env must name an environment variable", kind="configuration")
    if not credentials_present(channel):
        raise AdapterError("Configured token environment variable is empty", kind="credentials")
    if channel["platform"] == "github":
        if not all(isinstance(channel.get(k), str) and re.fullmatch(r"[A-Za-z0-9_.-]+", channel[k]) for k in ("owner", "repo")):
            raise AdapterError("GitHub owner and repo are required", kind="configuration")
        numbers = channel.get("discussion_numbers")
        if numbers is not None and (not isinstance(numbers, list) or not numbers or any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in numbers)):
            raise AdapterError("discussion_numbers must be positive integers", kind="configuration")
        if numbers is None and channel.get("discover") is not True:
            raise AdapterError("Set discussion_numbers or discover=true for the configured repository", kind="configuration")
    else:
        if not isinstance(channel.get("subreddit"), str) or not re.fullmatch(r"[A-Za-z0-9_]+", channel["subreddit"]):
            raise AdapterError("A single subreddit is required", kind="configuration")
        if not isinstance(channel.get("user_agent"), str) or not channel["user_agent"].strip():
            raise AdapterError("Reddit user_agent is required", kind="configuration")
        if "keywords" in channel and (not isinstance(channel["keywords"], list) or any(not isinstance(k, str) or not k.strip() for k in channel["keywords"])):
            raise AdapterError("Reddit keywords must be nonempty strings", kind="configuration")
        if "search_query" in channel and (not isinstance(channel["search_query"], str) or not channel["search_query"].strip()):
            raise AdapterError("Reddit search_query must be a nonempty string", kind="configuration")
        if not channel.get("post_ids") and not channel.get("search_query") and not channel.get("keywords"):
            raise AdapterError("Configure Reddit post_ids, search_query, or keywords", kind="configuration")
        if "post_ids" in channel and (not isinstance(channel["post_ids"], list) or any(not isinstance(p, str) or not re.fullmatch(r"(?:t3_)?[A-Za-z0-9]+", p) for p in channel["post_ids"])):
            raise AdapterError("Invalid Reddit post_ids", kind="configuration")


def _request(channel, url, *, query=None):
    """Read-only request. A JSON body is sent only for GitHub GraphQL queries."""
    headers = {"Accept": "application/json", "User-Agent": channel.get("user_agent", "dutifly-ops/1.0")}
    token = _reddit_access_token(channel) if channel["platform"] == "reddit" else os.environ[channel["token_env"]]
    headers["Authorization"] = "Bearer " + token
    data = None
    if query is not None:
        data = json.dumps(query).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=channel.get("timeout_seconds", 20)) as response:
            raw = response.read()
        return json.loads(raw)
    except urllib.error.HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        kind = "rate_limited" if exc.code == 429 else "http_error"
        raise AdapterError(f"Platform HTTP {exc.code}", kind=kind, status_code=exc.code, retry_after=retry_after) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        raise AdapterError("Platform network request failed", kind="network_error") from None
    except (ValueError, UnicodeError):
        raise AdapterError("Platform returned invalid JSON", kind="invalid_response") from None


def _order(records):
    return sorted({r["id"]: r for r in records}.values(), key=lambda r: (dt.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")), r["id"]))


def _since(records, since):
    if since is None:
        return records
    cutoff = dt.datetime.fromisoformat(_utc(since).replace("Z", "+00:00"))
    return [r for r in records if dt.datetime.fromisoformat(r["updated_at"].replace("Z", "+00:00")) >= cutoff]


def _limit(records):
    raise AdapterError("History exceeds configured max_pages; read is incomplete", kind="pagination_limit", partial_records=_order(records))


# Mock: the outbox holds synthetic records of replies the operator "posted" by hand.
def _mock_fixture(channel):
    try:
        with open(channel["fixture_path"], encoding="utf-8") as stream:
            fixture = json.load(stream)
        if not isinstance(fixture, dict) or not isinstance(fixture.get("sources"), list) or not isinstance(fixture.get("threads", {}), dict):
            raise ValueError
        return fixture
    except (OSError, ValueError, TypeError):
        raise AdapterError("Cannot read mock fixture", kind="fixture_error") from None


def _mock_outbox(channel):
    path = Path(channel["outbox_path"])
    if not path.exists():
        return []
    try:
        with path.open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream if line.strip()]
        if any(not isinstance(r, dict) or not isinstance(r.get("record"), dict) for r in rows):
            raise ValueError
        return rows
    except (OSError, ValueError, TypeError):
        raise AdapterError("Cannot read complete mock outbox", kind="outbox_error") from None


def _mock_records(channel):
    fixture = _mock_fixture(channel)
    records = list(fixture["sources"])
    for thread in fixture.get("threads", {}).values():
        records.extend(thread)
    records.extend(row["record"] for row in _mock_outbox(channel))
    own = str(channel.get("account_id", "mock-bot")).casefold()
    return _order([{**record, "is_own": str(record["author_id"]).casefold() == own} for record in records])


# GitHub Discussions. Root nodes and every comment/reply page are read separately.
_GH_FIELDS = "id body createdAt updatedAt url author { login }"
_GH_DISCUSSION = _GH_FIELDS + " title number repository { name owner { login } }"


def _gh(channel, query, variables):
    if query.lstrip().startswith("mutation"):
        raise AdapterError("GitHub mutations are not supported; publish drafts by hand", kind="configuration")
    result = _request(channel, "https://api.github.com/graphql", query={"query": query, "variables": variables})
    if not isinstance(result, dict):
        raise AdapterError("Invalid GitHub response", kind="invalid_response")
    if result.get("errors"):
        # Never expose upstream messages: they can contain request fragments.
        extensions = [e.get("extensions", {}) for e in result["errors"] if isinstance(e, dict)]
        limited = any(e.get("type") == "RATE_LIMITED" or e.get("code") == "RATE_LIMITED" for e in extensions) or any(e.get("type") == "RATE_LIMITED" for e in result["errors"] if isinstance(e, dict))
        raise AdapterError("GitHub rate limit" if limited else "GitHub GraphQL error", kind="rate_limited" if limited else "graphql_error")
    if not isinstance(result.get("data"), dict):
        raise AdapterError("GitHub response lacks data", kind="invalid_response")
    return result["data"]


def _gh_scope(channel, discussion):
    repo = discussion.get("repository", {})
    if str(repo.get("name", "")).casefold() != channel["repo"].casefold() or str(repo.get("owner", {}).get("login", "")).casefold() != channel["owner"].casefold():
        raise AdapterError("GitHub target is outside configured repository", kind="invalid_target")
    numbers = channel.get("discussion_numbers")
    if numbers is not None and discussion.get("number") not in numbers:
        raise AdapterError("GitHub discussion is outside configured numbers", kind="invalid_target")


def _gh_target(channel, target):
    if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_=-]+", target):
        raise AdapterError("Invalid GitHub node ID", kind="invalid_target")
    query = "query($id:ID!){node(id:$id){__typename ... on Discussion{" + _GH_DISCUSSION + "} ... on DiscussionComment{id replyTo{id} discussion{" + _GH_DISCUSSION + "}}}}"
    node = _gh(channel, query, {"id": target}).get("node")
    if not isinstance(node, dict):
        raise AdapterError("GitHub target does not exist", kind="invalid_target")
    if node.get("__typename") == "Discussion":
        discussion, reply_to = node, None
    elif node.get("__typename") == "DiscussionComment":
        discussion = node.get("discussion") or {}
        # GitHub only supports one reply level. Keep the API's actual parent.
        reply_to = (node.get("replyTo") or {}).get("id") or node["id"]
    else:
        raise AdapterError("GitHub target is not a Discussion or DiscussionComment", kind="invalid_target")
    _gh_scope(channel, discussion)
    return discussion, reply_to


def _gh_record(channel, node, thread_id, parent_id=""):
    author = (node.get("author") or {}).get("login", "")
    text = node.get("body", "")
    if not parent_id and node.get("title"):
        text = node["title"] + "\n\n" + text
    return {"id": node["id"], "thread_id": thread_id, "parent_id": parent_id, "author_id": author,
            "url": node.get("url", ""), "text": text, "created_at": _utc(node["createdAt"]),
            "updated_at": _utc(node.get("updatedAt") or node["createdAt"]), "is_own": author.casefold() == channel["account_id"].casefold()}


def _gh_connection(channel, node_id, field, records):
    cursor = None
    for _ in range(channel.get("max_pages", 10)):
        query = "query($id:ID!,$first:Int!,$after:String){node(id:$id){... on " + ("Discussion" if field == "comments" else "DiscussionComment") + "{" + field + "(first:$first,after:$after){nodes{" + _GH_FIELDS + "} pageInfo{hasNextPage endCursor}}}}}"
        node = _gh(channel, query, {"id": node_id, "first": channel.get("page_size", 100), "after": cursor}).get("node")
        connection = node.get(field) if isinstance(node, dict) else None
        if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list) or not isinstance(connection.get("pageInfo"), dict):
            raise AdapterError("Invalid GitHub page", kind="invalid_response", partial_records=records)
        yield connection["nodes"]
        if not connection["pageInfo"].get("hasNextPage"):
            return
        cursor = connection["pageInfo"].get("endCursor")
        if not cursor:
            raise AdapterError("GitHub pagination cursor missing", kind="invalid_response", partial_records=records)
    _limit(records)


def _gh_thread(channel, discussion):
    _gh_scope(channel, discussion)
    thread_id = discussion["id"]
    records = [_gh_record(channel, discussion, thread_id)]
    for comments in _gh_connection(channel, thread_id, "comments", records):
        for comment in comments:
            records.append(_gh_record(channel, comment, thread_id, thread_id))
            for replies in _gh_connection(channel, comment["id"], "replies", records):
                records.extend(_gh_record(channel, reply, thread_id, comment["id"]) for reply in replies)
    return _order(records)


def _gh_load(channel):
    discussions = []
    if channel.get("discussion_numbers") is not None:
        query = "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){discussion(number:$number){" + _GH_DISCUSSION + "}}}"
        for number in channel["discussion_numbers"]:
            repo = _gh(channel, query, {"owner": channel["owner"], "repo": channel["repo"], "number": number}).get("repository")
            discussion = repo.get("discussion") if isinstance(repo, dict) else None
            if not discussion:
                raise AdapterError("Configured GitHub discussion does not exist", kind="invalid_target")
            discussions.append(discussion)
    else:
        cursor = None
        for _ in range(channel.get("max_pages", 10)):
            query = "query($owner:String!,$repo:String!,$first:Int!,$after:String){repository(owner:$owner,name:$repo){discussions(first:$first,after:$after,orderBy:{field:UPDATED_AT,direction:DESC}){nodes{" + _GH_DISCUSSION + "} pageInfo{hasNextPage endCursor}}}}"
            repo = _gh(channel, query, {"owner": channel["owner"], "repo": channel["repo"], "first": channel.get("page_size", 100), "after": cursor}).get("repository")
            connection = repo.get("discussions") if isinstance(repo, dict) else None
            if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
                raise AdapterError("Invalid GitHub discussion page", kind="invalid_response")
            discussions.extend(connection["nodes"])
            if not connection.get("pageInfo", {}).get("hasNextPage"):
                break
            cursor = connection["pageInfo"].get("endCursor")
            if not cursor:
                raise AdapterError("GitHub pagination cursor missing", kind="invalid_response")
        else:
            _limit([_gh_record(channel, d, d["id"]) for d in discussions])
    records = []
    for discussion in discussions:
        records.extend(_gh_thread(channel, discussion))
    return _order(records)


# Reddit OAuth API. /api/morechildren completes the initial comment tree.
def reddit_username(value):
    value = str(value).strip()
    return (value[2:] if value[:2].casefold() == "u/" else value).casefold()


def inspect_reddit(channel):
    if channel.get("transport") == "browser_use":
        from .reddit_browser import call
        return call(channel, "inspect")
    """Read only the configured OAuth identity, community metadata and rules."""
    _cfg(channel)
    if channel["platform"] != "reddit":
        raise AdapterError("Reddit inspection requires a Reddit channel", kind="configuration")
    me = _reddit(channel, "/api/v1/me")
    about = _reddit(channel, "/r/" + channel["subreddit"] + "/about.json")
    rules = _reddit(channel, "/r/" + channel["subreddit"] + "/about/rules.json")
    data = about.get("data") if isinstance(about, dict) else None
    if not isinstance(me, dict) or not isinstance(me.get("name"), str) or not me["name"].strip() or not isinstance(data, dict) or str(data.get("display_name", "")).casefold() != channel["subreddit"].casefold() or not isinstance(rules, dict) or not isinstance(rules.get("rules"), list) or len(rules["rules"]) > 100:
        raise AdapterError("Invalid Reddit identity/community/rules response", kind="invalid_response")
    normalized = []
    for rule in rules["rules"]:
        if not isinstance(rule, dict) or not isinstance(rule.get("short_name"), str) or not isinstance(rule.get("description", ""), str):
            raise AdapterError("Invalid Reddit community rule", kind="invalid_response")
        normalized.append({"name": rule["short_name"][:300], "description": rule.get("description", "")[:8000], "applies_to": str(rule.get("kind", "all"))[:100]})
    return {"account": {"username": me["name"][:100], "created_at": _utc(me["created_utc"]) if isinstance(me.get("created_utc"), (int, float)) else None,
                        "link_karma": me.get("link_karma") if isinstance(me.get("link_karma"), int) else None,
                        "comment_karma": me.get("comment_karma") if isinstance(me.get("comment_karma"), int) else None,
                        "is_suspended": me.get("is_suspended") if isinstance(me.get("is_suspended"), bool) else None},
            "community": {"name": data["display_name"], "url": "https://www.reddit.com/r/" + channel["subreddit"] + "/",
                          "rules_url": "https://www.reddit.com/r/" + channel["subreddit"] + "/about/rules/",
                          "description": str(data.get("description", ""))[:16000], "subreddit_type": data.get("subreddit_type"),
                          "user_is_banned": data.get("user_is_banned") if isinstance(data.get("user_is_banned"), bool) else None,
                          "quarantine": data.get("quarantine") if isinstance(data.get("quarantine"), bool) else None}, "rules": normalized}


def reddit_target_stop(data):
    if data.get("locked") is True:
        return "reddit_thread_locked"
    if data.get("archived") is True:
        return "reddit_thread_archived"
    if data.get("removed_by_category") or data.get("removed") is True or data.get("deleted") is True or data.get("body") in {"[deleted]", "[removed]"} or data.get("selftext") in {"[deleted]", "[removed]"}:
        return "reddit_target_removed"
    return None


def _reddit(channel, path, params=None):
    url = "https://oauth.reddit.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return _request(channel, url)


def _reddit_scope(channel, data):
    if str(data.get("subreddit", "")).casefold() != channel["subreddit"].casefold():
        raise AdapterError("Reddit target is outside configured subreddit", kind="invalid_target")
    if channel.get("post_ids"):
        allowed = {p if p.startswith("t3_") else "t3_" + p for p in channel["post_ids"]}
        post_id = data.get("link_id") or data.get("name")
        if post_id not in allowed:
            raise AdapterError("Reddit target is outside configured post_ids", kind="invalid_target")


def _reddit_record(channel, data, *, root=False):
    _reddit_scope(channel, data)
    author = data.get("author", "")
    created = _utc(data["created_utc"])
    permalink = data.get("permalink", "")
    url = "https://www.reddit.com" + permalink if permalink.startswith("/") else permalink
    return {"id": data["name"], "thread_id": data["name"] if root else data["link_id"],
            "parent_id": "" if root else data["parent_id"], "author_id": author, "url": url,
            "text": ((data.get("title", "") + "\n\n" + data.get("selftext", "")) if root else data.get("body", "")),
            "created_at": created, "updated_at": _utc(data["edited"]) if data.get("edited") else created,
            "is_own": reddit_username(author) == reddit_username(channel["account_id"]),
            "locked": data.get("locked") is True, "archived": data.get("archived") is True,
            "removed": reddit_target_stop(data) == "reddit_target_removed"}


def _reddit_thread(channel, thread_id):
    if not isinstance(thread_id, str) or not re.fullmatch(r"(?:t3_)?[A-Za-z0-9]+", thread_id):
        raise AdapterError("Invalid Reddit thread ID", kind="invalid_target")
    post_id = thread_id.removeprefix("t3_")
    result = _reddit(channel, "/comments/" + post_id + ".json", {"limit": channel.get("page_size", 100), "depth": 10, "raw_json": 1, "sort": "new"})
    try:
        root = result[0]["data"]["children"][0]["data"]
        children = result[1]["data"]["children"]
        if root["name"] != "t3_" + post_id:
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError):
        raise AdapterError("Invalid Reddit thread response", kind="invalid_response") from None
    records = [_reddit_record(channel, root, root=True)]
    pending = []
    deferred = []

    def visit(things):
        for thing in things:
            data = thing.get("data", {})
            if thing.get("kind") == "t1":
                records.append(_reddit_record(channel, data))
                replies = data.get("replies")
                if isinstance(replies, dict):
                    visit(replies.get("data", {}).get("children", []))
            elif thing.get("kind") == "more":
                ids = data.get("children", [])
                if ids:
                    pending.extend(ids)
                else:
                    # An empty child list (including count=0) can mark
                    # "continue this thread", not a completed comment tree.
                    deferred.append(data)

    visit(children)
    pages, requested = 1, set()
    while pending:
        if pages >= channel.get("max_pages", 10):
            _limit(records)
        batch = []
        while pending and len(batch) < 100:
            child = pending.pop(0)
            if child not in requested:
                requested.add(child)
                batch.append(child)
        if not batch:
            break
        response = _reddit(channel, "/api/morechildren.json", {"api_type": "json", "link_id": root["name"], "children": ",".join(batch), "raw_json": 1, "sort": "new"})
        pages += 1
        try:
            if response["json"].get("errors"):
                raise ValueError
            things = response["json"]["data"]["things"]
            if not isinstance(things, list):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise AdapterError("Invalid Reddit morechildren response", kind="invalid_response", partial_records=records) from None
        before = {r["id"] for r in records}
        visit(things)
        if not all("t1_" + child in {r["id"] for r in records} - before for child in batch):
            deferred.append({"missing": batch})
    if deferred:
        raise AdapterError("Reddit omitted comment history; read is incomplete", kind="partial_history", partial_records=_order(records))
    return _order(records)


def _reddit_load(channel):
    post_ids = channel.get("post_ids")
    if not post_ids:
        query = channel.get("search_query") or " OR ".join('"' + k.replace('"', '') + '"' for k in channel["keywords"])
        post_ids, cursor = [], None
        for _ in range(channel.get("max_pages", 10)):
            params = {"q": query, "restrict_sr": "on", "sort": "new", "t": "all", "limit": channel.get("page_size", 100), "raw_json": 1}
            if cursor:
                params["after"] = cursor
            result = _reddit(channel, "/r/" + channel["subreddit"] + "/search.json", params)
            try:
                data = result["data"]
                for thing in data["children"]:
                    if thing["kind"] == "t3":
                        _reddit_scope(channel, thing["data"])
                        post_ids.append(thing["data"]["name"])
                cursor = data.get("after")
            except (KeyError, TypeError):
                raise AdapterError("Invalid Reddit search response", kind="invalid_response") from None
            if not cursor:
                break
        else:
            _limit([])
    records = []
    for post_id in dict.fromkeys(post_ids):
        records.extend(_reddit_thread(channel, post_id))
    return _order(records)


def load_sources(channel: dict, since: str | None = None) -> list[dict]:
    _cfg(channel)
    if channel.get("transport") == "browser_use":
        from .reddit_browser import call
        return _since(call(channel, "sources"), since)
    platform = channel["platform"]
    records = _mock_records(channel) if platform == "mock" else _gh_load(channel) if platform == "github" else _reddit_load(channel)
    return _since(records, since)


def fetch_thread(channel: dict, thread_id: str) -> list[dict]:
    _cfg(channel)
    if channel.get("transport") == "browser_use":
        from .reddit_browser import call
        return call(channel, "thread", thread_id=thread_id)
    if channel["platform"] == "mock":
        records = [r for r in _mock_records(channel) if r["thread_id"] == thread_id]
        if not records:
            raise AdapterError("Unknown mock thread", kind="invalid_target")
        return records
    if channel["platform"] == "github":
        discussion, _ = _gh_target(channel, thread_id)
        return _gh_thread(channel, discussion)
    return _reddit_thread(channel, thread_id)
