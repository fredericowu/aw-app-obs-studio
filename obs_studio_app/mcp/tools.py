"""MCP tool table. ``stream`` is a REQUIRED parameter on every tool that acts
on one stream (bench, screenshot, ...): there is deliberately no default, so a
typo can never quietly mean "office" and touch the wrong broadcast."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets as _secrets
import threading
import threading
from typing import Callable
from urllib.parse import urlsplit

from .. import host, monitor, office_feed, registry, remote_host, scope, secrets_client, settings, status, youtube, youtube_api

DEFAULT_RTMP_SERVER = "rtmps://a.rtmps.youtube.com:443/live2"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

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


def _policy() -> dict:
    cfg = settings.resolve(current_config())
    return {"auto_restart": cfg["auto_restart"], "restart_cap_per_hour": cfg["restart_cap_per_hour"]}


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
    out["policy"] = status.global_policy_view(out, settings.resolve(current_config()))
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


def _sync_page_key(sid: str, entry: dict, override, value: str | None = None) -> dict:
    name = entry.get("page_key_secret")
    if not name:
        return {"page_key": "not configured (no page_key_secret on this stream)"}
    if value is None:
        value = secrets_client.fetch_secret(name, f"obs-studio: deliver the page key for stream {sid}")
    host.sync_page_key(sid, value, override)
    return {"page_key": "synced"}


def _sync_audio_key(sid: str, entry: dict, override) -> dict:
    name = entry.get("audio_key_secret")
    if not name:
        return {}
    value = secrets_client.fetch_secret(name, f"obs-studio: deliver the audio key for stream {sid}")
    host.sync_page_key(sid, value, override, filename="audio.key")
    return {"audio_key": "synced"}


def _obs_stream_add(args: dict) -> str:
    spec = {k: v for k, v in args.items() if k != "remote_host_id"}
    entry = _reg().add(spec, _max_streams())
    try:
        host.stream_put(entry, _max_streams(), _override(args), _policy())
    except Exception:
        _reg().remove(entry["id"])  # nothing half-registered on a failed push
        raise
    result: dict = {"stream": entry}
    try:
        result.update(_sync_page_key(entry["id"], entry, _override(args)))
        result.update(_sync_audio_key(entry["id"], entry, _override(args)))
    except (secrets_client.SecretError, host.AgentError, remote_host.HostCommandFailed) as exc:
        result["page_key"] = f"not synced: {exc}"
    return json.dumps(result, indent=2)


def _obs_stream_reconcile(args: dict) -> str:
    """Push a registered stream's stored spec and slot to the Mac again (for a
    stream reported ``missing_on_host``) and re-sync its page key."""
    sid = _known_stream(args)
    entry = _reg().get(sid)
    host.stream_put(entry, _max_streams(), _override(args), _policy())
    result: dict = {"stream": entry}
    try:
        result.update(_sync_page_key(sid, entry, _override(args)))
        result.update(_sync_audio_key(sid, entry, _override(args)))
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
    entry = _reg().get(sid)
    return json.dumps({"stream": sid, **_sync_page_key(sid, entry, _override(args)),
                       **_sync_audio_key(sid, entry, _override(args))})


def _is_local(server: str) -> bool:
    return (urlsplit(server).hostname or "") in LOCAL_HOSTS


def _scrub(text, key: str) -> str:
    return str(text).replace(key, "[redacted]") if key else str(text)


def _start_plan(args: dict) -> dict:
    """Every refusal of ``obs_start``, before any vault read or any change on the
    Mac: a real ingest needs ``takeover=true`` (the app never stops another
    streamer for you) and the key must not be shared by two streams."""
    sid = _known_stream(args)
    entry = _reg().get(sid)
    secret_name = entry.get("stream_key_secret")
    if not secret_name:
        raise registry.RegistryError(f"stream '{sid}' has no stream_key_secret: add one with obs_stream_add")
    server = args.get("rtmp_server") or entry.get("rtmp_server") or DEFAULT_RTMP_SERVER
    parts = urlsplit(str(server))
    if parts.scheme not in ("rtmp", "rtmps") or not parts.hostname or parts.username or parts.query:
        raise registry.RegistryError("rtmp_server must be an rtmp:// or rtmps:// URL without credentials")
    takeover = args.get("takeover") is True
    local = _is_local(server)
    if not local and not takeover:
        raise registry.RegistryError(
            f"refusing to start '{sid}' against a real ingest without takeover=true: another streamer "
            "may be sending this key, and this app does not stop it for you. Stop the other streamer "
            "yourself, then call obs_start again with takeover=true")
    for other_id, other in _reg().list().items():
        if other_id != sid and other.get("stream_key_secret") == secret_name:
            raise registry.RegistryError(
                f"stream '{other_id}' uses the same key secret '{secret_name}': one key, one encoder")
    return {"sid": sid, "entry": entry, "secret_name": secret_name, "server": server,
            "takeover": takeover, "local": local}


def _deliver_and_start(plan: dict, override, stop_first: bool = False) -> str:
    """Deliver the keys and start. With ``stop_first`` (restart) the stop comes only
    AFTER every vault read has succeeded, so a refused or missing key never takes a
    running stream down."""
    sid, entry, server, takeover = plan["sid"], plan["entry"], plan["server"], plan["takeover"]
    key = secrets_client.fetch_secret(plan["secret_name"], f"obs-studio: deliver the stream key for stream {sid}")
    try:
        if entry.get("page_key_secret"):
            _sync_page_key(sid, entry, override)
        _sync_audio_key(sid, entry, override)
        if stop_first:
            host.stream_stop(sid, override)
        host.sync_stream_key(sid, key, server, override)
        out = host.stream_start(sid, takeover, server, override)
    except Exception as exc:
        raise type(exc)(_scrub(exc, key)) from None
    finally:
        key = ""
    yt = "skipped (local test sink)"
    if not plan["local"]:
        # idempotent: create/bind the broadcast and go live once YouTube sees the ingest (background; never fails the start)
        yt = "ensuring in background" if youtube_api.credentials_configured(entry=entry) else "needs_oauth"
        if yt != "needs_oauth":
            youtube_api.ensure_in_background(sid)
    return json.dumps({"stream": sid, "state": out.get("state", "starting"), "takeover": takeover,
                       "target": "local test sink" if plan["local"] else "real ingest", "youtube": yt,
                       "note": "returns at once; poll obs_status or call obs_verify"}, indent=2)


def _obs_start(args: dict) -> str:
    """Deliver the stream's key and start streaming (refusals first, see ``_start_plan``)."""
    plan = _start_plan(args)
    return _deliver_and_start(plan, _override(args))


