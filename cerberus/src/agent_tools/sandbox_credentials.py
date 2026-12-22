"""
sandbox_credentials.py — credentials a sandbox may use but never see.

An admin stores a secret here and binds it to one HTTPS host. When agent code
runs, the OpenSandbox egress sidecar (Credential Vault, OpenSandbox >= 1.1)
adds the secret to matching outbound requests on the wire. Inside the sandbox
there is only a placeholder, so neither the model nor the code it writes can
read, print or leak the real value.

Safety rules enforced on save:
- HTTPS only, one exact public hostname per credential (no wildcards, no IPs).
- GET only unless the admin widens the methods.
- Two credentials may not inject the same header on the same host.

Secrets are encrypted at rest with src.secret_storage and are write-only: no
function in this module except ``build_vault_payload`` returns a plaintext.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List

from core.atomic_io import atomic_write_json
from core.platform_compat import safe_chmod
from src.constants import SANDBOX_CREDENTIALS_FILE
from src.secret_storage import decrypt, encrypt

logger = logging.getLogger(__name__)

# What sandboxed code sees in place of the secret.
PLACEHOLDER = "cerberus-sandbox-placeholder"
REDACTED = "[redacted credential]"

AUTH_TYPES = ("bearer", "basic", "api_key")
ALLOWED_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
DEFAULT_METHODS = ("GET",)
DEFAULT_PATHS = ("/*",)
# Shorter values can't be scrubbed from output without mangling ordinary text.
MIN_SECRET_LENGTH = 8

_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
_ENV_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_HEADER_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")
_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()+,;=:@*/-]{0,199}")

# Names that resolve inside a machine or private network, never a public API.
_PRIVATE_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home", ".arpa")
# Headers that change how a request is routed or framed; injecting into them
# would break the request or defeat the host binding.
_FORBIDDEN_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection", "upgrade",
    "proxy-authorization", "cookie", "te", "trailer",
}
# Variables that change how the sandbox itself runs.
_FORBIDDEN_ENV = {"PATH", "HOME", "SHELL", "USER", "IFS", "ENV", "BASH_ENV"}
_FORBIDDEN_ENV_PREFIXES = ("LD_", "PYTHON", "OPENSANDBOX_", "OPEN_SANDBOX_", "EXECD_")

_lock = threading.Lock()


class SandboxCredentialError(ValueError):
    """The credential definition is not valid. Safe to show to an admin."""


@dataclass
class VaultPayload:
    """Everything open_sandbox() needs to attach the enabled credentials."""

    credentials: List[Dict[str, Any]] = field(default_factory=list)
    bindings: List[Dict[str, Any]] = field(default_factory=list)
    hosts: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    secrets: List[str] = field(default_factory=list, repr=False)

    def __bool__(self) -> bool:
        return bool(self.bindings)


def _load() -> List[Dict[str, Any]]:
    try:
        with open(SANDBOX_CREDENTIALS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise SandboxCredentialError("sandbox credential file could not be read") from exc
    if not isinstance(data, list):
        raise SandboxCredentialError("sandbox credential file is malformed")
    return [c for c in data if isinstance(c, dict)]


def _save(records: List[Dict[str, Any]]) -> None:
    atomic_write_json(SANDBOX_CREDENTIALS_FILE, records, indent=2)
    safe_chmod(SANDBOX_CREDENTIALS_FILE, 0o600)


def _public(record: Dict[str, Any]) -> Dict[str, Any]:
    """The record without its secret, for API responses."""
    out = {k: v for k, v in record.items() if k != "secret"}
    out["has_secret"] = bool(record.get("secret"))
    return out


def _clean_host(raw: Any) -> str:
    host = str(raw or "").strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise SandboxCredentialError("host must be a hostname, not an IP address")
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not all(_LABEL_RE.fullmatch(p) for p in labels):
        raise SandboxCredentialError(
            "host must be one exact public hostname, such as api.github.com"
        )
    if host.endswith(_PRIVATE_SUFFIXES) or labels[-1].isdigit():
        raise SandboxCredentialError("host must be a public hostname")
    return host


def _clean_list(raw: Any, default: tuple, label: str) -> List[str]:
    if raw in (None, "", []):
        return list(default)
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        raise SandboxCredentialError(f"{label} must be a list")
    return list(dict.fromkeys(str(v).strip() for v in raw if str(v).strip())) or list(default)


def _injected_header(record: Dict[str, Any]) -> str:
    return record["header"].lower() if record["auth_type"] == "api_key" else "authorization"


def _validate(body: Dict[str, Any]) -> Dict[str, Any]:
    name = str(body.get("name") or "").strip().lower()
    if not _NAME_RE.fullmatch(name):
        raise SandboxCredentialError(
            "name must be 1-40 lowercase letters, digits or hyphens"
        )

    auth_type = str(body.get("auth_type") or "bearer").strip().lower()
    if auth_type not in AUTH_TYPES:
        raise SandboxCredentialError(f"auth_type must be one of {', '.join(AUTH_TYPES)}")

    header = ""
    if auth_type == "api_key":
        header = str(body.get("header") or "").strip()
        if not _HEADER_RE.fullmatch(header) or header.lower() in _FORBIDDEN_HEADERS:
            raise SandboxCredentialError("api_key needs a header name, such as x-api-key")

    methods = [m.upper() for m in _clean_list(body.get("methods"), DEFAULT_METHODS, "methods")]
    bad = [m for m in methods if m not in ALLOWED_METHODS]
    if bad:
        raise SandboxCredentialError(f"unsupported method: {bad[0]}")

    paths = _clean_list(body.get("paths"), DEFAULT_PATHS, "paths")
    if any(not _PATH_RE.fullmatch(p) or ".." in p for p in paths):
        raise SandboxCredentialError("paths must start with / and may end with *")

    env_var = str(body.get("env_var") or "").strip().upper()
    if env_var and (
        not _ENV_RE.fullmatch(env_var)
        or env_var in _FORBIDDEN_ENV
        or env_var.startswith(_FORBIDDEN_ENV_PREFIXES)
    ):
        raise SandboxCredentialError("env_var must be a name such as GITHUB_TOKEN")

    return {
        "name": name,
        "host": _clean_host(body.get("host")),
        "auth_type": auth_type,
        "header": header,
        "methods": methods,
        "paths": paths,
        "env_var": env_var,
        "enabled": body.get("enabled") is True,
    }


def _check_conflicts(record: Dict[str, Any], others: List[Dict[str, Any]]) -> None:
    if not record["enabled"]:
        return
    for other in others:
        if not other.get("enabled"):
            continue
        if other["host"] == record["host"] and _injected_header(other) == _injected_header(record):
            raise SandboxCredentialError(
                f"'{other['name']}' already sets that header on {record['host']}; "
                "disable it first"
            )
        if record["env_var"] and other.get("env_var") == record["env_var"]:
            raise SandboxCredentialError(
                f"'{other['name']}' already uses {record['env_var']}"
            )


def list_credentials() -> List[Dict[str, Any]]:
    """Every stored credential, without secrets."""
    with _lock:
        return [_public(r) for r in _load()]


def save_credential(body: Dict[str, Any]) -> Dict[str, Any]:
    """Create or replace a credential by name. Returns it without its secret.

    Leaving ``secret`` out keeps the stored one, but only while the host is
    unchanged: otherwise pointing an existing credential at another host would
    hand its secret to that host.
    """
    record = _validate(body)
    secret = str(body.get("secret") or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in secret):
        raise SandboxCredentialError("secret must be a single line")
    if secret and len(secret) < MIN_SECRET_LENGTH:
        raise SandboxCredentialError(
            f"secret must be at least {MIN_SECRET_LENGTH} characters"
        )
    if record["auth_type"] == "basic" and secret and ":" not in secret:
        raise SandboxCredentialError("basic needs the secret as username:password")

    with _lock:
        records = _load()
        existing = next((r for r in records if r.get("name") == record["name"]), None)
        others = [r for r in records if r is not existing]
        _check_conflicts(record, others)

        if secret:
            record["secret"] = encrypt(secret)
        elif existing and existing.get("host") == record["host"] and existing.get("secret"):
            record["secret"] = existing["secret"]
        else:
            raise SandboxCredentialError("secret is required")

        _save(others + [record])
    logger.info("sandbox credential %r saved for %s", record["name"], record["host"])
    return _public(record)


def delete_credential(name: str) -> bool:
    with _lock:
        records = _load()
        kept = [r for r in records if r.get("name") != name]
        if len(kept) == len(records):
            return False
        _save(kept)
    logger.info("sandbox credential %r deleted", name)
    return True


def build_vault_payload() -> VaultPayload:
    """Decrypt the enabled credentials into OpenSandbox vault requests.

    Raises SandboxCredentialError when one can't be used, so the caller fails
    closed instead of running agent code without the binding it relies on.
    """
    payload = VaultPayload()
    with _lock:
        records = [r for r in _load() if r.get("enabled")]

    for record in records:
        name = record["name"]
        secret = decrypt(record.get("secret", ""))
        if not secret:
            raise SandboxCredentialError(
                f"sandbox credential '{name}' could not be decrypted; enter it again"
            )
        if record["auth_type"] == "api_key":
            auth = {"type": "apiKey", "name": record["header"], "credential": name}
        elif record["auth_type"] == "basic":
            auth = {"type": "basic", "credential": name}
        else:
            auth = {"type": "bearer", "credential": name}

        payload.credentials.append({"name": name, "source": {"value": secret}})
        payload.bindings.append({
            "name": name,
            "match": {
                "schemes": ["https"],
                "hosts": [record["host"]],
                "methods": record["methods"],
                "paths": record["paths"],
            },
            "auth": auth,
        })
        if record["host"] not in payload.hosts:
            payload.hosts.append(record["host"])
        if record.get("env_var"):
            payload.env[record["env_var"]] = PLACEHOLDER
        payload.secrets.append(secret)
        if record["auth_type"] == "basic":
            payload.secrets.append(base64.b64encode(secret.encode()).decode())
            payload.secrets.append(secret.split(":", 1)[1])
    return payload


def redact(text: str, secrets: List[str]) -> str:
    """Remove secret values from sandbox output.

    The sandbox never holds a secret, but a server can echo a request's headers
    back in its response body, so output is scrubbed before the model reads it.
    """
    for secret in sorted((s for s in secrets if len(s) >= 4), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text
