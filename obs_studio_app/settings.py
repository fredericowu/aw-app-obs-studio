"""App config. Tier-1 plugins get the raw stored config with no schema-default
merge, so every default is mirrored here (see apple-automation's plugin.py)."""
from __future__ import annotations

DEFAULTS = {"remote_host_id": "", "max_streams": 2, "monitor_interval_s": 120,
            "auto_restart": True, "restart_cap_per_hour": 3}
AGENT_DIR = "~/.aw-obs-studio"


def resolve(config: dict | None) -> dict:
    cfg = dict(DEFAULTS)
    for key in DEFAULTS:
        value = (config or {}).get(key)
        # not ``if value``: auto_restart=false and restart_cap_per_hour=0 are real settings
        if value is not None and value != "":
            cfg[key] = value
    for key, lo, hi in (("max_streams", 1, 8), ("monitor_interval_s", 30, 3600), ("restart_cap_per_hour", 0, 20)):
        try:
            cfg[key] = max(lo, min(int(cfg[key]), hi))
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    if not isinstance(cfg["auto_restart"], bool):
        cfg["auto_restart"] = str(cfg["auto_restart"]).strip().lower() not in ("false", "0", "no", "off")
    return cfg
