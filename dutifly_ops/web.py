"""Loopback-only HTTP console for one local operator, using the standard library."""
from __future__ import annotations

import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import CookieError, SimpleCookie
import ipaddress
import json
import mimetypes
from pathlib import Path
import secrets
import socket
import threading
import time
from urllib.parse import unquote, urlencode, urlsplit

from .management import APIError, Management
from .credentials import controller_access_key, post_report_token
from .policy import ConfigError
from .reddit_oauth import AUTHORIZE, CALLBACK, FLOW_COOKIE, FLOW_SECONDS, OAuthError

MAX_BODY_BYTES = 262144
CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def session_token(self, cookie):
        try:
            parsed = SimpleCookie()
            parsed.load(cookie or "")
            token = parsed["dutifly_session"].value if "dutifly_session" in parsed else None
        except CookieError:
            return None
        with self.session_lock:
            expired = [key for key, session in self.sessions.items() if session["expires_at"] <= time.monotonic()]
            for key in expired:
                self.sessions.pop(key, None)
                self.management.vault.private_secrets.discard(key)
            return token if token in self.sessions else None

    def new_session(self):
        with self.session_lock:
            while len(self.sessions) >= 32:
                oldest = min(self.sessions, key=lambda key: self.sessions[key]["expires_at"])
                self.sessions.pop(oldest)
                self.management.vault.private_secrets.discard(oldest)
            token = secrets.token_urlsafe(32)
            self.sessions[token] = {"expires_at": time.monotonic() + 43200, "csrf_token": secrets.token_urlsafe(32)}
            self.management.vault.private_secrets.add(token)
            return token

    def server_close(self):
        try:
            if getattr(self, "robot_scheduler", None):
                self.robot_scheduler.shutdown()
            self.management.reddit_oauth.close()
            self.management.supervisor.shutdown()
        finally:
            super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "DutiflyConsole"
    sys_version = ""

    def log_message(self, format, *args):
        # Request bodies, query strings and untrusted exception text never reach logs.
        pass

    def _send(self, status, content, content_type="application/json; charset=utf-8", *, head=False, cookie=None, location=None):
        if not isinstance(content, bytes):
            content = json.dumps(content, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        if location is not None:
            self.send_header("Location", location)
        self.end_headers()
        if not head:
            self.wfile.write(content)

    def _error(self, error):
        self._send(error.status, {"error": {"code": error.code, "message": error.message}})

    def _security(self, mutation, *, oauth_callback=False):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            raise APIError("unsafe_host", "a single allowed Host header is required", 403)
        host = hosts[0]
        try:
            parsed = urlsplit("http://" + host)
            valid = (parsed.hostname in self.server.allowed_hostnames and (parsed.port or 80) == self.server.server_port and not parsed.username and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise APIError("unsafe_host", "Host is outside the loopback console allowlist", 403)
        if not oauth_callback and self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            raise APIError("cross_site", "cross-site console requests are rejected", 403)
        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1:
            raise APIError("unsafe_origin", "a single same-origin Origin header is required", 403)
        origin = origins[0] if origins else None
        if origin is not None and origin != "http://" + host and not (oauth_callback and origin == "https://www.reddit.com"):
            raise APIError("unsafe_origin", "Origin must match this console", 403)
        if mutation:
            if origin is None:
                raise APIError("unsafe_origin", "same-origin Origin is required for mutations", 403)

    def _csrf(self):
        supplied = self.headers.get("X-CSRF-Token", "")
        expected = self._csrf_token()
        if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("ascii")):
            raise APIError("csrf_failed", "a valid X-CSRF-Token is required", 403)

    def _csrf_token(self):
        token = self._session()
        with self.server.session_lock:
            session = self.server.sessions.get(token)
            if session is None:
                raise APIError("authentication_required", "console session has expired", 401)
            return session["csrf_token"]

    def _session(self):
        token = self.server.session_token(self.headers.get("Cookie"))
        if token is None:
            raise APIError("authentication_required", "unlock this console with its local access key", 401)
        return token

    def _login(self, body):
        supplied = body.get("access_key")
        if set(body) != {"access_key"} or not isinstance(supplied, str) or len(supplied) > 128:
            raise APIError("validation_error", "session request needs only a local access_key")
        if not hmac.compare_digest(supplied.encode("utf-8"), self.server.access_key.encode("ascii")):
            raise APIError("authentication_failed", "local console access key is invalid", 401)
        token = self.server.new_session()
        self._send(200, {"ok": True}, cookie=f"dutifly_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200")

    def _logout(self):
        token = self._session()
        self.server.management.reddit_oauth.cancel_owner(token)
        with self.server.session_lock:
            self.server.sessions.pop(token, None)
            self.server.management.vault.private_secrets.discard(token)
        self._send(200, {"ok": True}, cookie="dutifly_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")

    def _flow_cookie(self):
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get("Cookie", ""))
            return cookie[FLOW_COOKIE].value if FLOW_COOKIE in cookie else ""
        except CookieError:
            return ""

    def _oauth_callback(self):
        # Reddit's top-level redirect cannot carry the console's Strict cookie.
        # A short-lived Lax cookie binds this browser to its state and live owner
        # session. No API authentication or CSRF boundary is relaxed.
        oauth = self.server.management.reddit_oauth
        with oauth.lock:
            identifier = oauth.flows.get(self._flow_cookie(), {}).get("channel_id")
        try:
            result = oauth.callback(self._flow_cookie(), urlsplit(self.path).query)
        except OAuthError as exc:
            result = str(exc)
        except Exception:
            result = "connection_failed"
        cookie = None if result in {"invalid_state", "invalid_callback"} else f"{FLOW_COOKIE}=; HttpOnly; SameSite=Lax; Path=/oauth/reddit; Max-Age=0"
        fragment = {"reddit_oauth": result}
        if identifier:
            fragment["reddit_channel"] = identifier
        # A redirect chain keeps Sec-Fetch-Site=cross-site for the next document.
        # Load a tiny local document first; its external same-origin script starts
        # a fresh navigation. The normal console/API protections remain strict.
        target = "/#" + urlencode(fragment)
        page = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<title>返回运营管理台</title><script src="/oauth-return.js" defer></script>'
                '<body><main><h1>正在返回运营管理台</h1><p>授权结果已处理。</p>'
                '<a id="oauth-return" href="' + html.escape(target, quote=True) + '">返回管理台</a>'
                '</main></body></html>')
        self._send(200, page.encode(), "text/html; charset=utf-8", cookie=cookie)

    def _path(self):
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
            raise APIError("invalid_path", "invalid request path")
        path = unquote(parsed.path)
        if "\x00" in path or "\\" in path or ".." in path.split("/"):
            raise APIError("invalid_path", "path traversal is rejected", 403)
        return path

    def _body(self):
        if self.headers.get("Transfer-Encoding"):
            raise APIError("invalid_body", "transfer encoding is unsupported")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            raise APIError("invalid_body", "multiple content lengths are rejected")
        try:
            length = int(lengths[0]) if lengths else 0
        except ValueError:
            raise APIError("invalid_body", "invalid Content-Length") from None
        if length < 0:
            raise APIError("invalid_body", "invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise APIError("body_too_large", "JSON body exceeds the console limit", 413)
        if length == 0:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise APIError("unsupported_media_type", "Content-Type must be application/json", 415)
        def invalid_constant(value):
            raise ValueError("non-finite number")
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON field")
                result[key] = value
            return result
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"), parse_constant=invalid_constant, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            raise APIError("invalid_json", "request must contain a valid JSON object") from None
        if not isinstance(body, dict):
            raise APIError("invalid_json", "request must contain a JSON object")
        return body

    def _get(self, path, head=False):
        management = self.server.management
        if path == "/api/bootstrap":
            return self._send(200, management.bootstrap(self._csrf_token()), head=head)
        if path == "/api/state":
            return self._send(200, management.state(), head=head)
        if path == "/api/robots":
            return self._send(200, management.robot("list"), head=head)
        robot_parts = path.strip("/").split("/")
        if len(robot_parts) == 3 and robot_parts[:2] == ["api", "robots"]:
            return self._send(200, management.robot(robot_id=robot_parts[2]), head=head)
        if path == "/api/robot":
            return self._send(200, management.robot(), head=head)
        if path == "/api/robot/dingtalk":
            return self._send(200, management.robot("dingtalk"), head=head)
        if path == "/api/robot/tasks":
            return self._send(200, management.robot("tasks"), head=head)
        parts = path.strip("/").split("/")
        if path == "/api/codex/reply-tasks":
            return self._send(200, management.codex_reply_tasks("GET"), head=head)
        if path == "/api/codex/browser-tasks":
            return self._send(200, management.codex_browser_tasks("GET"), head=head)
        if len(parts) == 3 and parts[:2] == ["api", "conversations"] and parts[2].isdigit():
            return self._send(200, management.conversation(int(parts[2])), head=head)
        if path == "/api" or path.startswith("/api/"):
            raise APIError("not_found", "API endpoint not found", 404)
        relative = "index.html" if path == "/" else path.lstrip("/")
        target = (self.server.static_root / relative).resolve()
        if not target.is_relative_to(self.server.static_root) or not target.is_file():
            raise APIError("not_found", "static file not found", 404)
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return self._send(200, target.read_bytes(), mime + ("; charset=utf-8" if mime.startswith("text/") or mime == "application/javascript" else ""), head=head)

    def _mutate(self, method, path, body):
        management = self.server.management
        parts = path.strip("/").split("/")
        if method == "POST" and path == "/api/robots":
            result = management.robot("create", body)
        elif len(parts) == 4 and parts[:2] == ["api", "robots"] and method == "PUT" and parts[3] == "config":
            result = management.robot("config", body, robot_id=parts[2])
        elif len(parts) == 4 and parts[:2] == ["api", "robots"] and method == "POST" and parts[3] == "control":
            result = management.robot("control", body, robot_id=parts[2])
        elif method == "PUT" and path == "/api/robot/config":
            result = management.robot("config", body)
        elif method == "PUT" and path == "/api/robot/dingtalk":
            result = management.robot("save_dingtalk", body)
        elif method == "PUT" and path == "/api/robot/dispatcher":
            result = management.robot("dispatcher", body)
        elif method == "POST" and path == "/api/robot/control":
            result = management.robot("control", body)
        elif method == "POST" and path == "/api/robot/next":
            result = management.robot("next", body)
        elif method == "POST" and len(parts) == 5 and parts[:3] == ["api", "robot", "tasks"] and parts[4] in {"claim", "complete", "block"}:
            result = management.robot(parts[4], body, parts[3])
        elif method == "POST" and path == "/api/codex/reply-tasks":
            result = management.codex_reply_tasks(method, body=body)
        elif method == "POST" and len(parts) == 5 and parts[:3] == ["api", "codex", "reply-tasks"]:
            result = management.codex_reply_tasks(method, parts[3], parts[4], body)
        elif method == "POST" and path == "/api/codex/browser-tasks":
            result = management.codex_browser_tasks(method, body=body)
        elif method == "POST" and len(parts) == 5 and parts[:3] == ["api", "codex", "browser-tasks"]:
            result = management.codex_browser_tasks(method, parts[3], parts[4], body)
        elif method == "POST" and len(parts) == 5 and parts[:2] == ["api", "reddit"] and parts[3] == "oauth":
            if body:
                raise APIError("validation_error", "Reddit login actions do not accept credentials")
            if parts[4] == "start":
                if "http://" + self.headers["Host"] != management.reddit_oauth.origin:
                    raise APIError("oauth_origin_mismatch", "open the console using its configured callback hostname", 409)
                token = management.reddit_oauth.start(parts[2], self._session())
                return self._send(200, {"ok": True, "continue_url": AUTHORIZE},
                    cookie=f"{FLOW_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/oauth/reddit; Max-Age={FLOW_SECONDS}")
            if parts[4] == "cancel":
                return self._send(200, management.reddit_oauth.cancel(parts[2], self._session()),
                    cookie=f"{FLOW_COOKIE}=; HttpOnly; SameSite=Lax; Path=/oauth/reddit; Max-Age=0")
            raise APIError("not_found", "OAuth action not found", 404)
        elif method == "PUT" and len(parts) == 4 and parts[:2] == ["api", "reddit"] and parts[3] == "app":
            result = management.reddit_app(parts[2], body)
        elif method == "POST" and path == "/api/control":
            result = management.control(body)
        elif method == "POST" and path == "/api/channels":
            result = management.channels(method, None, body)
        elif method == "POST" and path == "/api/post-plans":
            result = management.post_plans(method, None, body)
        elif len(parts) == 3 and parts[:2] == ["api", "post-plans"] and method in {"PUT", "DELETE"}:
            result = management.post_plans(method, parts[2], body)
        elif len(parts) == 3 and parts[:2] == ["api", "channels"] and method in {"PUT", "DELETE"}:
            result = management.channels(method, parts[2], body)
        elif method == "PUT" and path == "/api/knowledge":
            result = management.knowledge(body)
        elif method == "PUT" and path == "/api/settings":
            result = management.settings(body)
        elif len(parts) == 3 and parts[:2] == ["api", "credentials"] and method in {"PUT", "DELETE"}:
            if method == "PUT":
                if set(body) != {"value"}:
                    raise APIError("validation_error", "credential request needs only value")
                result = management.vault.put(parts[2], body["value"])
            else:
                if body:
                    raise APIError("validation_error", "DELETE does not accept fields")
                result = management.vault.clear(parts[2])
        elif len(parts) == 4 and parts[:2] == ["api", "conversations"] and parts[2].isdigit() and parts[3] == "stop" and method == "POST":
            result = management.stop_conversation(int(parts[2]), body)
        elif method == "POST" and len(parts) == 4 and parts[0] == "api" and parts[1] in {"actions", "post-actions"} and parts[3] in {"posted", "discard"}:
            result = management.draft(parts[1], parts[2], parts[3], body)
        elif method == "POST" and path == "/api/feedback":
            result = management.feedback(body)
        elif method == "POST" and path == "/api/demo/inbound":
            result = management.demo_inbound(body)
        elif method == "POST" and len(parts) == 4 and parts[:2] == ["api", "reddit"] and parts[3] == "confirm-rules":
            result = management.reddit_confirm_rules(parts[2], body)
        else:
            raise APIError("not_found", "API endpoint not found", 404)
        status = 202 if method == "POST" and path == "/api/control" and result.get("job_id") else 201 if method == "POST" and path == "/api/channels" else 200
        self._send(status, management.vault.redact(result))

    def _report_post(self, method):
        # Machine clients have no browser session. Keep Host and cross-site checks.
        self._security(False)
        if method != "POST":
            raise APIError("method_not_allowed", "post reports require POST", 405)
        management = self.server.management
        token = post_report_token(management.config_path)
        if management.demo or not token or hmac.compare_digest(token, self.server.access_key.encode("ascii")):
            raise APIError("reporting_disabled", "post reporting is disabled", 403)
        headers = self.headers.get_all("Authorization", [])
        parts = headers[0].split() if len(headers) == 1 else []
        if len(parts) != 2 or parts[0].lower() != "bearer" or not hmac.compare_digest(parts[1].encode(), token):
            raise APIError("authentication_failed", "a valid post reporting Bearer token is required", 401)
        body = self._body()
        if any(isinstance(v, str) and token.decode("ascii") in v for v in body.values()):
            raise APIError("validation_error", "credentials are not permitted in a post")
        result = management.robot("report", body)
        self._send(201 if result["created"] else 200, result)

    def _handle(self, method):
        try:
            path = self._path()
            if self.path == "/api/posts/report":
                return self._report_post(method)
            self._security(method not in {"GET", "HEAD"}, oauth_callback=path == CALLBACK and method == "GET")
            if path == CALLBACK:
                if method != "GET":
                    raise APIError("method_not_allowed", "OAuth callbacks use GET", 405)
                return self._oauth_callback()
            if path == AUTHORIZE and method == "GET":
                location = self.server.management.reddit_oauth.authorize(self._flow_cookie(), self._session())
                return self._send(303, b"", location=location)
            if path.startswith("/api/") or path == "/api":
                if method == "POST" and path == "/api/session":
                    return self._login(self._body())
                self._session()
            if method not in {"GET", "HEAD"}:
                self._csrf()
            if method == "DELETE" and path == "/api/session":
                body = self._body()
                if body:
                    raise APIError("validation_error", "DELETE does not accept fields")
                return self._logout()
            if method in {"GET", "HEAD"}:
                self._get(path, head=method == "HEAD")
            else:
                self._mutate(method, path, self._body())
        except APIError as error:
            self.close_connection = True
            self._error(error)
        except OAuthError as error:
            self.close_connection = True
            self._error(APIError("reddit_oauth_blocked", str(error), 409))
        except (ValueError, ConfigError) as error:
            self.close_connection = True
            # Validation messages are fixed strings and never interpolate credential values.
            safe = str(error) if not isinstance(error, ConfigError) else "configuration is invalid"
            self._error(APIError("validation_error", self.server.management.vault.redact(safe), 400))
        except OSError:
            self.close_connection = True
            self._error(APIError("storage_error", "local storage operation failed", 500))
        except Exception:
            self.close_connection = True
            self._error(APIError("internal_error", "console operation failed; inspect local controller state", 500))

    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_OPTIONS(self):
        self._error(APIError("method_not_allowed", "cross-origin preflight is not available", 405))

    def do_PATCH(self):
        self._error(APIError("method_not_allowed", "PATCH is unsupported", 405))


def create_server(config_path, *, host="127.0.0.1", port=8765, demo=False, workspace=None, supervisor=None):
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host).is_loopback:
                raise ValueError("console must bind a loopback address")
        except ValueError:
            raise ValueError("console must bind localhost or a loopback IP address") from None
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("invalid console port")
    management = Management(config_path, demo=demo, workspace=workspace, supervisor=supervisor)
    server_type = ConsoleServer
    if ":" in host:
        class IPv6ConsoleServer(ConsoleServer):
            address_family = socket.AF_INET6
        server_type = IPv6ConsoleServer
    try:
        server = server_type((host, port), Handler)
    except BaseException:
        management.supervisor.shutdown()
        raise
    server.management = management
    try:
        server.access_key = controller_access_key(config_path)
    except BaseException:
        server.server_close()
        raise
    server.management.vault.private_secrets.add(server.access_key)
    from .collection_robot import Scheduler
    server.robot_scheduler = Scheduler(config_path, synthetic=demo)
    server.sessions = {}
    server.session_lock = threading.RLock()
    server.allowed_hostnames = {"localhost", "127.0.0.1", "::1", host.lower()}
    origin = f"http://{'[' + host + ']' if ':' in host else host}:{server.server_port}"
    management.reddit_oauth.configure(origin, lambda token: server.session_token("dutifly_session=" + token) == token)
    server.static_root = (Path(__file__).parent / "static").resolve()
    server.owner_url = f"http://{'[' + host + ']' if ':' in host else host}:{server.server_port}/#access_key={server.access_key}"
    return server


def run_server(config_path, *, host="127.0.0.1", port=8765, demo=False, workspace=None):
    server = create_server(config_path, host=host, port=port, demo=demo, workspace=workspace)
    print(f"Dutifly console owner link: {server.owner_url} ({'demo' if demo else 'live'})", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