def _obs_restart(args: dict) -> str:
    """Stop then start one stream. Same refusals as ``obs_start``, all checked
    BEFORE the stop, so a refused restart leaves a running stream running."""
    plan = _start_plan(args)
    started = json.loads(_deliver_and_start(plan, _override(args), stop_first=True))
    return json.dumps({**started, "restarted": True}, indent=2)


_update_locks: dict = {}
_update_locks_guard = threading.Lock()


def _update_lock(sid: str) -> threading.Lock:
    with _update_locks_guard:
        return _update_locks.setdefault(sid, threading.Lock())


def _obs_stream_update(args: dict) -> str:
    """Edit a registered stream. The registry changes first and is rolled back
    when the Mac refuses (it refuses while the stream runs). ``id`` and ``slot``
    never change. Takes secret NAMES only: a key value is refused outright."""
    sid = _stream_arg(args)
    changes = {k: v for k, v in args.items() if k in registry.EDITABLE}
    for k in ("key", "value", "stream_key", "page_key"):
        if k in args:
            raise registry.RegistryError(f"'{k}' is not accepted: pass a vault secret NAME, never a value")
    with _update_lock(sid):  # registry write, Mac push and rollback are one step per stream
        old, new = _reg().update(sid, changes)
        try:
            put = host.stream_put(new, _max_streams(), _override(args), _policy())
        except Exception:
            _reg().restore(sid, old)  # nothing half-edited on a refused push
            raise
    # ``enforced`` is the Mac's own echo of the recovery policy it now applies to this stream
    return json.dumps({"stream": new, "enforced": ((put or {}).get("stream") or {}).get("policy")}, indent=2)


def _obs_stop(args: dict) -> str:
    sid = _known_stream(args)
    host.stream_stop(sid, _override(args))
    return json.dumps({"stream": sid, "state": "stopped"}, indent=2)


def _key_matches_vault(sid: str, entry: dict, override) -> dict:
    """Prove the Mac holds the vault's current key without moving either:
    the Mac answers an HMAC of a fresh nonce, this process computes the same."""
    name = entry.get("stream_key_secret")
    if not name:
        return {"key_matches_vault": None, "reason": "no stream_key_secret on this stream"}
    nonce = _secrets.token_hex(12)
    chk = host.key_check(sid, nonce, override)
    if not chk.get("present"):
        return {"key_matches_vault": False, "reason": "no key has been delivered to the Mac yet"}
    try:
        key = secrets_client.fetch_secret(name, f"obs-studio: verify the stream key for stream {sid}")
    except secrets_client.SecretError as exc:
        return {"key_matches_vault": None, "reason": f"vault not readable: {exc}"}
    want = hmac.new(key.encode(), nonce.encode(), hashlib.sha256).hexdigest()
    return {"key_matches_vault": hmac.compare_digest(want, str(chk.get("mac") or ""))}


