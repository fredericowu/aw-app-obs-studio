"""Everything the app does on the Mac: install the pinned OBS build and the
host agent, and talk to the agent over loopback through remote-host exec.

No secret ever appears in an exec command string: the agent's control token
is read on the Mac (``$(cat ...)``) and key files travel through fs/upload.
Every call here returns within the 30 s budget; the install itself runs
detached on the Mac and is observed through its state file.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import tempfile
import time

from . import registry, remote_host

OBS_VERSION = "33.0.3"
OBS_URL = ("https://github.com/obsproject/obs-studio/releases/download/"
           f"{OBS_VERSION}/OBS-Studio-{OBS_VERSION}-macOS-Apple.dmg")
# Published digest of the release asset (GitHub API, asset.digest). A different
# file fails the install; nothing is ever run from an unverified download.
OBS_SHA256 = "92212873b6f84c54285203cac3f846590ac00dfad76b312cf266100ff5edf0c8"

LABEL = "com.aw.obs-studio-agent"
AGENT_SRC = pathlib.Path(__file__).parent / "agent"
AGENT_FILES = ("agent.py", "streams.py", "relay.py", "obs_ws.py", "watchdog.py", "ledger.py")
CONTROL = "http://127.0.0.1:47810"
CALL_TIMEOUT_S = 25


def shipped_agent_version() -> int | None:
    """AGENT_VERSION of the agent files this app would upload (read, not imported:
    agent.py is a script with side effects)."""
    try:
        text = (AGENT_SRC / "agent.py").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^AGENT_VERSION\s*=\s*(\d+)", text, re.M)
    return int(match.group(1)) if match else None


class AgentError(RuntimeError):
    """The host agent answered with an error, or did not answer."""


PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{label}</string>
<key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>{home}/.aw-obs-studio/agent/agent.py</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>ProcessType</key><string>Interactive</string>
<key>StandardOutPath</key><string>{home}/.aw-obs-studio/logs/launchd.log</string>
<key>StandardErrorPath</key><string>{home}/.aw-obs-studio/logs/launchd.log</string>
</dict></plist>
"""


def render_plist(home: str) -> str:
    return PLIST.format(label=LABEL, home=home)


def _exec(command: str, host_override: str | None, timeout: int = CALL_TIMEOUT_S) -> str:
    out, err, code = remote_host.exec(command, timeout=timeout, host_override=host_override)
    if code != 0:
        raise AgentError(f"host command failed ({code}): {(err or out)[:200]}")
    return out


def install(host_override: str | None = None) -> dict:
    """Upload the agent, register the LaunchAgent, start the detached OBS
    install. Idempotent: re-running upgrades the agent files in place."""
    home = _exec("echo $HOME", host_override, 15).strip()
    if not home.startswith("/"):
        raise AgentError("could not resolve the Mac home directory")
    root = f"{home}/.aw-obs-studio"
    _exec(f"mkdir -p {shlex.quote(home)}/Library/LaunchAgents {shlex.quote(root)}/agent {shlex.quote(root)}/logs "
          f"{shlex.quote(root)}/secrets && chmod 700 {shlex.quote(root)} "
          f"{shlex.quote(root)}/secrets", host_override, 15)
    for name in AGENT_FILES:
        remote_host.upload(str(AGENT_SRC / name), f"{root}/agent/{name}", host_override=host_override)
    remote_host.upload(str(AGENT_SRC / "install.sh"), f"{root}/install.sh", host_override=host_override)
    with tempfile.NamedTemporaryFile("w", suffix=".plist", delete=False) as tmp:
        tmp.write(render_plist(home))
    try:
        remote_host.upload(tmp.name, f"{home}/Library/LaunchAgents/{LABEL}.plist",
                           host_override=host_override)
    finally:
        os.unlink(tmp.name)
    plist = shlex.quote(f"{home}/Library/LaunchAgents/{LABEL}.plist")
    # Detached: the download and copy take a minute, far past the 30 s budget.
    _exec(
        f"chmod 755 {shlex.quote(root)}/install.sh && "
        f"(nohup {shlex.quote(root)}/install.sh {shlex.quote(OBS_URL)} {OBS_SHA256} {OBS_VERSION} "
        f">{shlex.quote(root)}/logs/install.log 2>&1 &) ; "
        f"launchctl bootout gui/$(id -u)/{LABEL} 2>/dev/null; "
        f"launchctl bootstrap gui/$(id -u) {plist} && echo bootstrapped",
        host_override)
    return {"state": "installing", "obs_version": OBS_VERSION, "sha256": OBS_SHA256}


