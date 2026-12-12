"""``aw-workspace-cli obs-studio`` — status. Auto-discovered from commands/.

Talks to the app's own routes with the workspace API key; holds no state and
never sees the stream key. Every verb returns within 30 s.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

COMMAND = "obs-studio"
DESCRIPTION = "install, benchmark and check the OBS YouTube streamer on the linked Mac"
USAGE = """aw-workspace-cli obs-studio status [<stream>] [--json]
aw-workspace-cli obs-studio install
aw-workspace-cli obs-studio streams list
aw-workspace-cli obs-studio streams add <stream> --page-url URL [--page-key-secret NAME]
                                        [--stream-key-secret NAME] [--rtmp-server URL]
                                        [--audio off|page]
aw-workspace-cli obs-studio streams rm <stream>
aw-workspace-cli obs-studio streams sync-secrets <stream>
aw-workspace-cli obs-studio bench <stream> [--with a,b] [--seconds N]
aw-workspace-cli obs-studio bench --result
aw-workspace-cli obs-studio screenshot <stream>
aw-workspace-cli obs-studio start <stream> [--takeover] [--rtmp-server URL]
aw-workspace-cli obs-studio stop <stream>
aw-workspace-cli obs-studio verify <stream>
aw-workspace-cli obs-studio ensure-scope [<scope-name>] [--dry-run]

