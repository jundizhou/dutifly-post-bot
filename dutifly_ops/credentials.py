"""Controller-only local credential references; values never enter API snapshots."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_LOCK = threading.Lock()
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_CREDENTIAL_NAME = re.compile(r"[A-Z][A-Z0-9_]*_(?:TOKEN|API_KEY|PAT|CLIENT_ID|CLIENT_SECRET)\Z")
_RESERVED_CREDENTIAL_PREFIXES = ("OPENAI_", "CODEX_", "ANTHROPIC_", "AZURE_OPENAI_", "GEMINI_", "GOOGLE_")
_RESERVED_ENVIRONMENT = {"PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT", "HOME", "SHELL", "ENV", "BASH_ENV", "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "NODE_OPTIONS", "CODEX_HOME"}


def credential_name_allowed(name):
    """Platform credentials cannot replace execution, routing, or model-auth inputs."""
    return (isinstance(name, str) and len(name) <= 128 and bool(_CREDENTIAL_NAME.fullmatch(name))
            and name not in _RESERVED_ENVIRONMENT and not name.startswith(_RESERVED_CREDENTIAL_PREFIXES))


def path_lock(path):
    with _LOCKS_LOCK:
        return _LOCKS.setdefault(str(Path(path).resolve()), threading.RLock())


def atomic_write(path, content: bytes, *, backup=False):
    """Replace one local document, preserving the preceding document when requested."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".dutifly-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if backup and path.exists():
            atomic_write(path.with_name(path.name + ".bak"), path.read_bytes())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def controller_access_key(config_path):
    """Load or create the controller-owned capability used to unlock this console."""
    path = Path(config_path).resolve().parent / ".console-access-key"
    with path_lock(path):
        if not path.exists() and not path.is_symlink():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(secrets.token_urlsafe(36) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o600:
            raise ValueError("console access key must be controller-owned with mode 0600")
        value = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value):
            raise ValueError("console access key document is invalid")
        return value


def post_report_token(config_path):
    """Opt-in capability, re-read so removal or rotation takes effect immediately."""
    path = Path(config_path).resolve().parent / ".post-report-token"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                return None
            token = stream.read(130).removesuffix(b"\n")
    except OSError:
        return None
    return token if re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", token) else None


class CredentialVault:
    def __init__(self, config_path, references):
        # .env.* is ignored by the repository, independently of database location.
        self.path = Path(config_path).resolve().parent / ".env.dutifly-vault.json"
        self.references = references
        self.lock = path_lock(self.path)
        self.private_secrets = set()

    def names(self):
        return sorted({name for name in self.references() if credential_name_allowed(name)})

    def _name(self, name):
        if not credential_name_allowed(name) or name not in self.names():
            raise ValueError("credential name must be a configured platform TOKEN, API_KEY, or PAT reference")

    def _read(self):
        if not self.path.exists():
            return {}
        info = self.path.lstat()
        if self.path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o600:
            raise ValueError("credential vault must be owned by the controller with mode 0600")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(not credential_name_allowed(k) or not isinstance(v, str) for k, v in data.items()):
            raise ValueError("invalid credential vault document")
        return data

    def put(self, name, value):
        self._name(name)
        if not isinstance(value, str) or not value.strip() or len(value) > 16384 or "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError("credential must be a nonempty single-line string; use DELETE to clear")
        if re.fullmatch(r"[\s*•●·.]+", value):
            raise ValueError("a masked placeholder is not a credential")
        with self.lock:
            data = self._read()
            data[name] = value
            atomic_write(self.path, json.dumps(data, ensure_ascii=False).encode())
        return {"name": name, "present": True}

    def clear(self, name):
        self._name(name)
        with self.lock:
            data = self._read()
            data.pop(name, None)
            atomic_write(self.path, json.dumps(data, ensure_ascii=False).encode())
        return {"name": name, "present": bool(os.environ.get(name))}

    def environment(self):
        with self.lock:
            data = self._read()
            return {name: data[name] for name in self.names() if data.get(name)}

    def presence(self):
        values = self.environment()
        return [{"name": name, "present": bool(values.get(name) or os.environ.get(name)),
                 "source": "vault" if values.get(name) else "environment" if os.environ.get(name) else None}
                for name in self.names()]

    def redact(self, value):
        values = self.environment()
        secrets = {v for v in values.values() if v}
        secrets.update(self.private_secrets)
        secrets.update(os.environ[name] for name in self.names() if os.environ.get(name))
        def clean(item):
            if isinstance(item, str):
                for secret in sorted(secrets, key=len, reverse=True):
                    item = item.replace(secret, "[redacted]")
                return item
            if isinstance(item, dict):
                return {clean(k): clean(v) for k, v in item.items()}
            if isinstance(item, list):
                return [clean(v) for v in item]
            return item
        return clean(value)
