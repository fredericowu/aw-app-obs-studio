"""MCP tool table. PR 1 ships ``obs_status`` only."""
from __future__ import annotations

import json
from typing import Callable

from .. import status

_config_resolver: Callable[[], dict] = lambda: {}


def set_config_resolver(resolver: Callable[[], dict]) -> None:
    global _config_resolver
    _config_resolver = resolver


def current_config() -> dict:
    try:
        return _config_resolver() or {}
    except Exception:  # noqa: BLE001
        return {}


def _obs_status(args: dict) -> str:
    return json.dumps(status.obs_status(current_config(), args.get("remote_host_id") or None),
                      indent=2)


TOOLS = [
    {
        "name": "obs_status",
        "description": "State of the OBS streamer on the linked Mac: host offline, not installed, "
                       "installing, stale, setup error or installed. Never reports healthy by default.",
        "inputSchema": {
            "type": "object",
            "properties": {"remote_host_id": {"type": "string",
                                              "description": "Override the configured host id for this call."}},
        },
    },
]
HANDLERS = {"obs_status": _obs_status}