A stream id is required wherever a command acts on one stream; there is no
default stream. State is one of: host_offline, host_not_found, setup_error,
not_installed, installing, stale, unreachable; per stream: stopped, starting,
running (OBS up, not streaming), sending, covered, retrying, silent,
setup_error. Only 'sending' means the stream is verified sending; `start`
against a real ingest needs --takeover and never stops another streamer.
ensure-scope idempotently adds the sound=1 paths (GET /live.m3u8, /segment on app `dj`;
/dj.js, /api/dj, hls.js, /reload.js on the-aw-office) to the page key's scope (default office-live-read) with the workspace key
from .env; it never prints a key and never removes a rule.
"""
PREFIX = "/api/apps/obs-studio"


def _env_file_value(name: str) -> str | None:
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace"), ".aw-workspace")
    try:
        with open(os.path.join(home, ".env"), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip() or None
    except OSError:
        return None
    return None


def _base() -> str:
    return (os.environ.get("AW_LOCAL_API_URL") or os.environ.get("AW_WORKSPACE_API_URL")
            or _env_file_value("AW_WORKSPACE_API_URL")
            or f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}").rstrip("/")


def _call(method: str, path: str, timeout: int = 28, body: dict | None = None) -> tuple[int, dict]:
    key = os.environ.get("AW_WORKSPACE_API_KEY") or _env_file_value("AW_WORKSPACE_API_KEY")
    headers = {"X-Api-Key": key} if key else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_base() + PREFIX + path, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


# GET-only paths the Office page needs with sound=1, per app (mount-relative).
REQUIRED = {"dj": ["/live.m3u8", "/segment"],
            "the-aw-office": ["/dj.js", "/api/dj", "/vendor/hls-1.7.5.min.js", "/reload.js",
                             "/layout.js", "/worldsync.js", "/worldrev.js", "/world_and_rules.json",
                             "/catalogues/core.json", "/api/world/structure"]}


def _core_call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """A framework route (not under the app prefix), with the workspace key."""
    key = os.environ.get("AW_WORKSPACE_API_KEY") or _env_file_value("AW_WORKSPACE_API_KEY")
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


def _ensure_scope(rest: list[str]) -> int:
    name = next((a for a in rest if not a.startswith("-")), "office-live-read")
    code, listing = _core_call("GET", "/api/settings/api-scopes")
    if code != 200:
        print(f"obs-studio: could not read scopes ({code}): needs the workspace key", file=sys.stderr)
        return 1
    scope = next((s for s in listing.get("scopes", []) if s.get("name") == name), None)
    if scope is None:
        print(f"obs-studio: no scope named '{name}'", file=sys.stderr)
        return 1
    rules, changed = merge_required(scope.get("rules") or [])
    if changed and "--dry-run" not in rest:
        code, _ = _core_call("PUT", f"/api/settings/api-scopes/{scope['id']}", {"rules": rules})
        if code != 200:
            print(f"obs-studio: scope update refused ({code})", file=sys.stderr)
            return 1
    print(json.dumps({"scope": name, "changed": changed,
                      "applied": changed and "--dry-run" not in rest}, indent=2))
    return 0


def _format(st: dict) -> str:
    keys = ("state", "remote_host_id", "os", "arch", "age_s", "error")
    lines = [f"{k + ':':14}{st[k]}" for k in keys if st.get(k) not in (None, "")]
    for sid, entry in sorted((st.get("streams") or {}).items()):
        extra = f"  {entry['error']}" if entry.get("error") else ""
        lines.append(f"  stream {sid}: {entry.get('state')} (slot {entry.get('slot')}){extra}")
    return "\n".join(lines)


def _flag(rest: list[str], name: str) -> str | None:
    return rest[rest.index(name) + 1] if name in rest and rest.index(name) + 1 < len(rest) else None


def _need_stream(rest: list[str], verb: str) -> str | None:
    if not rest or rest[0].startswith("-"):
        print(f"obs-studio: {verb} requires a stream id (there is no default stream)", file=sys.stderr)
        return None
    return rest[0]


def _show(code: int, out: dict) -> int:
    print(json.dumps(out, indent=2))
    return 0 if code == 200 and out.get("ok", True) else 1


def _action(verb: str, rest: list[str]) -> int:
    if verb == "install":
        return _show(*_call("POST", "/install"))
    if verb == "bench" and "--result" in rest:
        return _show(*_call("GET", "/bench"))
    stream = _need_stream(rest, verb)
    if stream is None:
        return 2
    if verb == "screenshot":
        return _show(*_call("POST", f"/streams/{stream}/screenshot"))
    if verb == "stop":
        return _show(*_call("POST", f"/streams/{stream}/stop"))
    if verb == "verify":
        return _show(*_call("GET", f"/streams/{stream}/verify"))
    if verb == "start":
        query = "takeover=true" if "--takeover" in rest else "takeover=false"
        if _flag(rest, "--rtmp-server"):
            query += "&rtmp_server=" + urllib.parse.quote(_flag(rest, "--rtmp-server"), safe="")
        return _show(*_call("POST", f"/streams/{stream}/start?{query}"))
    try:
        if "--seconds" in rest and _flag(rest, "--seconds") is None:
            raise ValueError("missing value")
        seconds = int(_flag(rest, "--seconds") or 120)
    except ValueError:
        print("obs-studio: --seconds requires an integer", file=sys.stderr)
        return 2
    with_streams = _flag(rest, "--with") or ""
    return _show(*_call("POST", f"/streams/{stream}/bench?seconds={seconds}&with_streams={with_streams}"))


def _streams(rest: list[str]) -> int:
    sub = rest[0] if rest else "list"
    if sub == "list":
        return _show(*_call("GET", "/streams"))
    stream = _need_stream(rest[1:], f"streams {sub}")
    if stream is None:
        return 2
    if sub == "rm":
        return _show(*_call("DELETE", f"/streams/{stream}"))
    if sub == "sync-secrets":
        return _show(*_call("POST", f"/streams/{stream}/sync-secrets"))
    if sub == "add":
        page_url = _flag(rest, "--page-url")
        if not page_url:
            print("obs-studio: streams add requires --page-url", file=sys.stderr)
            return 2
        spec = {"id": stream, "page_url": page_url}
        for flag, key in (("--page-key-secret", "page_key_secret"),
                          ("--stream-key-secret", "stream_key_secret"), ("--audio", "audio"),
                          ("--rtmp-server", "rtmp_server")):
            if _flag(rest, flag):
                spec[key] = _flag(rest, flag)
        return _show(*_call("POST", "/streams", body=spec))
    print(USAGE)
    return 2


def run(argv: list[str]) -> int:
    args = [a for a in argv if a != "--json"]
    as_json = "--json" in argv
    verb = args[0] if args else ""
    if verb in ("install", "bench", "screenshot", "start", "stop", "verify"):
        return _action(verb, args[1:])
    if verb == "streams":
        return _streams(args[1:])
    if verb == "ensure-scope":
        return _ensure_scope(args[1:])
    if verb != "status":
        print(USAGE)
        return 0 if not args or verb in ("-h", "--help", "help") else 2
    stream = args[1] if len(args) > 1 and not args[1].startswith("-") else ""
    code, st = _call("GET", "/status" + (f"?stream={stream}" if stream else ""))
    if code != 200:
        print(f"obs-studio: status request failed ({code}): {st.get('error', '')}", file=sys.stderr)
        return 1
    print(json.dumps(st, indent=2) if as_json else _format(st))
    return 0 if st.get("state") in ("stopped", "starting", "running", "sending") else 3
