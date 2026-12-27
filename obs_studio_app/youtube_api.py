"""YouTube Data API v3 broadcast lifecycle for one stream.

OBS ingesting into a stream key is not enough: YouTube shows the stream as live
only when a broadcast bound to that key is in the ``live`` state. This module
makes that happen without a human: it exchanges an OAuth refresh token for an
access token, finds the liveStream whose key matches, finds or creates a
liveBroadcast, binds it, waits for the ingest to be active and transitions the
broadcast to live. Every step is idempotent, so obs_start and the monitor's
auto-restart can both call it.

Secrets: read through ``secrets_client`` by NAME only (``youtube_oauth_client``,
``youtube_oauth_refresh_token``). Keys, tokens and ``cdn.ingestionInfo`` stay in
this process's memory: they are never logged, returned, or written to the
registry or the status file. Errors carry an HTTP status and Google's reason
code, never a response body.

The HTTP transport is injectable (``transport(method, url, headers, data) ->
(status, dict)``) so tests never reach YouTube.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import registry, secrets_client

log = logging.getLogger("obs_studio.youtube_api")

API = "https://www.googleapis.com/youtube/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CLIENT_SECRET_NAME = "youtube_oauth_client"
REFRESH_SECRET_NAME = "youtube_oauth_refresh_token"
SCOPE = "https://www.googleapis.com/auth/youtube"
PRIVACY_VALUES = ("private", "unlisted", "public")
DEFAULT_PRIVACY = "private"
TIMEOUT_S = 15.0
ACTIVE_WAIT_S = 90.0
POLL_S = 3.0
LIVE_STATES = ("live", "liveStarting")
REUSABLE_STATES = ("created", "ready", "testStarting", "testing", "liveStarting", "live")


class NeedsOAuth(RuntimeError):
    """No usable OAuth credential: the owner has a one-time step to do."""


class YouTubeError(RuntimeError):
    """A YouTube call failed. The message never includes a response body."""


# ---------------------------------------------------------------- transport

def default_transport(method: str, url: str, headers: dict, data: bytes | None):
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
            raw = resp.read(2_000_000)
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read(200_000) or b"{}")
        except ValueError:
            return exc.code, {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise YouTubeError(f"YouTube is unreachable ({type(exc).__name__})") from None


def _reason(body: dict) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        errs = err.get("errors") or []
        if errs and isinstance(errs[0], dict) and errs[0].get("reason"):
            return str(errs[0]["reason"])[:60]
        return str(err.get("status") or "")[:60]
    if isinstance(err, str):
        return err[:60]
    return ""


# -------------------------------------------------------------- credentials

def secret_names(entry: dict | None = None) -> tuple[str, str]:
    """The (client, refresh token) secret NAMES for a stream: the per-stream
    ``youtube_oauth_client_secret`` / ``youtube_oauth_refresh_secret`` when set, else the
    shared defaults. Names only, never values."""
    entry = entry or {}
    return (entry.get("youtube_oauth_client_secret") or CLIENT_SECRET_NAME,
            entry.get("youtube_oauth_refresh_secret") or REFRESH_SECRET_NAME)


def credentials_configured(lister=None, entry: dict | None = None) -> bool:
    """True when both secrets (this stream's, or the defaults) exist in aw-secrets (a free, ungated listing)."""
    try:
        status, listing = (lister or secrets_client._call)("GET", f"{secrets_client.PREFIX}/secrets")
    except secrets_client.SecretError:
        return False
    if status != 200:
        return False
    names = {s.get("name") for s in (listing or {}).get("secrets", [])}
    client, refresh = secret_names(entry)
    return client in names and refresh in names


def _parse_client(raw: str, name: str = CLIENT_SECRET_NAME) -> tuple[str, str]:
    """The client secret (default ``youtube_oauth_client``) holds JSON ``{"client_id","client_secret"}`` (Google's
    downloaded ``client_secret.json`` with an ``installed``/``web`` wrapper also works)
    or ``client_id:client_secret``."""
    raw = raw.strip()
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict):
        data = data.get("installed") or data.get("web") or data
        cid, csec = data.get("client_id"), data.get("client_secret")
    elif ":" in raw:
        cid, csec = raw.split(":", 1)
    else:
        cid = csec = None
    if not cid or not csec:
        raise NeedsOAuth(f"secret '{name}' is not a client_id and client_secret pair")
    return str(cid).strip(), str(csec).strip()


