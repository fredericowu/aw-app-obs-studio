"""``aw-workspace-cli obs-studio`` — status. Auto-discovered from commands/.

Talks to the app's own routes with the workspace API key; holds no state and
never sees the stream key. Every verb returns within 30 s.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

COMMAND = "obs-studio"
DESCRIPTION = "install, benchmark and check the OBS YouTube streamer on the linked Mac"
USAGE = """aw-workspace-cli obs-studio status [--json]
aw-workspace-cli obs-studio install
aw-workspace-cli obs-studio bench [--seconds N] [--result]
aw-workspace-cli obs-studio screenshot

State is one of: host_offline, host_not_found, setup_error, not_installed,
installing, stale, unreachable, stopped, starting, running. 'stopped' and
'running' mean the agent and OBS are installed; they do not mean a stream is
sending (later releases add the stream states).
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


def _call(method: str, path: str, timeout: int = 28) -> tuple[int, dict]:
    key = os.environ.get("AW_WORKSPACE_API_KEY") or _env_file_value("AW_WORKSPACE_API_KEY")
    req = urllib.request.Request(_base() + PREFIX + path, method=method,
                                 headers={"X-Api-Key": key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def _format(st: dict) -> str:
    keys = ("state", "remote_host_id", "os", "arch", "age_s", "error")
    return "\n".join(f"{k + ':':14}{st[k]}" for k in keys if st.get(k) not in (None, ""))


def _action(verb: str, rest: list[str]) -> int:
    if verb == "bench" and "--result" in rest:
        method, path = "GET", "/bench"
    elif verb == "bench":
        try:
            seconds = int(rest[rest.index("--seconds") + 1]) if "--seconds" in rest else 120
        except (IndexError, ValueError):
            print("obs-studio: --seconds requires an integer", file=sys.stderr)
            return 2
        method, path = "POST", f"/bench?seconds={seconds}"
    else:
        method, path = "POST", f"/{verb}"
    code, out = _call(method, path)
    print(json.dumps(out, indent=2))
    return 0 if code == 200 and out.get("ok", True) else 1


def run(argv: list[str]) -> int:
    args = [a for a in argv if a != "--json"]
    as_json = "--json" in argv
    verb = args[0] if args else ""
    if verb in ("install", "bench", "screenshot"):
        return _action(verb, args[1:])
    if verb != "status":
        print(USAGE)
        return 0 if not args or verb in ("-h", "--help", "help") else 2
    code, st = _call("GET", "/status")
    if code != 200:
        print(f"obs-studio: status request failed ({code})", file=sys.stderr)
        return 1
    print(json.dumps(st, indent=2) if as_json else _format(st))
    return 0 if st.get("state") in ("stopped", "starting", "running", "sending") else 3
