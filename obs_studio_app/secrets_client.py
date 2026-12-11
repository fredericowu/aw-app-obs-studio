"""Reading a page key from aw-secrets over the workspace's own HTTP API.

The value goes aw-secrets -> this process's memory -> a file upload to the
Mac. Never an env var, never a log line, never a tool result. A gated read
sends a human a Telegram prompt, so we LIST first (free, ungated) and only
read when the secret exists and its gate is off.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

PREFIX = "/api/apps/secrets"
TIMEOUT_S = 10.0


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
    if not entry.get("auto_approve"):
        raise SecretError(f"secret '{name}' is approval-gated, so an unattended sync is impossible: "
                          "turn its gate off in Apps, Secrets")
    status, result = _call("POST", f"{PREFIX}/secrets/{name}/read", {"reason": reason})
    value = result.get("value") if status == 200 else None
    if not isinstance(value, str) or not value:
        raise SecretError(f"could not read secret '{name}' (HTTP {status}): check its gate in Apps, Secrets")
    return value
