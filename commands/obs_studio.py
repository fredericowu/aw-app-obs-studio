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
DESCRIPTION = "status of the OBS YouTube streamer on the linked Mac"
USAGE = """aw-workspace-cli obs-studio status [--json]

State is one of: host_offline, host_not_found, setup_error, not_installed,
installing, stale, unreachable, installed. 'installed' does not mean the
stream is sending (later releases add the stream states).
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


def _call(method: str, path: str) -> tuple[int, dict]:
    key = os.environ.get("AW_WORKSPACE_API_KEY") or _env_file_value("AW_WORKSPACE_API_KEY")
    req = urllib.request.Request(_base() + PREFIX + path, method=method,
                                 headers={"X-Api-Key": key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def _format(st: dict) -> str:
    keys = ("state", "remote_host_id", "os", "arch", "age_s", "error")
    return "\n".join(f"{k + ':':14}{st[k]}" for k in keys if st.get(k) not in (None, ""))


def run(argv: list[str]) -> int:
    args = [a for a in argv if a != "--json"]
    as_json = "--json" in argv
    if not args or args[0] != "status":
        print(USAGE)
        return 0 if not args or args[0] in ("-h", "--help", "help") else 2
    code, st = _call("GET", "/status")
    if code != 200:
        print(f"obs-studio: status request failed ({code})", file=sys.stderr)
        return 1
    print(json.dumps(st, indent=2) if as_json else _format(st))
    return 0 if st.get("state") in ("installed", "sending") else 3