def _obs_verify(args: dict) -> str:
    """Four layers, each on its own: OBS process, obs-websocket, page, YouTube.
    ``ok`` needs layers 1-3 and a matching key; layer 4 is best effort and is
    never reported as live unless YouTube's page says so."""
    sid = _known_stream(args)
    entry = _reg().get(sid)
    override = _override(args)
    out = host.stream_verify(sid, override)
    out.update(_key_matches_vault(sid, entry, override))
    out["youtube"] = youtube_api.verify_state(entry.get("youtube_broadcast_id"), youtube.watch_state, entry=entry)
    last = youtube_api.last_status(sid)
    if last:
        out["youtube_lifecycle"] = last
    out["ok"] = bool(out.get("ok") and out.get("key_matches_vault") is True)
    if out["youtube"].get("source") == "api" and out["youtube"].get("status") == "not_live":
        out["ok"] = False   # the API says YouTube shows no live broadcast
    feed = office_feed.feed_status(sid, entry)
    if feed is not None:
        out["office_feed"] = feed
        if feed["ok"] is False:
            out["ok"] = False
    return json.dumps(out, indent=2)


def _obs_monitor_status(args: dict) -> str:
    """Read-only: the health monitor's settings and what it last saw and did. Writes
    nothing and calls no tool that changes a stream."""
    cfg = settings.resolve(current_config())
    state = monitor.load_state()
    out = {"enabled": True, "interval_s": cfg["monitor_interval_s"], "auto_restart": cfg["auto_restart"],
           "policy": state.get("policy"),
           "restart_cap_per_hour": cfg["restart_cap_per_hour"], "checked_at": state.get("checked_at"),
           "last_run": state.get("last_run"), "streams": state.get("streams") or {},
           "host_alerts": [k for k in state.get("reported", [])]}
    if args.get("stream"):
        sid = _stream_arg(args)
        out["streams"] = {sid: out["streams"].get(sid) or {}}
    return json.dumps(out, indent=2)


