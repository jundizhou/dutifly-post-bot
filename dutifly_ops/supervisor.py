"""Single-flight subprocess jobs and a stoppable local controller schedule."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

from .policy import load_config, now

_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy")
_ACTIONS = {"run_once", "codex_status", "codex_smoke", "codex_login_start", "reddit_inspect", "browser_open"}
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def device_instructions(output):
    """Parse the instruction markers observed in installed Codex 0.153.4.

    The code is copied verbatim as one bounded token, without inventing a code
    alphabet or length. Unknown/ambiguous output never supplies a guessed code.
    """
    clean = _ANSI.sub("", output).replace("\r", "")
    first = "1. Open this link in your browser and sign in to your account"
    second = "2. Enter this one-time code"
    if clean.count(first) != 1 or clean.count(second) != 1:
        return None
    instruction_tail = clean.split(first, 1)[1]
    if second not in instruction_tail:
        return None
    link_block, code_block = instruction_tail.split(second, 1)
    links = re.findall(r"https://[^\s<>\"']+", link_block)
    if len(links) != 1:
        return None
    link = links[0]
    try:
        parsed = urlsplit(link)
        valid_link = parsed.hostname == "auth.openai.com" and not parsed.username and not parsed.password and parsed.port in {None, 443} and parsed.path == "/codex/device"
    except ValueError:
        return None
    if not valid_link:
        return None
    code_block = code_block.replace("(expires in 15 minutes)", "")
    candidates = [line.strip().strip(":").strip() for line in code_block.splitlines()]
    candidates = [line for line in candidates if re.fullmatch(r"[^\s\x00-\x1f\x7f]{1,128}", line)]
    if len(candidates) != 1:
        return None
    return {"verification_url": link, "user_code": candidates[0]}


def _redact(value, secrets=()):
    if isinstance(value, dict):
        return {key: _redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    if not isinstance(value, str):
        return value
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            value = value.replace(secret, "<redacted>")
    value = re.sub(r"(?i)(Bearer\s+)[^\s\"']+", r"\1<redacted>", value)
    value = re.sub(r"sk-[A-Za-z0-9_-]{12,}", "<redacted>", value)
    return value[:32768]


def _secret_values(environment):
    return [value for key, value in environment.items()
            if isinstance(value, str) and value and re.search(r"TOKEN|SECRET|PASSWORD|API_KEY", key, re.I)]


class Supervisor:
    def __init__(self, config_path, credential_provider=None):
        self.config_path = str(Path(config_path).resolve())
        config = load_config(self.config_path)
        self.credential_provider = credential_provider
        self._condition = threading.Condition()
        self._closed = False
        self._scheduled = False
        self._interval = 60.0
        self._next_due = None
        self._next_run_at = None
        self._last_run_at = None
        self._last_error = None
        self._active = None
        self._stop_requested = False
        self._process = None
        self._login_process = None
        self._login_cancel = threading.Event()
        self._jobs = deque(maxlen=30)
        self._codex = {"status": "unchecked", "binary": self._binary(config),
                       "detail": "Login status has not been checked. Run a status check explicitly.", "checked_at": None,
                       "device_login": self._device_state("idle")}
        self._thread = threading.Thread(target=self._loop, name="dutifly-supervisor", daemon=True)
        self._thread.start()

    @staticmethod
    def _binary(config):
        configured = str(config["generator"].get("codex_path", "/usr/local/bin/codex-real"))
        return shutil.which(configured) or configured

    @staticmethod
    def _device_state(state, **extra):
        return {"state": state, "verification_url": None, "user_code": None,
                "started_at": None, "expires_at": None, "error": None, **extra}

    def _set_device(self, state, **extra):
        with self._condition:
            started_at = self._codex["device_login"].get("started_at")
            self._codex["device_login"] = self._device_state(state, started_at=started_at, **extra)

    def status(self):
        with self._condition:
            state = "stopping" if self._active and self._stop_requested else "running" if self._scheduled or self._active else "stopped"
            return deepcopy({"state": state, "interval_seconds": self._interval,
                             "last_run_at": self._last_run_at, "next_run_at": self._next_run_at,
                             "last_error": self._last_error, "active_job": self._active,
                             "jobs": list(reversed(self._jobs)), "closed": self._closed})

    def codex_status(self):
        with self._condition:
            return deepcopy(self._codex)

    def _queue(self, action, parameters=None):
        job = {"id": uuid.uuid4().hex, "action": action, "status": "queued",
               "created_at": now(), "started_at": None, "finished_at": None,
               "result": None, "error": None, "parameters": parameters or {}}
        self._active = job
        self._stop_requested = False
        self._jobs.append(job)
        if action == "codex_login_start":
            self._login_cancel.clear()
            self._codex["device_login"] = self._device_state("starting", started_at=now())
        self._condition.notify_all()
        return {"ok": True, "job_id": job["id"], "message": "Job queued."}

    def submit(self, action, parameters=None):
        parameters = {} if parameters is None else parameters
        if not isinstance(parameters, dict):
            raise ValueError("job parameters must be an object")
        if action not in _ACTIONS | {"start", "stop", "emergency_stop", "resume", "codex_login_cancel"}:
            raise ValueError("unsupported controller action")
        allowed = {"interval_seconds"} if action == "start" else {"channel_id"} if action in {"reddit_inspect", "browser_open"} else set()
        if set(parameters) - allowed:
            raise ValueError("unsupported job parameters")
        if action in {"reddit_inspect", "browser_open"} and (not isinstance(parameters.get("channel_id"), str) or not 1 <= len(parameters["channel_id"]) <= 100):
            raise ValueError("reddit_inspect requires a configured channel_id")
        with self._condition:
            if self._closed:
                return {"ok": False, "message": "Supervisor is shut down."}
            if action == "codex_login_cancel":
                if not self._active or self._active["action"] != "codex_login_start":
                    return {"ok": False, "message": "There is no pending Codex login."}
                self._login_cancel.set()
                self._set_device("cancelled")
                if self._active["status"] == "queued":
                    self._cancel_queued()
                process = self._login_process
                if process is not None:
                    self._terminate_login(process)
                self._condition.notify_all()
                return {"ok": True, "message": "Login cancellation requested. A completed authorization is not revoked; actual login status will be checked."}
            if action in {"stop", "emergency_stop"}:
                self._scheduled = False
                self._stop_requested = self._active is not None
                self._cancel_queued()
                self._next_due = self._next_run_at = None
                self._condition.notify_all()
                return {"ok": True, "message": "Future cycles stopped. An already started submission may still complete."}
            if action == "resume":
                return {"ok": True, "message": "Global stop was cleared by the controller. Start scheduling or run one cycle explicitly."}
            if action == "start":
                interval = parameters.get("interval_seconds", self._interval)
                if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or not 1 <= interval <= 86400:
                    raise ValueError("interval_seconds must be between 1 and 86400")
                was_scheduled = self._scheduled
                self._interval = float(interval)
                self._scheduled = True
                self._stop_requested = False
                if not self._active and not was_scheduled:
                    self._next_due = self._next_run_at = None
                    return self._queue("run_once")
                if not self._active:
                    self._schedule_next()
                self._condition.notify_all()
                return {"ok": True, "message": "Schedule enabled; cycles do not overlap."}
            if self._active:
                return {"ok": False, "message": "A controller job is already active. Wait for it to finish."}
            return self._queue(action, parameters)

    def _cancel_queued(self):
        if self._active and self._active["status"] == "queued":
            self._active.update(status="cancelled", finished_at=now(), error="Stopped before execution.")
            self._active = None

    def _schedule_next(self):
        self._next_due = time.monotonic() + self._interval
        self._next_run_at = (datetime.now(timezone.utc) + timedelta(seconds=self._interval)).isoformat()

    def _loop(self):
        while True:
            with self._condition:
                while not self._active:
                    if self._closed:
                        return
                    if self._scheduled and self._next_due is not None:
                        remaining = self._next_due - time.monotonic()
                        if remaining <= 0:
                            self._next_due = self._next_run_at = None
                            self._queue("run_once")
                            break
                        self._condition.wait(remaining)
                    else:
                        self._condition.wait()
                job = self._active
                job["status"] = "running"
                job["started_at"] = now()
                if job["action"] == "run_once":
                    self._last_run_at = job["started_at"]
            secrets = _secret_values(os.environ)
            try:
                result, success = self._execute(job["action"], secrets)
                result = _redact(result, secrets)
                error = None if success else str(result.get("error") or result.get("detail") or "Job did not complete successfully.")
            except Exception as exc:
                success = False
                error = _redact(f"{type(exc).__name__}: {exc}", secrets)
                result = {"status": "error", "error": error}
                if job["action"] == "codex_login_start":
                    self._set_device("error", error=error)
            with self._condition:
                job.update(status="cancelled" if result.get("status") == "cancelled" else "succeeded" if success else "failed", finished_at=now(), result=result, error=error)
                self._last_error = error
                self._active = None
                self._stop_requested = False
                self._process = None
                if self._scheduled and not self._closed:
                    self._schedule_next()
                self._condition.notify_all()

    def _execute(self, action, secrets):
        config = load_config(self.config_path)
        if action == "codex_status":
            return self._check_codex(config, secrets)
        if action == "codex_login_start":
            return self._device_login(config, secrets)
        environment = os.environ.copy()
        if self.credential_provider is not None and action in {"run_once", "reddit_inspect"}:
            from .credentials import credential_name_allowed
            supplied = self.credential_provider()
            if not isinstance(supplied, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in supplied.items()):
                raise ValueError("credential provider must return string environment additions")
            secrets.extend(supplied.values())
            if any(not credential_name_allowed(name) for name in supplied):
                raise ValueError("credential provider returned an invalid platform credential name; system, routing and model authentication variables cannot be overridden")
            names = {channel.get(field) for channel in config["channels"] if channel["platform"] != "mock" for field in ("token_env", "client_id_env", "client_secret_env", "refresh_token_env")}
            if set(supplied) - names:
                raise ValueError("credential provider returned an unconfigured platform credential")
            environment.update(supplied)
        # The smoke invokes only the existing candidate generator, with no adapters.
        command = [sys.executable, "-m", "dutifly_ops", "--config", self.config_path,
                   {"run_once": "run", "codex_smoke": "codex-smoke", "reddit_inspect": "reddit-inspect", "browser_open": "browser-open"}[action]]
        if action in {"reddit_inspect", "browser_open"}:
            identifier = self._active["parameters"]["channel_id"]
            if not any(c["id"] == identifier and c["platform"] in {"reddit", "mock"} for c in config["channels"]):
                raise ValueError("Reddit inspection channel not found")
            command.extend(["--channel-id", identifier])
        code, stdout, stderr = self._communicate(command, environment)
        try:
            result = json.loads(stdout)
        except (ValueError, TypeError):
            return {"status": "error", "error": _redact(stderr.strip() or stdout.strip() or "CLI returned no JSON result.", secrets), "exit_code": code}, False
        if not isinstance(result, dict):
            return {"status": "error", "error": "CLI result must be a JSON object.", "exit_code": code}, False
        success = code == 0 and result.get("status") not in {"error", "blocked", "candidate_rejected", "lease_busy"}
        result["exit_code"] = code
        if not success and not result.get("error"):
            result["error"] = _redact(stderr.strip() or f"CLI reported {result.get('status', 'failure')} (exit {code}).", secrets)
        return result, success

    @staticmethod
    def _identity(config):
        settings = config["generator"]
        uid = settings.get("runner_uid")
        if uid is not None and os.geteuid() == 0:
            gid = settings.get("runner_gid")
            if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0 or isinstance(gid, bool) or not isinstance(gid, int) or gid <= 0:
                raise ValueError("dedicated runner_uid and runner_gid must be positive integers")
            return {"user": uid, "group": gid, "extra_groups": []}
        if uid is not None and uid != os.geteuid():
            raise ValueError("the controller cannot switch to the configured runner identity")
        return {}

    @staticmethod
    def _codex_environment(config):
        home = str(config["generator"].get("runner_home", Path.home()))
        environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": home,
                       "CODEX_HOME": str(Path(home) / ".codex"), "LANG": "en_US.UTF-8"}
        environment.update({key: os.environ[key] for key in _PROXIES if key in os.environ})
        return environment

    @staticmethod
    def _auth_arguments(config):
        return ["-c", 'cli_auth_credentials_store="file"'] if config["generator"].get("auth_store") == "file" else []

    def _communicate(self, command, environment, timeout=None, identity=None):
        process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **(identity or {}))
        with self._condition:
            self._process = process
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Only local login-status reads use a timeout here. Controller writes
            # finish normally so stopping cannot create an unknown remote result.
            process.kill()
            process.communicate()
            raise RuntimeError("Codex login status timed out") from None
        return process.returncode, stdout, stderr

    def _check_codex(self, config, secrets):
        binary = self._binary(config)
        environment = self._codex_environment(config)
        checked = {"status": "unavailable", "binary": binary, "detail": "Codex binary is unavailable.", "checked_at": now()}
        if shutil.which(binary):
            try:
                code, stdout, stderr = self._communicate([binary, *self._auth_arguments(config), "login", "status"], environment, timeout=15, identity=self._identity(config))
                detail = _redact((stdout or stderr).strip(), secrets)
                status = "authenticated" if code == 0 else "not_logged_in" if "not logged in" in (stdout + stderr).lower() else "error"
                checked.update(status=status, detail=detail or f"Login status exited {code}.")
            except (OSError, RuntimeError, ValueError) as exc:
                checked.update(status="error", detail=_redact(str(exc), secrets))
        with self._condition:
            checked["device_login"] = deepcopy(self._codex["device_login"])
            self._codex = checked
        # Temporary device codes belong only to the private status response,
        # never to the runner job history.
        return {k: v for k, v in checked.items() if k != "device_login"}, checked["status"] == "authenticated"

    @staticmethod
    def _terminate_login(process):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        except ProcessLookupError:
            pass

    def _prepare_auth_home(self, config):
        settings = config["generator"]
        if not settings.get("runner_home") or settings.get("auth_store") != "file":
            raise ValueError("Configure a dedicated absolute runner_home and auth_store=file before connecting Codex.")
        home = Path(settings["runner_home"]).expanduser()
        if not home.is_absolute():
            raise ValueError("runner_home must be an absolute dedicated directory")
        home = home.resolve()
        developer_home = Path.home().resolve()
        existing_auth_home = Path(os.environ.get("CODEX_HOME") or developer_home / ".codex").resolve()
        if home == developer_home or home.is_relative_to(developer_home / ".codex") or home.is_relative_to(existing_auth_home):
            raise ValueError("Codex login cannot use the developer's existing home or authentication directory")
        identity = self._identity(config)
        uid = identity.get("user", os.geteuid())
        gid = identity.get("group", os.getegid())
        for directory in (home, home / ".codex"):
            if not directory.exists():
                directory.mkdir(parents=True, mode=0o700)
                if os.geteuid() == 0:
                    os.chown(directory, uid, gid)
            stat = directory.stat()
            if not directory.is_dir() or stat.st_uid != uid or stat.st_mode & 0o077:
                raise ValueError("runner home and .codex must be runner-owned private directories (0700)")
        if not (home / ".codex").resolve().is_relative_to(home):
            raise ValueError("runner .codex must remain inside its dedicated home")
        if (home / ".codex" / "auth.json").is_symlink():
            raise ValueError("runner authentication file cannot be a link to another authentication context")
        return home, identity

    def _device_login(self, config, secrets):
        home, identity = self._prepare_auth_home(config)
        binary = self._binary(config)
        if not shutil.which(binary):
            raise ValueError("Codex binary is unavailable")
        process = subprocess.Popen([binary, *self._auth_arguments(config), "login", "--device-auth"],
                                   env=self._codex_environment(config), cwd="/tmp", stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                   **identity)
        with self._condition:
            self._login_process = self._process = process
        buffers = {process.stdout: "", process.stderr: ""}
        parsed = None
        unsupported = False
        instruction_deadline = time.monotonic() + 20
        selector = selectors.DefaultSelector()
        try:
            for stream in buffers:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                if self._login_cancel.is_set():
                    self._terminate_login(process)
                if parsed is None and time.monotonic() >= instruction_deadline and process.poll() is None:
                    unsupported = True
                    self._terminate_login(process)
                for key, _ in selector.select(0.2):
                    data = os.read(key.fileobj.fileno(), 4096)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    buffers[key.fileobj] = (buffers[key.fileobj] + data.decode("utf-8", errors="replace"))[-16384:]
                if parsed is None:
                    parsed = device_instructions("\n".join(buffers.values()))
                    if parsed and not self._login_cancel.is_set():
                        self._set_device("awaiting_user", **parsed)
            code = process.wait()
        finally:
            if process.poll() is None:
                self._terminate_login(process)
            selector.close()
            for stream in buffers:
                stream.close()
            buffers.clear()
            with self._condition:
                self._login_process = None
        # CLI output is deliberately discarded. Confirm real state in the same
        # runner context even when cancellation raced a completed authorization.
        auth_file = home / ".codex" / "auth.json"
        if auth_file.exists():
            os.chmod(auth_file, 0o600)
        checked, authenticated = self._check_codex(config, secrets)
        if self._login_cancel.is_set():
            state = "cancelled"
            error = "Login was cancelled. Authorization may already have completed; see the actual login status."
        elif code == 0 and authenticated:
            state, error = "authenticated", None
        elif unsupported or parsed is None:
            state = "unsupported_output"
            error = "The installed CLI did not provide supported device instructions. No code or raw login output is exposed."
        else:
            state, error = "error", "The Codex login did not complete. Check device-login permissions on the official account, then explicitly try again."
        self._set_device(state, error=error)
        return {"status": "passed" if state == "authenticated" else state, "error": error,
                "codex_status": checked["status"], "external_publications": 0}, state == "authenticated"

    def shutdown(self):
        """Stop scheduling and wait for the current child to finish, without resending."""
        with self._condition:
            self._closed = True
            self._scheduled = False
            self._stop_requested = self._active is not None
            self._cancel_queued()
            self._login_cancel.set()
            self._set_device("cancelled" if self._login_process else self._codex["device_login"]["state"])
            if self._login_process is not None:
                self._terminate_login(self._login_process)
            self._next_due = self._next_run_at = None
            self._condition.notify_all()
        self._thread.join()
