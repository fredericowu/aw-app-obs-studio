"""Reading a page key from aw-secrets over the workspace's own HTTP API.

The value goes aw-secrets -> this process's memory -> a file upload to the
Mac. Never an env var, never a log line, never a tool result. A gated read
sends a human a Telegram prompt, so we LIST first (free, ungated) and only
read when the secret exists and this app may read it unattended: either its
gate is off, or this app's stable caller identity (``agent:obs-studio``) is on
the secret's ``auto_approve_for`` allowlist. That narrower grant lets the
operator keep the gate on for everyone else.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

PREFIX = "/api/apps/secrets"
TIMEOUT_S = 10.0
CALLER_AGENT = "obs-studio"            # sent as the caller; the Secrets app normalises it to ...
CALLER_IDENTITY = f"agent:{CALLER_AGENT}"   # ... the exact string an allowlist must name


class SecretError(RuntimeError):
    """The secret cannot be fetched; the message names the fix."""


def _base() -> str:
    return (os.environ.get("AW_LOCAL_API_URL") or os.environ.get("AW_WORKSPACE_API_URL")
            or f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}").rstrip("/")


def _call(method: str, path: str, body: dict | None = None):
    headers = {"Content-Type": "application/json"}
    key = os.environ.get("AW_WORKSPACE_API_KEY")
    if key:
        headers["X-Api-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(_base() + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SecretError("the aw-secrets store is unreachable "
                          f"({type(exc).__name__}): check that the Secrets app is running") from exc


def fetch_secret(name: str, reason: str) -> str:
    status, listing = _call("GET", f"{PREFIX}/secrets")
    if status != 200:
        raise SecretError(f"the aw-secrets store answered HTTP {status}")
    entry = next((s for s in listing.get("secrets", []) if s.get("name") == name), None)
    if entry is None:
        raise SecretError(f"secret '{name}' does not exist: add it in Apps, Secrets")
    allowed = {i.strip() for i in str(entry.get("auto_approve_for") or "").split(",") if i.strip()}
    if not entry.get("auto_approve") and CALLER_IDENTITY not in allowed:
        raise SecretError(
            f"secret '{name}' needs a human approval for this app, so an unattended sync is impossible: "
            f"either turn its gate off, or add '{CALLER_IDENTITY}' to its auto_approve_for allowlist "
            "in Apps, Secrets (the narrower choice: nobody else is let through)")
    status, result = _call("POST", f"{PREFIX}/secrets/{name}/read",
                           {"reason": reason, "agent": CALLER_AGENT, "max_wait_s": 5})
    value = result.get("value") if status == 200 else None
    if not isinstance(value, str) or not value:
        pending = status == 200 and result.get("status") == "pending"
        raise SecretError(
            f"secret '{name}' is waiting for a human approval, not released unattended"
            if pending else
            f"could not read secret '{name}' (HTTP {status}): check its gate and allowlist in Apps, Secrets")
    return value