def agent_call(path: str, body: dict | None = None, host_override: str | None = None,
               method: str | None = None) -> dict:
    method = method or ("POST" if body is not None else "GET")
    cmd = (f"curl -s -m {CALL_TIMEOUT_S - 5} -X {method} "
           "-H \"X-Aw-Token: $(cat $HOME/.aw-obs-studio/secrets/control.token 2>/dev/null)\" ")
    if body is not None:
        cmd += f"-d {shlex.quote(json.dumps(body))} "
    cmd += shlex.quote(CONTROL + path)
    out = _exec(cmd, host_override)
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise AgentError("the host agent is not answering") from exc
    if isinstance(data, dict) and data.get("error"):
        raise AgentError(str(data["error"])[:300])
    return data


MONITOR_MIN_AGENT = 5   # first agent whose restart gate reads a stream's ``monitor``
AUTO_RESTART_MIN_AGENT = 7   # first agent with the per-stream auto_restart flag and the veto over every automatic path
AUDIO_UPSTREAM_MIN_AGENT = 6   # first agent whose relay routes /api/apps/dj/* to ``audio_upstream``


def stream_put(spec: dict, max_streams: int, host_override: str | None = None,
               policy: dict | None = None) -> dict:
    """Create or update a stream on the Mac. The spec holds no secret. ``policy`` is the
    global restart policy ({auto_restart, restart_cap_per_hour}); it rides in the same
    /settings call so the Mac never holds a stream without the policy that governs it."""
    body = {"max_streams": int(max_streams)}
    if policy:
        body.update(auto_restart=bool(policy["auto_restart"]),
                    restart_cap_per_hour=int(policy["restart_cap_per_hour"]))
    agent_call("/settings", body, host_override)
    sid = registry.require_id(spec.get("id"))
    need = [(MONITOR_MIN_AGENT, "monitor=false")] if spec.get("monitor") is False else []
    if spec.get("auto_restart") is False:
        need.append((AUTO_RESTART_MIN_AGENT, "auto_restart=false"))
    if spec.get("audio_upstream"):
        need.append((AUDIO_UPSTREAM_MIN_AGENT, "audio_upstream"))
    if need:
        # an older agent drops an unknown key (``monitor``, ``auto_restart``, ``audio_upstream``) and would run the
        # stream without it: ask BEFORE the PUT, which would create the stream there
        ver = agent_call("/state", None, host_override).get("agent_version")
        for minimum, what in need:
            if not isinstance(ver, int) or ver < minimum:
                raise AgentOutOfDate(f"agent out of date: it cannot honor {what} for this stream; "
                                     "Install / Update OBS in Settings")
    return agent_call(f"/streams/{sid}", spec, host_override, method="PUT")


class AgentOutOfDate(AgentError):
    """The Mac agent predates a verb the app now uses: update it from Settings."""


def agent_settings(auto_restart: bool, restart_cap_per_hour: int, host_override: str | None = None) -> dict:
    """Tell the Mac agent the restart policy its own watchdog must obey."""
    try:
        return agent_call("/settings", {"auto_restart": bool(auto_restart),
                                        "restart_cap_per_hour": int(restart_cap_per_hour)}, host_override)
    except AgentError as exc:
        if "max_streams must" in str(exc):   # an agent older than v4 only knows max_streams
            raise AgentOutOfDate("agent out of date: it cannot take the restart policy; "
                                 "Install / Update OBS in Settings") from None
        raise


def stream_recover(stream_id: str, host_override: str | None = None) -> dict:
    """Restart ONE intended-running stream's OBS on the Mac, keeping its intent.
    An old agent answers 404: that is reported, never worked around with stop/start."""
    sid = registry.require_id(stream_id)
    try:
        return agent_call(f"/streams/{sid}/recover", {}, host_override)
    except AgentError as exc:
        if str(exc).strip() == "not found":
            raise AgentOutOfDate("agent out of date: it has no /recover; Install / Update OBS in Settings") from None
        raise


def stream_delete(stream_id: str, host_override: str | None = None) -> dict:
    sid = registry.require_id(stream_id)
    return agent_call(f"/streams/{sid}", None, host_override, method="DELETE")


