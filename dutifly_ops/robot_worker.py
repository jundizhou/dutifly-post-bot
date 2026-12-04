"""Scoped local HTTP client for a desktop collection heartbeat.

Owner key, owner session and CSRF remain inside this client. Only next, complete
and block are exposed; this is deliberately not an arbitrary API request proxy.
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from .credentials import controller_access_key


def run(config_path, url, operation, input_path=None):
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("robot worker requires a loopback console origin")
        port = parsed.port or 80
    except (ValueError, TypeError):
        raise ValueError("robot worker requires a loopback console origin") from None
    if operation not in {"next", "complete", "block"}:
        raise ValueError("unsupported robot worker operation")
    body = {}
    endpoint = "/api/robot/next"
    if operation != "next":
        if not input_path:
            raise ValueError("complete/block requires --input JSON file")
        path = Path(input_path)
        if path.stat().st_size > 262144:
            raise ValueError("robot completion input is too large")
        try:
            body = json.loads(path.read_text())
        except (ValueError, UnicodeError):
            raise ValueError("robot completion input must be valid JSON") from None
        if not isinstance(body, dict) or not re.fullmatch(r"[a-f0-9]{32}", str(body.get("task_id", ""))):
            raise ValueError("robot completion needs a valid task_id")
        identifier = body.pop("task_id")
        endpoint = f"/api/robot/tasks/{identifier}/{operation}"
    elif input_path:
        raise ValueError("next does not accept an input file")
    connection = http.client.HTTPConnection(parsed.hostname, port, timeout=30)
    origin = f"http://{parsed.netloc}"
    cookie = None
    csrf = None

    def request(method, path, value=None, *, authenticate=False):
        nonlocal cookie
        headers = {"Origin": origin}
        if cookie:
            headers["Cookie"] = cookie
        if csrf and not authenticate:
            headers["X-CSRF-Token"] = csrf
        payload = None if value is None else json.dumps(value, ensure_ascii=False).encode()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, payload, headers)
        response = connection.getresponse()
        raw = response.read(262145)
        if authenticate and response.getheader("Set-Cookie"):
            cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        if len(raw) > 262144:
            raise ValueError("console returned an oversized worker response")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ValueError("console returned an invalid worker response") from None
        if response.status >= 400:
            # Never echo arbitrary server/request output or authentication material.
            code = result.get("error", {}).get("code", "request_failed") if isinstance(result, dict) else "request_failed"
            raise ValueError(f"robot_worker_http_{response.status}_{code}")
        return result

    try:
        request("POST", "/api/session", {"access_key": controller_access_key(config_path)}, authenticate=True)
        csrf = request("GET", "/api/bootstrap")["csrf_token"]
        return request("POST", endpoint, body)
    finally:
        if cookie and csrf:
            try:
                request("DELETE", "/api/session", {})
            except (OSError, ValueError):
                pass
        connection.close()
