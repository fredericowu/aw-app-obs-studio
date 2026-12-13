"""Reach the linked Mac through aw-backend's remote-hosts routes.

Derived from aw-app-apple-automation's ``mcp/remote_host.py`` (copied, not
imported: that package lives in another app). One deliberate break: the three
connection values default from the core process's own environment
(``AW_BACKEND_URL``, ``AW_WORKSPACE``, ``AW_WORKSPACE_HOST_TOKEN``), so no
second copy of a token that can run commands on the Mac is stored here. Only
``remote_host_id`` is app config.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable


class NotConfigured(RuntimeError):
    """Raised when remote_backend_url / remote_workspace / remote_token /
    remote_host_id are not all present (after any per-call override).

    Explicit rather than falling back to a default URL: a wrong-but-plausible
    default is exactly what made the old remote-agent bridge fail silently
    for so long.
    """


class HostOffline(RuntimeError):
    """The linked host is not currently connected to aw-backend (409).

    A fast, explicit failure — not a hang. Naming the host and the tool is
    the whole point: this is the resilience criterion the Product Owner
    made part of the card's acceptance, not an afterthought.
    """


class HostNotFound(RuntimeError):
    """No such remote_host_id is registered for this workspace (404) — a
    different failure than "offline" with a different fix (check the id)."""


class HostCommandFailed(RuntimeError):
    """The command itself timed out or failed on aw-backend's side (502)."""


_config_resolver: Callable[[], dict] = lambda: {}


def set_config_resolver(resolver: Callable[[], dict]) -> None:
    """Installed once from ``plugin.activate``; every request below reads
    through it, so a Settings save takes effect on the next tool call with
    no restart."""
    global _config_resolver
    _config_resolver = resolver


def _cfg(host_override: str | None = None) -> tuple[str, str, str, str]:
    try:
        values = _config_resolver() or {}
    except Exception:
        values = {}
    base = (values.get("remote_backend_url") or os.environ.get("AW_BACKEND_URL") or "").rstrip("/")
    workspace = values.get("remote_workspace") or os.environ.get("AW_WORKSPACE") or ""
    token = values.get("remote_token") or os.environ.get("AW_WORKSPACE_HOST_TOKEN") or ""
    host_id = host_override or values.get("remote_host_id") or ""
    missing = [name for name, value in (
        ("AW_BACKEND_URL", base), ("AW_WORKSPACE", workspace),
        ("AW_WORKSPACE_HOST_TOKEN", token), ("remote_host_id", host_id)) if not value]
    if missing:
        raise NotConfigured("aw-remote-hosts is not configured, missing " + ", ".join(missing)
                            + " (remote_host_id is this app's config; the rest come from the workspace)")
    return base, workspace, token, host_id


def configured(host_override: str | None = None) -> bool:
    try:
        _cfg(host_override)
        return True
    except NotConfigured:
        return False


def missing_settings(host_override: str | None = None) -> str:
    """Which settings are absent, for an error message.

    Empty string when everything is present.
    """
    try:
        _cfg(host_override)
        return ""
    except NotConfigured as e:
        return str(e)


def _url(path: str, params: dict | None = None, host_override: str | None = None) -> str:
    base, workspace, _token, host_id = _cfg(host_override)
    url = f"{base}/api/workspaces/{workspace}/remote-hosts/{host_id}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def _call(method: str, path: str, *, body: dict | None = None,
          params: dict | None = None, timeout: float = 60.0,
          host_override: str | None = None) -> dict:
    _base, _ws, token, host_id = _cfg(host_override)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        _url(path, params, host_override), data=data, method=method,
        headers={"Authorization": f"Bearer {token}",
                 **({"Content-Type": "application/json"} if data is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:300]
        if e.code == 409:
            raise HostOffline(
                f"host {host_id} is not connected to aw-backend right now, "
                f"so {method} {path} could not run. ({detail})") from e
        if e.code == 404:
            raise HostNotFound(
                f"no host {host_id!r} is registered for this workspace "
                f"({method} {path}): {detail}") from e
        if e.code == 502:
            raise HostCommandFailed(
                f"{method} {path} failed on host {host_id}: {detail}") from e
        raise RuntimeError(f"remote-host {method} {path} -> {e.code}: {detail}") from e
    return json.loads(raw) if raw.strip() else {}


def exec(command: str, timeout: int = 30, host_override: str | None = None) -> tuple[str, str, int]:
    """Run ``command`` on the linked host, blocking until it finishes.

    Returns ``(stdout, stderr, exit_code)``.
    """
    started = _call("POST", "/exec", body={"command": command, "timeout_s": timeout},
                    host_override=host_override)
    job_id = started.get("job_id")
    if not job_id:
        raise RuntimeError(f"remote-host exec did not return a job_id: {started}")
    result = _call("POST", f"/exec/{job_id}/wait", body={"timeout_s": timeout},
                   timeout=timeout + 10.0, host_override=host_override)
    exit_code = result.get("exit_code")
    if exit_code is None:
        raise HostCommandFailed(
            f"host job {job_id} returned no exit code (status: {result.get('status')})")
    return (result.get("stdout") or "", result.get("stderr") or "", int(exit_code))


def upload(local_path: str, remote_path: str, timeout: float = 300.0,
           host_override: str | None = None) -> dict:
    """Stream a local file to ``remote_path`` on the linked host."""
    _base, _ws, token, _host = _cfg(host_override)
    with open(local_path, "rb") as f:
        payload = f.read()
    req = urllib.request.Request(
        _url("/fs/upload", {"path": remote_path}, host_override), data=payload, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/octet-stream",
                 "Content-Length": str(len(payload))})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:300]
        raise RuntimeError(f"upload of {local_path} -> {remote_path} failed "
                           f"({e.code}): {detail}") from e
    return json.loads(raw) if raw.strip() else {}


def download(remote_path: str, local_path: str, timeout: float = 300.0,
             host_override: str | None = None) -> int:
    """Stream a file OFF the linked host into ``local_path``; returns bytes.

    Exists because the exec channel cannot carry a file: aw-remote-hosts caps
    a job's stdout at 1 MiB and reports exit_code -1 past it. Always stage a
    file on the remote host's own disk (via `simctl io screenshot` / `axe
    describe-ui --raw` redirected to a path) and pull it with this instead of
    trying to read its bytes through exec's stdout.
    """
    _base, _ws, token, _host = _cfg(host_override)
    req = urllib.request.Request(
        _url("/fs/download", {"path": remote_path}, host_override),
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:300]
        raise RuntimeError(f"download of {remote_path} failed ({e.code}): {detail}") from e
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    tmp = local_path + ".part"
    with open(tmp, "wb") as f:
        f.write(payload)
    os.replace(tmp, local_path)
    return len(payload)


def list_hosts() -> list[dict]:
    """The remote hosts linked to this workspace (id, name, online) for the
    Settings host selector. Reads the collection route; no host is addressed."""
    base, workspace, token, _host = _cfg("-")  # the host id is not used by this call
    req = urllib.request.Request(
        f"{base}/api/workspaces/{workspace}/remote-hosts",
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"listing remote hosts failed ({e.code}): {e.read().decode()[:200]}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"listing remote hosts failed: {e}") from e
    items = data.get("hosts") if isinstance(data, dict) else data
    out = []
    for h in items or []:
        if isinstance(h, dict) and h.get("id"):
            out.append({"id": h.get("id"), "name": h.get("friendly_name") or h.get("hostname") or "",
                        "online": h.get("connected"), "os": h.get("os") or ""})
    return out
