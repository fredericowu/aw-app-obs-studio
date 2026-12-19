"""Persisted per-stream restart ledger and the auto-restart gate.

One file per stream (``restarts.json`` in the stream dir) holds the epoch
seconds of every AUTOMATIC restart of that stream's OBS: the watchdog's
RESTART_OBS, the supervisor's relaunch of an OBS that died on its own, and the
monitor's /recover. The cap is a rolling hour over this ledger, so the three
paths share one budget and the count survives an agent restart. A deliberate
Start or Stop never writes here. Stdlib only, Python 3.9; pure except for
``load``/``save``.
"""
import json
import os

WINDOW_S = 3600.0
DEFAULT_AUTO_RESTART = True    # a STREAM's flag default; the global switch has none (see veto)
DEFAULT_CAP = 3
MAX_KEPT = 50


def recent(stamps, now):
    return [t for t in stamps if isinstance(t, (int, float)) and 0 <= now - t < WINDOW_S]


def count(stamps, now):
    return len(recent(stamps, now))


MONITOR_OFF = "monitor is off for this stream"
STREAM_OFF = "auto-restart is off for this stream"
GLOBAL_OFF = "auto-restart is off"
NO_POLICY = "no auto-restart policy has been delivered to the agent"
VETO_REASONS = (MONITOR_OFF, STREAM_OFF, GLOBAL_OFF, NO_POLICY)


def veto(global_cfg, stream_cfg):
    """The reason NOTHING automatic may touch this stream's OBS, or ''. A veto
    stops every automatic action (watchdog output restart, source refresh, output
    start, OBS restart, relaunch of a dead OBS, the autostart revive, /recover);
    the rolling cap (``allowed``) only limits OBS restarts. A policy that was
    never delivered (no ``auto_restart`` in agent.json) vetoes: unknown is not on."""
    if stream_cfg.get("monitor", True) is False:
        return MONITOR_OFF
    if stream_cfg.get("auto_restart", DEFAULT_AUTO_RESTART) is False:
        return STREAM_OFF
    g = global_cfg.get("auto_restart")
    if not isinstance(g, bool):
        return NO_POLICY
    return "" if g else GLOBAL_OFF


def allowed(stamps, now, auto_restart, cap):
    """``(ok, reason)``: may one more automatic restart happen right now."""
    if not auto_restart:
        return False, GLOBAL_OFF
    if count(stamps, now) >= cap:
        return False, "restart cap reached (%d in the last hour)" % cap
    return True, ""


def add(stamps, now):
    return (recent(stamps, now) + [now])[-MAX_KEPT:]


def load(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return [t for t in data.get("restarts", []) if isinstance(t, (int, float))]
    except (OSError, ValueError, AttributeError):
        return []


def save(path, stamps):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"restarts": stamps}, f)
    os.replace(tmp, path)
