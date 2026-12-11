"""MCP tool table. ``stream`` is a REQUIRED parameter on every tool that acts
on one stream (bench, screenshot, ...): there is deliberately no default, so a
typo can never quietly mean "office" and touch the wrong broadcast."""
from __future__ import annotations

import json
from typing import Callable

from .. import host, registry, remote_host, secrets_client, settings, status

_config_resolver: Callable[[], dict] = lambda: {}


def set_config_resolver(resolver: Callable[[], dict]) -> None:
    global _config_resolver
    _config_resolver = resolver


def current_config() -> dict:
    try:
        return _config_resolver() or {}
    except Exception:  # noqa: BLE001
        return {}


def _override(args: dict):
    return args.get("remote_host_id") or None


def _reg() -> registry.Registry:
    return registry.Registry()


def _max_streams() -> int:
    return settings.resolve(current_config())["max_streams"]


def _stream_arg(args: dict) -> str:
    return registry.require_id(args.get("stream"))


def _known_stream(args: dict) -> str:
    sid = _stream_arg(args)
    _reg().get(sid)  # RegistryError: unknown stream
    return sid


def _obs_status(args: dict) -> str:
    out = status.obs_status(current_config(), _override(args))
    out = status.with_streams(out, _reg().list())
    if args.get("stream"):
        sid = _stream_arg(args)
        entry = (out.get("streams") or {}).get(sid)
        if entry is None:
            raise registry.RegistryError(f"unknown stream '{sid}'")
        out = {k: v for k, v in out.items() if k != "streams"} | {"stream": sid, **entry}
    return json.dumps(out, indent=2)


def _obs_install(args: dict) -> str:
    return json.dumps(host.install(_override(args)), indent=2)


def _obs_stream_list(args: dict) -> str:
    out = status.obs_status(current_config(), _override(args))
    return json.dumps(status.with_streams(out, _reg().list()).get("streams", {}), indent=2)


def _sync_page_key(sid: str, entry: dict, override) -> dict:
    name = entry.get("page_key_secret")
    if not name:
        return {"page_key": "not configured (no page_key_secret on this stream)"}
    value = secrets_client.fetch_secret(name, f"obs-studio: deliver the page key for stream {sid}")
    host.sync_page_key(sid, value, override)
    return {"page_key": "synced"}


def _obs_stream_add(args: dict) -> str:
    spec = {k: v for k, v in args.items() if k != "remote_host_id"}
    entry = _reg().add(spec, _max_streams())
    try:
        host.stream_put(entry, _max_streams(), _override(args))
    except Exception:
        _reg().remove(entry["id"])  # nothing half-registered on a failed push
        raise
    result: dict = {"stream": entry}
    try:
        result.update(_sync_page_key(entry["id"], entry, _override(args)))
    except (secrets_client.SecretError, host.AgentError, remote_host.HostCommandFailed) as exc:
        result["page_key"] = f"not synced: {exc}"
    return json.dumps(result, indent=2)


def _obs_stream_reconcile(args: dict) -> str:
    """Push a registered stream's stored spec and slot to the Mac again (for a
    stream reported ``missing_on_host``) and re-sync its page key."""
    sid = _known_stream(args)
    entry = _reg().get(sid)
    host.stream_put(entry, _max_streams(), _override(args))
    result: dict = {"stream": entry}
    try:
        result.update(_sync_page_key(sid, entry, _override(args)))
    except (secrets_client.SecretError, host.AgentError, remote_host.HostCommandFailed) as exc:
        result["page_key"] = f"not synced: {exc}"
    return json.dumps(result, indent=2)


def _obs_stream_remove(args: dict) -> str:
    sid = _stream_arg(args)
    try:
        host.stream_delete(sid, _override(args))
    except host.AgentError as exc:
        if "unknown stream" not in str(exc):
            raise
    _reg().remove(sid)
    return json.dumps({"ok": True, "removed": sid})


def _obs_stream_sync_secrets(args: dict) -> str:
    sid = _known_stream(args)
    return json.dumps({"stream": sid, **_sync_page_key(sid, _reg().get(sid), _override(args))})


