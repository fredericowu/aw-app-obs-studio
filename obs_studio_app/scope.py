"""The page key's scope: make sure it lets the Office page (with ``sound=1``) reach
what it loads. Moved verbatim from the CLI so the Settings panel, the
``obs_ensure_scope`` tool and ``aw-workspace-cli obs-studio ensure-scope`` run one
implementation. No change to the path list or the scope policy: it only ever adds
separate GET-only rules, never edits or removes one, and never prints a key.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


class ScopeError(RuntimeError):
    """The scope could not be read or updated; the message says why."""


def _base() -> str:
    return (os.environ.get("AW_LOCAL_API_URL") or os.environ.get("AW_WORKSPACE_API_URL")
            or f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}").rstrip("/")


def _key() -> str | None:
    key = os.environ.get("AW_WORKSPACE_API_KEY")
    if key:
        return key
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace"), ".aw-workspace")
    try:
        with open(os.path.join(home, ".env"), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("AW_WORKSPACE_API_KEY="):
                    return line.split("=", 1)[1].strip() or None
    except OSError:
        return None
    return None


# GET-only paths the Office page needs with sound=1, per app (mount-relative).
REQUIRED = {"dj": ["/live.m3u8", "/segment"],
            "the-aw-office": ["/dj.js", "/api/dj", "/vendor/hls-1.7.5.min.js", "/reload.js",
                             "/layout.js", "/worldsync.js", "/worldrev.js", "/world_and_rules.json",
                             "/catalogues/core.json", "/models.js",
                              "/gate.js", "/api/status", "/api/world/structure", "/api/world/assets/*",
                              "/gestures.js", "/api/stream", "/cid.js", "/tidy.js", "/ambient.js",
                              "/worldboot.js", "/waitroom.js", "/worldclock.js",
                              "/vendor/GLTFLoader.js", "/vendor/BufferGeometryUtils.js",
                             "/cleanup.js", "/md.js",
                              # code only: /api/ops is full access by design (office-platform-ops-v1), so the
                              # Platform Ops boards draw "Not available for this view" on this key. Never add it.
                              "/ops.js"]}


def _core_call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """A framework route (not under the app prefix), with the workspace key."""
    key = _key()
    headers = {"X-Api-Key": key} if key else {}
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_base() + path, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def _covers(rule: dict, app: str, path: str) -> bool:
    """Does this rule already let GET reach ``path`` on ``app`` (exact or ``/*`` prefix)."""
    if rule.get("app") != app:
        return False
    methods = rule.get("methods")
    if methods and "GET" not in [m.upper() for m in methods]:
        return False
    return any(p == path or (p.endswith("/*") and path.startswith(p[:-1])) for p in rule.get("paths", []))


def merge_required(rules: list) -> tuple[list, bool]:
    """Add one separate GET-only rule per app for the paths no rule covers. Existing
    rules are never edited: the matcher applies every method of a rule to every
    path in it, so widening one would grant unrelated method/path pairs."""
    out = [dict(r) for r in rules]
    changed = False
    for app, paths in REQUIRED.items():
        missing = [p for p in paths if not any(_covers(r, app, p) for r in out)]
        if missing:
            out.append({"app": app, "paths": missing, "methods": ["GET"]})
            changed = True
    return out, changed


def ensure_scope(name: str = "office-live-read", dry_run: bool = False) -> dict:
    code, listing = _core_call("GET", "/api/settings/api-scopes")
    if code != 200:
        raise ScopeError(f"could not read scopes ({code}): needs the workspace key")
    scope = next((s for s in listing.get("scopes", []) if s.get("name") == name), None)
    if scope is None:
        raise ScopeError(f"no scope named '{name}'")
    rules, changed = merge_required(scope.get("rules") or [])
    if changed and not dry_run:
        code, _ = _core_call("PUT", f"/api/settings/api-scopes/{scope['id']}", {"rules": rules})
        if code != 200:
            raise ScopeError(f"scope update refused ({code})")
    return {"scope": name, "changed": changed, "applied": changed and not dry_run}
