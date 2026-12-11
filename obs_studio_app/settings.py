"""App config. Tier-1 plugins get the raw stored config with no schema-default
merge, so every default is mirrored here (see apple-automation's plugin.py)."""
from __future__ import annotations

DEFAULTS = {"remote_host_id": "", "max_streams": 2}
AGENT_DIR = "~/.aw-obs-studio"


def resolve(config: dict | None) -> dict:
    cfg = dict(DEFAULTS)
    for key in DEFAULTS:
        value = (config or {}).get(key)
        if value:
            cfg[key] = value
    try:
        cfg["max_streams"] = max(1, min(int(cfg["max_streams"]), 8))
    except (TypeError, ValueError):
        cfg["max_streams"] = DEFAULTS["max_streams"]
    return cfg