def _obs_bench(args: dict) -> str:
    if (args.get("action") or "start") == "result":
        return json.dumps(host.bench_result(_override(args)), indent=2)
    sid = _known_stream(args)
    others = [registry.require_id(i) for i in (args.get("with_streams") or [])]
    for other in others:
        _reg().get(other)
    return json.dumps(host.bench_start(
        sid, int(args.get("seconds") or 120), others, _override(args)), indent=2)


def _obs_screenshot(args: dict) -> str:
    return json.dumps(host.screenshot(_known_stream(args), host_override=_override(args)), indent=2)


_HOST_PROP = {"remote_host_id": {"type": "string",
                                 "description": "Override the configured host id for this call."}}
_STREAM = {"type": "string", "description": "Stream id, e.g. 'office'. Required: there is no default stream."}
_VIDEO = {k: {"type": "integer"} for k in registry.VIDEO_KEYS}

TOOLS = [
    {
        "name": "obs_status",
        "description": "State of the OBS streamer on the linked Mac: host offline, not installed, installing, "
                       "stale, setup error, stopped, starting or running, plus one entry per stream (and any "
                       "stream that exists only in the registry or only on the Mac). Give `stream` for one. "
                       "Never reports healthy by default.",
        "inputSchema": {"type": "object", "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_install",
        "description": "Install or upgrade the host agent and the pinned OBS Studio build on the Mac. "
                       "Returns at once; the download and copy run detached. Poll obs_status.",
        "inputSchema": {"type": "object", "properties": dict(_HOST_PROP)},
    },
    {
        "name": "obs_stream_list",
        "description": "The registered streams with their slot, ports and state on the Mac.",
        "inputSchema": {"type": "object", "properties": dict(_HOST_PROP)},
    },
    {
        "name": "obs_stream_add",
        "description": "Register a stream and create its isolated OBS config root on the Mac. Holds vault secret "
                       "NAMES only, never values. page_key_secret (optional) is synced to the Mac as a 0600 file.",
        "inputSchema": {"type": "object", "required": ["id", "page_url"], "properties": {
            "id": {"type": "string", "description": "^[a-z][a-z0-9-]{1,23}$"},
            "page_url": {"type": "string", "description": "http(s) URL of the page to stream."},
            "page_key_secret": {"type": "string", "description": "Vault secret NAME of the page's read-only key."},
            "stream_key_secret": {"type": "string", "description": "Vault secret NAME of the YouTube key (used from PR 3b)."},
            "youtube_broadcast_id": {"type": "string"},
            "audio": {"type": "string", "enum": ["off", "page"]},
            "autostart": {"type": "boolean"}, **_VIDEO, **_HOST_PROP}},
    },
    {
        "name": "obs_stream_reconcile",
        "description": "Re-create a registered stream on the Mac from the stored spec and slot (use when "
                       "obs_status reports it missing_on_host), then re-sync its page key.",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_stream_remove",
        "description": "Remove a stream from the registry and the Mac. Refuses while its OBS is running.",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_stream_sync_secrets",
        "description": "Re-deliver a stream's page key from the vault to the Mac (0600 file, never printed).",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_bench",
        "description": "Run the local-recording benchmark (no stream key, no RTMP) for `stream`, optionally "
                       "concurrently with `with_streams`, or read the last result with action=result. Reports "
                       "per-stream fps, skipped frames, CPU and RSS plus system-wide CPU, GPU and swapouts.",
        "inputSchema": {"type": "object", "required": ["stream"], "properties": {
            "stream": _STREAM,
            "with_streams": {"type": "array", "items": {"type": "string"},
                             "description": "Further streams to record at the same time."},
            "action": {"type": "string", "enum": ["start", "result"]},
            "seconds": {"type": "integer", "description": "Recording length, 10-600, default 120."},
            **_HOST_PROP}},
    },
    {
        "name": "obs_screenshot",
        "description": "Capture a stream's OBS program output as a PNG into the workspace .tmp/obs-studio/.",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
]
HANDLERS = {"obs_status": _obs_status, "obs_install": _obs_install, "obs_stream_list": _obs_stream_list,
            "obs_stream_add": _obs_stream_add, "obs_stream_remove": _obs_stream_remove,
            "obs_stream_reconcile": _obs_stream_reconcile,
            "obs_stream_sync_secrets": _obs_stream_sync_secrets, "obs_bench": _obs_bench,
            "obs_screenshot": _obs_screenshot}
