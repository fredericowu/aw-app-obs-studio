"""``obs_status``: what is true about the Mac right now, with each failure
reported as itself and never as healthy.

States reported here (stream states: stopped, starting, running (OBS up, not
streaming), sending, covered (the page cover is showing), retrying (the watchdog
is recovering), silent (audio mode page, input meter flat 60 s), setup_error): ``setup_error`` (app not configured), ``host_not_found``,
``host_offline``, ``not_installed``, ``installing``, ``installed``,
``stale`` (the agent's own state file stopped updating) and ``unreachable``
(the host answered but the probe did not).
"""
from __future__ import annotations

import json
import time

from . import remote_host, settings

STALE_AFTER_S = 180
PROBE_TIMEOUT_S = 12

# One round trip. No secret is read, nothing is written. The state file is
# the host agent's own (agent.py writes it; PR 2).
PROBE = (
    "echo OS=$(sw_vers -productVersion 2>/dev/null) ARCH=$(uname -m); "
    "if [ -f \"$HOME/.aw-obs-studio/state.json\" ]; then "
    "echo STATE=$(cat \"$HOME/.aw-obs-studio/state.json\" | tr -d '\\n'); "
    "else echo STATE=NONE; fi; "
    "if [ -f \"$HOME/.aw-obs-studio/install.json\" ]; then "
    "echo INSTALL=$(cat \"$HOME/.aw-obs-studio/install.json\" | tr -d '\\n'); fi"
)


def _parse_probe(out: str) -> tuple[dict, dict | None, dict | None]:
    facts: dict = {}
    state: dict | None = None
    install: dict | None = None
    for line in out.splitlines():
        if line.startswith("INSTALL="):
            try:
                loaded = json.loads(line[len("INSTALL="):])
            except ValueError:
                loaded = None
            install = loaded if isinstance(loaded, dict) else None
            continue
        if line.startswith("OS="):
            for part in line.split():
                key, _, value = part.partition("=")
                facts[key.lower()] = value
        elif line.startswith("STATE="):
            raw = line[len("STATE="):].strip()
            if raw and raw != "NONE":
                try:
                    state = json.loads(raw)
                except ValueError:
                    state = None
                if not isinstance(state, dict) or not isinstance(state.get("state"), str) \
                        or not state["state"]:
                    state = {"state": "setup_error",
                             "error": "state.json is not an object with a state"}
    return facts, state, install


def classify(state: dict | None, now: float | None = None, install: dict | None = None) -> dict:
    """Turn the agent's state file (or its absence) into a reportable state.

    The installer's own file explains the gap before the agent first writes
    its state: an install in flight is ``installing``, a failed one is a
    ``setup_error`` carrying the installer's message."""
    if state is None:
        if install and install.get("phase") == "failed":
            return {"state": "setup_error", "error": str(install.get("error") or "install failed")}
        if install and not install.get("done"):
            return {"state": "installing", "phase": install.get("phase")}
        return {"state": "not_installed"}
    if not isinstance(state, dict) or not isinstance(state.get("state"), str) or not state["state"]:
        return {"state": "setup_error", "error": "agent state is not an object with a state"}
    now = time.time() if now is None else now
    updated = state.get("updated_at")
    if isinstance(updated, (int, float)) and now - updated > STALE_AFTER_S:
        return {"state": "stale", "age_s": int(now - updated), "agent_state": state.get("state")}
    return {"state": state["state"], **({"error": state["error"]} if state.get("error") else {})}


def obs_status(config: dict | None, host_override: str | None = None, now: float | None = None) -> dict:
    cfg = settings.resolve(config)
    host_id = host_override or cfg["remote_host_id"]
    out: dict = {"remote_host_id": host_id, "checked_at": int(time.time() if now is None else now)}
    try:
        stdout, stderr, code = remote_host.exec(PROBE, timeout=PROBE_TIMEOUT_S,
                                                host_override=host_override)
    except remote_host.NotConfigured as exc:
        return {**out, "state": "setup_error", "error": str(exc)}
    except remote_host.HostOffline as exc:
        return {**out, "state": "host_offline", "error": str(exc)}
    except remote_host.HostNotFound as exc:
        return {**out, "state": "host_not_found", "error": str(exc)}
    except (remote_host.HostCommandFailed, RuntimeError, OSError) as exc:
        return {**out, "state": "unreachable", "error": str(exc)[:300]}
    if code != 0:
        return {**out, "state": "unreachable", "error": f"probe exit {code}: {stderr[:200]}"}
    facts, agent_state, install = _parse_probe(stdout)
    result = {**out, **facts, **classify(agent_state, now, install)}
    if isinstance((agent_state or {}).get("agent_version"), int):
        result["agent_version"] = agent_state["agent_version"]
    if result["state"] not in ("stale", "not_installed", "installing", "setup_error") \
            and isinstance((agent_state or {}).get("streams"), dict):
        result["agent_streams"] = agent_state["streams"]
        if isinstance(agent_state.get("policy"), dict):
            result["agent_policy"] = agent_state["policy"]
        if isinstance(agent_state.get("listeners"), dict):
            result["listeners"] = agent_state["listeners"]
    return result