def _obs_ensure_scope(args: dict) -> str:
    """Add the Office page's sound=1 paths to the page key's scope (GET-only rules,
    never edited or removed). Same logic as ``aw-workspace-cli obs-studio ensure-scope``."""
    name = str(args.get("scope") or "office-live-read")
    return json.dumps(scope.ensure_scope(name, args.get("dry_run") is True), indent=2)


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
_YT_OAUTH = {
    "youtube_oauth_client_secret": {"type": "string", "description": "Vault secret NAME of this stream's YouTube OAuth client (default youtube_oauth_client)."},
    "youtube_oauth_refresh_secret": {"type": "string", "description": "Vault secret NAME of this stream's YouTube OAuth refresh token (default youtube_oauth_refresh_token)."},
}
_VIDEO = {k: {"type": "integer"} for k in registry.VIDEO_KEYS}
_AUDIO_UP = {
    "audio_upstream": {"type": "string", "description": "Optional https base URL (no path, query or credentials) "
                       "that serves GET /api/apps/dj/* for the page, with its own key. Set together with audio_key_secret."},
    "audio_key_secret": {"type": "string", "description": "Vault secret NAME of the key sent only to audio_upstream."},
    "office_feed": {"type": "boolean", "description": "Default false. When true the app backend keeps the Office service's hub "
                    "lease and DJ now-playing fed (PUT /api/hub-feed and /api/dj-feed on the page_url host) while the stream is "
                    "intended to run. Takes effect live, no stop needed."}}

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
            **_AUDIO_UP,
            "stream_key_secret": {"type": "string", "description": "Vault secret NAME of the YouTube key. Two streams may not name the same secret."},
            "rtmp_server": {"type": "string", "description": "rtmp(s) ingest URL; default is YouTube's. A 127.0.0.1 sink is a test target."},
            "youtube_broadcast_id": {"type": "string"},
            **_YT_OAUTH,
            "youtube_privacy": {"type": "string", "enum": ["private", "unlisted", "public"], "description": "Privacy of a broadcast this app creates (default private; public only when set explicitly)."},
            "audio": {"type": "string", "enum": ["off", "page"]},
            "autostart": {"type": "boolean"},
            "monitor": {"type": "boolean", "description": "Health monitor and automatic restarts for this stream (default true). false: never checked, alerted or restarted by the monitor or the Mac watchdog."},
            "auto_restart": {"type": "boolean", "description": "Automatic restarts for this stream (default true). false: still verified and alerted every check, but NEVER restarted by the monitor, the Mac watchdog, a relaunch of a dead OBS or an autostart revive. Needs agent 7."},
            **_VIDEO, **_HOST_PROP}},
    },
    {
        "name": "obs_stream_update",
        "description": "Edit a registered stream (page_url, audio, autostart, rtmp_server, secret NAMES incl. youtube_oauth_client_secret / youtube_oauth_refresh_secret, "
                       "youtube_broadcast_id, youtube_privacy, video settings, monitor, auto_restart). id and slot never change. Everything but "
                       "monitor and auto_restart is refused while the stream runs (stop it first); those two "
                       "(per-stream opt-outs) change live; auto_restart=false needs agent 7 and is refused before the push otherwise; the registry is rolled back if the Mac refuses. Secret "
                       "NAMES only, never a key value. Empty string clears an optional field.",
        "inputSchema": {"type": "object", "required": ["stream"], "properties": {
            "stream": _STREAM,
            "page_url": {"type": "string"}, "audio": {"type": "string", "enum": ["off", "page"]},
            "autostart": {"type": "boolean"}, "monitor": {"type": "boolean"}, "auto_restart": {"type": "boolean"}, "rtmp_server": {"type": "string"},
            "page_key_secret": {"type": "string"}, "stream_key_secret": {"type": "string"}, **_AUDIO_UP,
            "youtube_broadcast_id": {"type": "string"},
            **_YT_OAUTH,
            "youtube_privacy": {"type": "string", "enum": ["private", "unlisted", "public"], "description": "Privacy of a broadcast this app creates (default private; public only when set explicitly)."},
            **_VIDEO, **_HOST_PROP}},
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
        "description": "Re-deliver a stream's page key (and audio key, when audio_key_secret is set) from the vault to the Mac (0600 files, never printed).",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_start",
        "description": "Start streaming `stream`: deliver its key from the vault to the Mac, bring up its OBS and "
                       "start the output. Returns at once. Against a real ingest `takeover=true` is required: the "
                       "app never stops another streamer for you. Refuses when two streams share a key.",
        "inputSchema": {"type": "object", "required": ["stream"], "properties": {
            "stream": _STREAM,
            "takeover": {"type": "boolean", "description": "Required (true) for any non-loopback ingest."},
            "rtmp_server": {"type": "string", "description": "Override the stream's ingest URL for this start."},
            **_HOST_PROP}},
    },
    {
        "name": "obs_restart",
        "description": "Restart `stream` only: stop it, then start it again, with the same refusals as obs_start "
                       "(checked before anything is stopped; a real ingest needs takeover=true). Other streams "
                       "are untouched.",
        "inputSchema": {"type": "object", "required": ["stream"], "properties": {
            "stream": _STREAM,
            "takeover": {"type": "boolean", "description": "Required (true) for any non-loopback ingest."},
            "rtmp_server": {"type": "string"}, **_HOST_PROP}},
    },
    {
        "name": "obs_stop",
        "description": "Stop `stream`: its output and its OBS. Other streams are untouched.",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_verify",
        "description": "Check `stream` in four separate layers (OBS process, obs-websocket, page, YouTube watch "
                       "page) plus key_matches_vault. Takes about 5 s. Never says ok by default.",
        "inputSchema": {"type": "object", "required": ["stream"],
                        "properties": {"stream": _STREAM, **_HOST_PROP}},
    },
    {
        "name": "obs_monitor_status",
        "description": "Read-only: the health monitor's interval, auto-restart and cap, when it last ran, and per "
                       "stream its episode (attempts, failed latch, last reason). Changes nothing.",
        "inputSchema": {"type": "object", "properties": {"stream": _STREAM}},
    },
    {
        "name": "obs_ensure_scope",
        "description": "Idempotently add the paths the Office page needs with sound=1 to the page key's scope "
                       "(default 'office-live-read'). Adds separate GET-only rules; never edits or removes one. "
                       "dry_run=true reports what would change and writes nothing.",
        "inputSchema": {"type": "object", "properties": {
            "scope": {"type": "string", "description": "Scope name, default office-live-read."},
            "dry_run": {"type": "boolean"}}},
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
            "obs_stream_add": _obs_stream_add, "obs_stream_remove": _obs_stream_remove, "obs_stream_update": _obs_stream_update,
            "obs_restart": _obs_restart,
            "obs_stream_reconcile": _obs_stream_reconcile,
            "obs_stream_sync_secrets": _obs_stream_sync_secrets, "obs_bench": _obs_bench,
            "obs_ensure_scope": _obs_ensure_scope, "obs_monitor_status": _obs_monitor_status, "obs_start": _obs_start, "obs_stop": _obs_stop, "obs_verify": _obs_verify,
            "obs_screenshot": _obs_screenshot}
