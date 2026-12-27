"""The stream registry: which streams exist, their page URL, video settings and
the vault secret NAMES they use. Never a secret value. One JSON file in the
app data dir behind an flock, managed by tools, not by config_schema.

Slots are assigned at creation and persisted; they are never derived from list
order, so removing one stream does not move another stream's ports.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
from urllib.parse import urlsplit

STREAM_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
MAX_SLOTS = 8
VIDEO_KEYS = ("width", "height", "fps", "bitrate_kbps")
EDITABLE = ("page_url", "audio", "autostart", "monitor", "auto_restart", "rtmp_server", "page_key_secret", "stream_key_secret",
            "youtube_oauth_client_secret", "youtube_oauth_refresh_secret", "youtube_broadcast_id", "youtube_privacy", "audio_upstream", "audio_key_secret", "office_feed") + VIDEO_KEYS


class RegistryError(ValueError):
    """A request the registry refuses; the message says why."""


def data_dir(app_id: str = "obs-studio") -> str:
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace"), ".aw-workspace")
    return os.path.join(home, "data", app_id)


def valid_id(stream_id) -> bool:
    return isinstance(stream_id, str) and bool(STREAM_ID_RE.match(stream_id))


def require_id(stream_id) -> str:
    if not valid_id(stream_id):
        raise RegistryError("stream must be an id matching ^[a-z][a-z0-9-]{1,23}$")
    return stream_id


AUDIO_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def valid_audio_upstream(value) -> bool:
    """An https base URL with no path, query, fragment or credentials. Plain http is
    accepted for a loopback host only (a bench with a fake upstream)."""
    try:
        parts = urlsplit(str(value))
        host = parts.hostname
    except ValueError:
        return False
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        return False
    if parts.path not in ("", "/"):
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in AUDIO_LOCAL_HOSTS)


def _clean(spec: dict) -> dict:
    """Validate one stream spec into a registry entry (no slot)."""
    sid = require_id(spec.get("id"))
    page_url = str(spec.get("page_url") or "")
    parts = urlsplit(page_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise RegistryError("page_url must be an http(s) URL")
    monitor = spec.get("monitor", True)
    if not isinstance(monitor, bool):
        raise RegistryError("monitor must be true or false")
    auto_restart = spec.get("auto_restart", True)
    if not isinstance(auto_restart, bool):
        raise RegistryError("auto_restart must be true or false")
    entry: dict = {"id": sid, "page_url": page_url, "monitor": monitor, "auto_restart": auto_restart,
                   "audio": spec.get("audio") if spec.get("audio") in ("off", "page") else "off",
                   "autostart": bool(spec.get("autostart", False))}
    server = spec.get("rtmp_server")
    if server:
        parts = urlsplit(str(server))
        if parts.scheme not in ("rtmp", "rtmps") or not parts.hostname or parts.username or parts.query:
            raise RegistryError("rtmp_server must be an rtmp:// or rtmps:// URL without credentials")
        entry["rtmp_server"] = str(server)
    for key in ("page_key_secret", "stream_key_secret", "youtube_oauth_client_secret",
                "youtube_oauth_refresh_secret", "youtube_broadcast_id"):
        value = spec.get(key)
        if value:
            if key.endswith("_secret") and not SECRET_NAME_RE.match(str(value)):
                raise RegistryError(f"{key} must be a vault secret NAME, not a value")
            entry[key] = str(value)
    privacy = spec.get("youtube_privacy")
    if privacy:
        if privacy not in ("private", "unlisted", "public"):
            raise RegistryError("youtube_privacy must be private, unlisted or public (default private)")
        entry["youtube_privacy"] = privacy
    feed = spec.get("office_feed", False)
    if feed is not None and not isinstance(feed, bool):
        raise RegistryError("office_feed must be true or false")
    if feed:
        entry["office_feed"] = True
    up, name = spec.get("audio_upstream"), spec.get("audio_key_secret")
    if bool(up) != bool(name):
        raise RegistryError("audio_upstream and audio_key_secret are set together or not at all")
    if up:
        if not valid_audio_upstream(up):
            raise RegistryError("audio_upstream must be an https base URL with no path, query or credentials")
        entry["audio_upstream"] = str(up).rstrip("/")
    if name:
        if not SECRET_NAME_RE.match(str(name)):
            raise RegistryError("audio_key_secret must be a vault secret NAME, not a value")
        entry["audio_key_secret"] = str(name)
    for key in VIDEO_KEYS:
        value = spec.get(key)
        if value is not None:
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise RegistryError(f"{key} must be a positive integer")
            entry[key] = value
    return entry


class Registry:
    def __init__(self, directory: str | None = None) -> None:
        self.dir = directory or data_dir()
        self.path = os.path.join(self.dir, "streams.json")

    @contextlib.contextmanager
    def _locked(self):
        os.makedirs(self.dir, exist_ok=True)
        fd = os.open(os.path.join(self.dir, "streams.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise RegistryError(f"streams.json is unreadable: {exc}") from exc
        streams = data.get("streams") if isinstance(data, dict) else None
        if not isinstance(streams, dict):
            raise RegistryError("streams.json is not an object with a streams map")
        return streams

    def _save(self, streams: dict) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"streams": streams}, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def list(self) -> dict:
        with self._locked():
            return self._load()

    def get(self, stream_id: str) -> dict:
        streams = self.list()
        if stream_id not in streams:
            raise RegistryError(f"unknown stream '{stream_id}'")
        return streams[stream_id]

    def add(self, spec: dict, max_streams: int) -> dict:
        entry = _clean(spec)
        sid = entry["id"]
        with self._locked():
            streams = self._load()
            if sid in streams:
                raise RegistryError(f"stream '{sid}' already exists")
            if len(streams) >= max_streams:
                raise RegistryError(
                    f"max_streams is {max_streams}: raise it only with a passing concurrent bench")
            name = entry.get("stream_key_secret")
            for other_id, other in streams.items():
                if name and other.get("stream_key_secret") == name:
                    raise RegistryError(
                        f"stream '{other_id}' already uses secret '{name}': one key, one encoder")
            used = {s.get("slot") for s in streams.values()}
            free = [k for k in range(MAX_SLOTS) if k not in used]
            if not free:
                raise RegistryError("no free slot")
            entry["slot"] = free[0]
            streams[sid] = entry
            self._save(streams)
        return entry

    def update(self, stream_id: str, changes: dict) -> tuple[dict, dict]:
        """Change a stream's editable fields. ``id`` and ``slot`` are immutable
        (a slot is a stream's ports). Returns ``(old, new)`` so the caller can
        ``restore`` the old entry when the Mac refuses the change. A key set to
        ``None`` or ``""`` clears an optional field."""
        sid = require_id(stream_id)
        if not isinstance(changes, dict) or not changes:
            raise RegistryError("nothing to change")
        if "id" in changes and changes["id"] != sid:
            raise RegistryError("a stream's id cannot change: remove it and add a new one")
        unknown = set(changes) - set(EDITABLE) - {"id", "slot"}
        if unknown:
            raise RegistryError("cannot change: " + ", ".join(sorted(unknown)))
        with self._locked():
            streams = self._load()
            if sid not in streams:
                raise RegistryError(f"unknown stream '{sid}'")
            old = streams[sid]
            if "slot" in changes and changes["slot"] != old.get("slot"):
                raise RegistryError("a stream's slot cannot change: it fixes the stream's ports")
            merged = dict(old)
            for key in EDITABLE:
                if key in changes:
                    if changes[key] in (None, "") and key != "page_url":
                        merged.pop(key, None)
                    else:
                        merged[key] = changes[key]
            new = _clean({**merged, "id": sid})
            new["slot"] = old.get("slot")
            name = new.get("stream_key_secret")
            for other_id, other in streams.items():
                if other_id != sid and name and other.get("stream_key_secret") == name:
                    raise RegistryError(
                        f"stream '{other_id}' already uses secret '{name}': one key, one encoder")
            streams[sid] = new
            self._save(streams)
        return old, new

    def restore(self, stream_id: str, entry: dict) -> None:
        """Put back an entry returned by ``update`` (roll a refused change back)."""
        with self._locked():
            streams = self._load()
            streams[stream_id] = entry
            self._save(streams)

    def remove(self, stream_id: str) -> None:
        with self._locked():
            streams = self._load()
            if stream_id not in streams:
                raise RegistryError(f"unknown stream '{stream_id}'")
            del streams[stream_id]
            self._save(streams)