def policy_view(spec: dict, mac: dict | None) -> dict:
    """What is saved beside what the Mac enforces. ``veto`` leads: a dead held stream under a
    veto still reads ``starting`` or ``retrying`` from the agent's own state label, so a
    reader must look at ``veto`` first. ``in_sync`` is None with no agent data (unknown)."""
    saved = {"monitor": spec.get("monitor", True) is not False,
             "auto_restart": spec.get("auto_restart", True) is not False}
    if not isinstance(mac, dict):
        return {"recovery": {"saved": saved, "enforced": None, "veto": None, "in_sync": None}}
    enforced = {"monitor": bool(mac.get("monitor", True)),
                "auto_restart": bool(mac.get("stream_auto_restart", True)),
                "restarts_allowed": bool(mac.get("auto_restart_enforced")),
                "global_auto_restart": mac.get("global_auto_restart")}
    in_sync = enforced["monitor"] == saved["monitor"] and enforced["auto_restart"] == saved["auto_restart"]
    return {"recovery": {"saved": saved, "enforced": enforced, "veto": mac.get("veto") or "", "in_sync": in_sync}}


def global_policy_view(out: dict, cfg: dict) -> dict:
    """The saved global switch beside the one the Mac reports; ``in_sync`` None = unknown."""
    mac = out.get("agent_policy")
    saved = {"auto_restart": cfg["auto_restart"], "restart_cap_per_hour": cfg["restart_cap_per_hour"]}
    if not isinstance(mac, dict):
        return {"saved": saved, "enforced": None, "in_sync": None}
    enforced = {"auto_restart": mac.get("auto_restart"), "restart_cap_per_hour": mac.get("restart_cap_per_hour")}
    return {"saved": saved, "enforced": enforced, "in_sync": enforced == saved}


def with_streams(out: dict, registered: dict) -> dict:
    """Merge the app's registry with what the agent reports, one entry per
    stream. A stream known to only one side is reported as such, never as
    healthy; with no agent data the per-stream state is ``unknown``."""
    host_side = out.get("agent_streams")
    merged: dict = {}
    for sid, spec in sorted(registered.items()):
        entry = {"slot": spec.get("slot"), "registered": True}
        if host_side is None:
            entry.update(state="unknown", error=f"host state is {out.get('state')}")
        elif sid not in host_side:
            entry.update(state="missing_on_host",
                         error="registered here but the Mac has no such stream: run obs_stream_reconcile")
        else:
            h = host_side[sid]
            entry.update(state=h.get("state", "unknown"), obs=h.get("obs"), page_key=h.get("page_key"),
                         ports=h.get("ports"), page=h.get("page"), key_delivered=h.get("key_delivered"),
                         streaming=h.get("streaming"), takeover=h.get("takeover"),
                         watchdog=h.get("watchdog"), audio=h.get("audio"), intended=h.get("intended"),
                         restarts_last_hour=h.get("restarts_last_hour"),
                         auto_restart_blocked=h.get("auto_restart_blocked"),
                         monitor=spec.get("monitor", True))
            entry.update(policy_view(spec, h.get("policy")))
            if h.get("error"):
                entry["error"] = h["error"]
        merged[sid] = entry
    for sid, h in sorted((host_side or {}).items()):
        if sid not in registered:
            merged[sid] = {"slot": h.get("slot"), "registered": False, "state": "not_in_registry",
                           "error": "the Mac runs this stream but the app does not know it"}
    return {**{k: v for k, v in out.items() if k != "agent_streams"}, "streams": merged}
