"""App config. Tier-1 plugins get the raw stored config with no schema-default
merge, so every default is mirrored here (see apple-automation's plugin.py)."""
from __future__ import annotations

DEFAULTS = {"remote_host_id": ""}
AGENT_DIR = "~/.aw-obs-studio"


def resolve(config: dict | None) -> dict:
    cfg = dict(DEFAULTS)
    for key in DEFAULTS:
        value = (config or {}).get(key)
        if value:
            cfg[key] = value
    return cfg