class Session:
    """Holds one access token in memory. ``reason`` is the aw-secrets read reason."""

    def __init__(self, transport=None, fetch=None, clock=time.time, entry: dict | None = None) -> None:
        self.client_secret, self.refresh_secret = secret_names(entry)
        self.transport = transport or default_transport
        self.fetch = fetch or secrets_client.fetch_secret
        self.clock = clock
        self._token = ""
        self._expires = 0.0

    def token(self) -> str:
        if self._token and self.clock() < self._expires - 60:
            return self._token
        try:
            client = self.fetch(self.client_secret, "obs-studio: YouTube OAuth client")
            refresh = self.fetch(self.refresh_secret, "obs-studio: YouTube OAuth refresh token")
        except secrets_client.SecretError as exc:
            raise NeedsOAuth(str(exc)) from None
        cid, csec = _parse_client(client, self.client_secret)
        body = urllib.parse.urlencode({"client_id": cid, "client_secret": csec, "refresh_token": refresh,
                                       "grant_type": "refresh_token"}).encode()
        status, out = self.transport("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body)
        if status != 200 or not isinstance(out.get("access_token"), str):
            reason = _reason(out)
            if reason in ("invalid_grant", "invalid_client", "unauthorized_client") or status in (400, 401):
                raise NeedsOAuth(f"Google refused the refresh token ({reason or 'HTTP %s' % status}): the owner "
                                 f"must redo the one-time consent and store a new refresh token in secret '{self.refresh_secret}'")
            raise YouTubeError(f"token exchange failed (HTTP {status} {reason})".strip())
        self._token = out["access_token"]
        self._expires = self.clock() + float(out.get("expires_in") or 3600)
        return self._token

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        url = f"{API}/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        status, out = self.transport(method, url, headers, data)
        if status == 401:
            raise NeedsOAuth("YouTube rejected the access token (HTTP 401): redo the one-time consent")
        if not 200 <= status < 300:
            raise YouTubeError(f"YouTube {method} {path} failed (HTTP {status} {_reason(out)})".strip())
        return out if isinstance(out, dict) else {}


# ---------------------------------------------------------------- lifecycle

def _items(out: dict) -> list:
    return [i for i in (out.get("items") or []) if isinstance(i, dict)]


def find_live_stream(sess: Session, stream_key: str) -> dict:
    """The liveStream (``mine``) whose ingest stream name equals the key."""
    out = sess.call("GET", "liveStreams", {"part": "id,snippet,cdn,status", "mine": "true", "maxResults": 50})
    for item in _items(out):
        if ((item.get("cdn") or {}).get("ingestionInfo") or {}).get("streamName") == stream_key:
            return item
    raise YouTubeError("no YouTube liveStream on the OAuth channel matches this stream's key: the key "
                       "belongs to another channel, or the OAuth consent was given for the wrong channel")


def _pick_broadcast(items: list, stream_id: str, want_id: str | None) -> dict | None:
    live = [b for b in items if (b.get("status") or {}).get("lifeCycleStatus") in REUSABLE_STATES]
    for b in live:
        if (b.get("contentDetails") or {}).get("boundStreamId") == stream_id:
            return b
    for b in live:
        if want_id and b.get("id") == want_id:
            return b
    return None


def _transition(sess: Session, bid: str, to: str) -> dict:
    return sess.call("POST", "liveBroadcasts/transition",
                     {"part": "id,status", "broadcastStatus": to, "id": bid})


def _stream_status(sess: Session, stream_id: str) -> dict:
    items = _items(sess.call("GET", "liveStreams", {"part": "id,status", "id": stream_id}))
    return (items[0].get("status") or {}) if items else {}


def ensure_broadcast(sess: Session, sid: str, entry: dict, stream_key: str, sleep=time.sleep,
                     wait_s: float = ACTIVE_WAIT_S, title: str | None = None) -> dict:
    """Make sure a broadcast bound to ``stream_key`` is live. Returns facts that are
    safe to store and show: no key, token or ingestion info."""
    privacy = entry.get("youtube_privacy") or DEFAULT_PRIVACY
    if privacy not in PRIVACY_VALUES:
        raise YouTubeError(f"youtube_privacy must be one of {', '.join(PRIVACY_VALUES)}")
    actions: list = []
    stream = find_live_stream(sess, stream_key)
    stream_id = stream["id"]
    out = sess.call("GET", "liveBroadcasts", {"part": "id,snippet,contentDetails,status", "mine": "true", "maxResults": 50})
    found = _pick_broadcast(_items(out), stream_id, entry.get("youtube_broadcast_id"))
    if found is None:
        body = {"snippet": {"title": title or f"{sid} live",
                            "scheduledStartTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
                "contentDetails": {"enableAutoStart": False, "enableAutoStop": False,
                                   "monitorStream": {"enableMonitorStream": False}}}
        found = sess.call("POST", "liveBroadcasts", {"part": "snippet,status,contentDetails"}, body)
        actions.append("created")
    bid = found["id"]
    life = (found.get("status") or {}).get("lifeCycleStatus") or "created"
    if (found.get("contentDetails") or {}).get("boundStreamId") != stream_id:
        found = sess.call("POST", "liveBroadcasts/bind", {"part": "id,contentDetails,status", "id": bid, "streamId": stream_id})
        actions.append("bound")
        life = (found.get("status") or {}).get("lifeCycleStatus") or life
    if life not in LIVE_STATES:
        deadline = time.monotonic() + wait_s
        while True:
            state = _stream_status(sess, stream_id)
            if state.get("streamStatus") == "active":
                break
            if time.monotonic() >= deadline:
                raise YouTubeError("YouTube does not see an active ingest on this key yet "
                                   f"(streamStatus={state.get('streamStatus') or 'unknown'}): OBS may not be sending")
            sleep(POLL_S)
        monitored = ((found.get("contentDetails") or {}).get("monitorStream") or {}).get("enableMonitorStream", False)
        if monitored and life in ("created", "ready"):
            _transition(sess, bid, "testing")
            actions.append("testing")
        _transition(sess, bid, "live")
        actions.append("live")
        life = "live"
    privacy_now = (found.get("status") or {}).get("privacyStatus") or privacy
    return {"broadcast_id": bid, "lifecycle": life, "privacy": privacy_now, "actions": actions}


# ------------------------------------------------------------------- verify

def api_state(sess: Session, broadcast_id: str) -> dict:
    """lifeCycleStatus of the broadcast plus the bound stream's ingest status."""
    items = _items(sess.call("GET", "liveBroadcasts", {"part": "id,status,contentDetails", "id": broadcast_id}))
    if not items:
        return {"status": "not_live", "source": "api", "reason": "the broadcast does not exist on the OAuth channel"}
    life = (items[0].get("status") or {}).get("lifeCycleStatus")
    out = {"status": "live" if life == "live" else "not_live", "source": "api", "lifecycle": life}
    bound = (items[0].get("contentDetails") or {}).get("boundStreamId")
    if bound:
        st = _stream_status(sess, bound)
        out["stream_status"] = st.get("streamStatus")
        out["health"] = (st.get("healthStatus") or {}).get("status")
    return out


def verify_state(broadcast_id: str | None, scrape, sess: Session | None = None, configured=None,
                 entry: dict | None = None) -> dict:
    """Layer 4. With credentials: the API's answer. Without: the watch-page scraper, flagged
    ``oauth: needs_oauth``; a scraper that cannot tell is reported as ``needs_oauth``, never ok."""
    have = credentials_configured(entry=entry) if configured is None else configured
    if have and broadcast_id:
        try:
            return api_state(sess or Session(entry=entry), broadcast_id)
        except NeedsOAuth as exc:
            return {"status": "needs_oauth", "reason": str(exc)[:200]}
        except YouTubeError as exc:
            return {"status": "unknown", "source": "api", "reason": str(exc)[:200]}
    if have:
        return {**scrape(broadcast_id), "source": "scraper", "reason": "no youtube_broadcast_id on this stream yet"}
    seen = scrape(broadcast_id)
    if seen.get("status") in ("live", "not_live"):
        return {**seen, "source": "scraper", "oauth": "needs_oauth"}
    return {"status": "needs_oauth", "source": "scraper",
            "reason": f"no YouTube OAuth credentials ({', '.join(secret_names(entry))}): see the runbook"}


# ------------------------------------------------------- per-stream runner

_locks: dict = {}
_locks_guard = threading.Lock()


def _lock(sid: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(sid, threading.Lock())


def status_path() -> str:
    return os.path.join(registry.data_dir(), "youtube_lifecycle.json")


_status_lock = threading.Lock()


def _write_status(sid: str, result: dict) -> None:
    with _status_lock:      # one shared file: serialise the read-modify-write across streams
        _write_status_locked(sid, result)


def _write_status_locked(sid: str, result: dict) -> None:
    path = status_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    data[sid] = result
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def last_status(sid: str) -> dict | None:
    try:
        with open(status_path(), encoding="utf-8") as fh:
            return json.load(fh).get(sid)
    except (OSError, ValueError, AttributeError):
        return None


def ensure_for_stream(sid: str, sess: Session | None = None, reg: registry.Registry | None = None,
                      sleep=time.sleep, wait_s: float = ACTIVE_WAIT_S, configured=None) -> dict:
    """Idempotent entry point for obs_start and the monitor. Never raises: the outcome is
    returned and saved to ``youtube_lifecycle.json`` (no secret in it)."""
    reg = reg or registry.Registry()
    with _lock(sid):
        result: dict
        try:
            entry = reg.get(sid)
            sess = sess or Session(entry=entry)
            name = entry.get("stream_key_secret")
            if not name:
                result = {"ok": False, "status": "skipped", "reason": "stream has no stream_key_secret"}
            elif not (credentials_configured(entry=entry) if configured is None else configured):
                result = {"ok": False, "status": "needs_oauth",
                          "reason": f"{' / '.join(secret_names(entry))} are not in aw-secrets"}
            else:
                try:
                    key = sess.fetch(name, f"obs-studio: match the YouTube liveStream for stream {sid}")
                except secrets_client.SecretError as exc:
                    raise YouTubeError(str(exc)) from None
                try:
                    facts = ensure_broadcast(sess, sid, entry, key, sleep, wait_s)
                finally:
                    key = ""
                if facts["broadcast_id"] != entry.get("youtube_broadcast_id"):
                    reg.update(sid, {"youtube_broadcast_id": facts["broadcast_id"]})
                result = {"ok": True, "status": "live", **facts}
        except NeedsOAuth as exc:
            result = {"ok": False, "status": "needs_oauth", "reason": str(exc)[:200]}
        except (YouTubeError, registry.RegistryError) as exc:
            result = {"ok": False, "status": "error", "reason": str(exc)[:200]}
        except Exception as exc:  # never let a lifecycle failure break start or the monitor
            result = {"ok": False, "status": "error", "reason": f"unexpected {type(exc).__name__}"}
        result["at"] = int(time.time())
        log.info("youtube lifecycle %s: %s", sid, result.get("status"))
        try:
            _write_status(sid, result)
        except OSError:
            log.warning("youtube lifecycle %s: status file not written", sid)
        return result


def ensure_in_background(sid: str) -> None:
    threading.Thread(target=ensure_for_stream, args=(sid,), name=f"yt-ensure-{sid}", daemon=True).start()
