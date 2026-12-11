"""MCP tool table: status, install, bench, screenshot and key delivery."""
from __future__ import annotations

import json
from typing import Callable

from .. import host, status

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


def _override(args: dict):
    return args.get("remote_host_id") or None


def _obs_install(args: dict) -> str:
    return json.dumps(host.install(_override(args)), indent=2)


def _obs_bench(args: dict) -> str:
    if (args.get("action") or "start") == "result":
        return json.dumps(host.bench_result(_override(args)), indent=2)
    return json.dumps(host.bench_start(int(args.get("seconds") or 120), _override(args)), indent=2)


def _obs_screenshot(args: dict) -> str:
    return json.dumps(host.screenshot(host_override=_override(args)), indent=2)


def _obs_set_office_key(args: dict) -> str:
    # The value is delivered to a 0600 file on the Mac and never echoed back.
    return json.dumps(host.set_office_key(str(args.get("value") or ""), _override(args)))


_HOST_PROP = {"remote_host_id": {"type": "string",
                                 "description": "Override the configured host id for this call."}}

TOOLS = [
    {
        "name": "obs_status",
        "description": "State of the OBS streamer on the linked Mac: host offline, not installed, "
                       "installing, stale, setup error or installed. Never reports healthy by default.",
        "inputSchema": {
            "type": "object",
            "properties": dict(_HOST_PROP),
        },
    },
    {
        "name": "obs_install",
        "description": "Install or upgrade the host agent and the pinned OBS Studio build on the Mac. "
                       "Returns at once; the download and copy run detached. Poll obs_status.",
        "inputSchema": {"type": "object", "properties": dict(_HOST_PROP)},
    },
    {
        "name": "obs_bench",
        "description": "Run the 120 s local-recording benchmark (no stream, no RTMP) or read its result. "
                       "action=start (default) returns at once; action=result returns the measured table.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "result"]},
            "seconds": {"type": "integer", "description": "Recording length, 10-600, default 120."},
            **_HOST_PROP}},
    },
    {
        "name": "obs_screenshot",
        "description": "Capture the OBS program output as a PNG and download it into the workspace .tmp/obs-studio/.",
        "inputSchema": {"type": "object", "properties": dict(_HOST_PROP)},
    },
    {
        "name": "obs_set_office_key",
        "description": "Deliver the read-only Office key (secret aw_office_live_key) to the Mac as a 0600 file. "
                       "The value is never echoed, logged or returned.",
        "inputSchema": {"type": "object", "required": ["value"], "properties": {
            "value": {"type": "string"}, **_HOST_PROP}},
    },
]
HANDLERS = {"obs_status": _obs_status, "obs_install": _obs_install, "obs_bench": _obs_bench,
            "obs_screenshot": _obs_screenshot, "obs_set_office_key": _obs_set_office_key}
