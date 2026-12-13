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
DEFAULT_AUTO_RESTART = True
DEFAULT_CAP = 3
MAX_KEPT = 50


def recent(stamps, now):
    return [t for t in stamps if isinstance(t, (int, float)) and 0 <= now - t < WINDOW_S]


def count(stamps, now):
    return len(recent(stamps, now))


def allowed(stamps, now, auto_restart, cap):
    """``(ok, reason)``: may one more automatic restart happen right now."""
    if not auto_restart:
        return False, "auto-restart is off"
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