def host_streams(host_override: str | None = None) -> dict:
    """Streams the agent actually runs, for comparison with the registry."""
    return agent_call("/streams", None, host_override).get("streams", {})


def sync_page_key(stream_id: str, value: str, host_override: str | None = None,
                  filename: str = "page.key") -> dict:
    """Deliver a stream's page key (or, with ``filename="audio.key"``, its audio key)
    to its 0600 file on the Mac. The value only ever travels through fs/upload, never
    an exec command string."""
    sid = registry.require_id(stream_id)
    if filename not in ("page.key", "audio.key"):
        raise AgentError("unknown key file")
    if not value or len(value) > 512 or any(c.isspace() for c in value):
        raise AgentError("key looks malformed")
    home = _exec("echo $HOME", host_override, 15).strip()
    dest = f"{home}/.aw-obs-studio/streams/{sid}/secrets/{filename}"
    fd, path = tempfile.mkstemp(suffix=".key")
    try:
        os.write(fd, value.encode())
        os.close(fd)
        os.chmod(path, 0o600)
        remote_host.upload(path, dest, host_override=host_override)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    _exec(f"chmod 600 {shlex.quote(dest)}", host_override, 15)
    return {"ok": True, "stream": sid}


def sync_stream_key(stream_id: str, key: str, server: str, host_override: str | None = None) -> dict:
    """Deliver the stream key as ``session.json`` (0600, inside the 0700 stream
    dir). The key only ever travels in the upload body: never in an exec
    command string, so never in ``ps`` or an echoed command line."""
    sid = registry.require_id(stream_id)
    if not key or len(key) > 512 or any(c.isspace() for c in key):
        raise AgentError("stream key looks malformed")
    home = _exec("echo $HOME", host_override, 15).strip()
    dest = f"{home}/.aw-obs-studio/streams/{sid}/secrets/session.json"
    fd, path = tempfile.mkstemp(suffix=".json")
    try:
        os.write(fd, json.dumps({"server": server, "key": key}).encode())
        os.close(fd)
        os.chmod(path, 0o600)
        remote_host.upload(path, dest, host_override=host_override)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    _exec(f"chmod 600 {shlex.quote(dest)}", host_override, 15)
    return {"ok": True, "stream": sid}


def stream_start(stream_id: str, takeover: bool, server: str, host_override: str | None = None) -> dict:
    sid = registry.require_id(stream_id)
    return agent_call(f"/streams/{sid}/stream/start", {"takeover": bool(takeover), "server": server},
                      host_override)


def stream_stop(stream_id: str, host_override: str | None = None) -> dict:
    sid = registry.require_id(stream_id)
    return agent_call(f"/streams/{sid}/stream/stop", {}, host_override)


def stream_verify(stream_id: str, host_override: str | None = None) -> dict:
    sid = registry.require_id(stream_id)
    return agent_call(f"/streams/{sid}/verify", None, host_override)


def key_check(stream_id: str, nonce: str, host_override: str | None = None) -> dict:
    """The agent's HMAC of ``nonce`` under the key it holds. The nonce is not a
    secret; the answer proves possession without the key or a stable hash
    leaving the Mac."""
    sid = registry.require_id(stream_id)
    return agent_call(f"/streams/{sid}/key/check", {"nonce": nonce}, host_override)


def bench_start(stream_id: str, seconds: int = 120, with_streams: list | None = None,
                host_override: str | None = None) -> dict:
    sid = registry.require_id(stream_id)
    others = [registry.require_id(i) for i in (with_streams or [])]
    return agent_call(f"/streams/{sid}/bench/start",
                      {"seconds": int(seconds), "with": others}, host_override)


def bench_result(host_override: str | None = None) -> dict:
    return agent_call("/bench", None, host_override)


def screenshot(stream_id: str, dest_dir: str | None = None, host_override: str | None = None) -> dict:
    sid = registry.require_id(stream_id)
    remote = agent_call(f"/streams/{sid}/screenshot", {}, host_override)["path"]
    base = pathlib.Path(dest_dir or os.path.join(
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace"), ".tmp", "obs-studio"))
    local = base / f"obs-{sid}-{int(time.time())}.png"
    size = remote_host.download(remote, str(local), host_override=host_override)
    return {"path": str(local), "bytes": size}
