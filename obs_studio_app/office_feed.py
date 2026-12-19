"""The Office feed sender: keeps the Office service's hub and DJ now-playing alive for a
machine-only viewer (an OBS page). Opt-in per stream with ``office_feed`` (default off).

For every stream with ``office_feed`` that the Mac says is intended to run, every 30 s, against
the scheme and host of the stream's ``page_url``:

* ``PUT /api/hub-feed`` (empty body): holds the hub's lease for about 90 s. Contract: the aw-office
  card "machine viewer key and hub feed" (finding key feature:aw-office-machine-viewer-key-and-hub-feed).
* ``PUT /api/dj-feed`` with ``{"v": 1, "state": ..., "entries": [...]}`` and no ``now`` (the service
  stamps it), read from this workspace's own DJ app on loopback. Without it the service reads the
  station as offline and the page never starts its player.

Both carry ``Authorization: Bearer <workspace identity JWT>``. The token is read from the runners
app's saved config per send, held in a local variable only: never stored, never logged, never
returned in a result, never sent to the Mac. Failures back off to 60 s and a dead feed is its own
named problem in ``obs_verify`` and in a one-time alert.
"""
from __future__ import annotations

import json
import logging
import os
import time
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import registry

log = logging.getLogger("aw_apps.obs-studio.office_feed")

HUB_PATH = "/api/hub-feed"
DJ_PATH = "/api/dj-feed"
FEED_EVERY_S = 30.0
BACKOFF_S = 60.0
INTENT_TTL_S = 60.0        # how long the Mac's "intended to run" answer is reused
DEAD_AFTER_FAILS = 2       # consecutive failed rounds before the feed is called dead
DEAD_AFTER_QUIET_S = 120.0  # or no success for this long after one
HTTP_TIMEOUT_S = 10.0
RUNNERS_APP_ID = "agents-platform-runners"

# the DJ shaping below is a copy of aw-office ``the_aw_office_app/dj_client.py`` (``shape`` and
# ``clean_text``); pinned by tests/test_office_feed.py
MAX_ENTRIES = 4
MAX_SCAN = 200
MAX_TEXT = 60


def state_path() -> str:
    return os.path.join(registry.data_dir(), "office_feed.json")


def load_state() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(state_path()), exist_ok=True)
    tmp = state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, state_path())


# ------------------------------------------------------------------ DJ shaping
def clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > MAX_TEXT:
        return ""
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in text):
        return ""
    return text


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if f == f and abs(f) < 1e12 else None


def shape_feed(raw: object, now: float) -> dict:
    """The body for ``PUT /api/dj-feed``: ``offline`` unless ``raw`` is a well-formed on-air or
    standby answer of the DJ app. Same rules as the service's own ``shape``, without ``now``."""
    off = {"v": 1, "state": "offline", "entries": []}
    if not isinstance(raw, dict):
        return off
    if raw.get("standby") is True:
        return {"v": 1, "state": "standby", "entries": []}
    entries = []
    for e in (raw.get("entries") if isinstance(raw.get("entries"), list) else [])[:MAX_SCAN]:
        if not isinstance(e, dict):
            continue
        title, start, end = clean_text(e.get("title")), _num(e.get("start")), _num(e.get("end"))
        if not title or start is None or end is None:
            continue
        entries.append({"title": title, "engine": clean_text(e.get("engine")), "start": start, "end": end})
    if len(entries) > MAX_ENTRIES:
        gap = lambda e: max(e["start"] - now, now - e["end"], 0.0)  # noqa: E731
        entries = sorted(sorted(entries, key=gap)[:MAX_ENTRIES], key=lambda e: e["start"])
    if not entries:
        return off
    return {"v": 1, "state": "on_air", "entries": entries}


# ------------------------------------------------------------------- I/O seams
def workspace_token() -> str:
    """The workspace identity token from the runners app's config, read the way the Office app
    does (``ap_client.read_credentials``). Returned to the caller's local variable only."""
    home = os.environ.get("AW_WORKSPACE_HOME") or (
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace") + "/.aw-workspace")
    try:
        with open(os.path.join(home, "app-config", f"{RUNNERS_APP_ID}.json"), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return ""
    cfg = raw.get("config") if isinstance(raw, dict) and isinstance(raw.get("config"), dict) else raw
    return str((cfg or {}).get("agents_platform_token") or "").strip() if isinstance(cfg, dict) else ""


def fetch_now_playing():
    """This workspace's DJ now-playing over core's own loopback; None on any failure."""
    port = os.environ.get("AW_PORT", "")
    port = port if port.isdigit() else "9030"
    req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/api/apps/dj/now-playing")
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:  # noqa: S310
            return json.loads(resp.read() or b"null") if resp.status == 200 else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def http_put(url: str, token: str, body: bytes) -> int:
    """PUT with the Bearer token; the HTTP status. Raises OSError/URLError on a transport failure."""
    req = urllib.request.Request(url, data=body, method="PUT", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def service_base(page_url: str) -> str:
    parts = urlsplit(page_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


# ---------------------------------------------------------------------- sender
class Feeder:
    def __init__(self, clock=time.time, put=http_put, fetch=fetch_now_playing, token=workspace_token,
                 intended=None, alert=None, reg=None):
        self.clock, self.put, self.fetch, self.token = clock, put, fetch, token
        self.intended = intended or (lambda config: set())   # () -> ids the Mac says are intended to run
        self.alert = alert or (lambda text: False)
        self.reg = reg or registry.Registry()
        self._intent: tuple[float, set] = (-1e9, set())

    def _intended_ids(self, config: dict, now: float) -> set:
        at, ids = self._intent
        if now - at >= INTENT_TTL_S:
            ids = set(self.intended(config))
            self._intent = (now, ids)
        return ids

    def _round(self, sid: str, spec: dict, now: float) -> str:
        """One send of both PUTs. "" on success, else a short reason (never the token)."""
        base = service_base(spec.get("page_url", ""))
        if not base:
            return "page_url has no http(s) host to feed"
        token = self.token()
        if not token:
            return "no workspace identity token in the runners app config"
        try:
            code = self.put(base + HUB_PATH, token, b"")
            if not 200 <= code < 300:
                return f"hub-feed answered HTTP {code}"
            body = json.dumps(shape_feed(self.fetch(), now)).encode()
            code = self.put(base + DJ_PATH, token, body)
            if not 200 <= code < 300:
                return f"dj-feed answered HTTP {code}"
        except (urllib.error.URLError, OSError) as exc:
            return f"service unreachable ({type(exc).__name__})"
        return ""

    def run_once(self, config: dict, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        want = {sid: s for sid, s in self.reg.list().items() if s.get("office_feed") is True}
        state = load_state()
        streams = {}
        if want:
            live = self._intended_ids(config, now)
            for sid, spec in want.items():
                prior = (state.get("streams") or {}).get(sid) or {}
                if sid not in live:
                    continue                     # not intended to run: nothing sent, no state kept
                if now < float(prior.get("next_at") or 0):
                    streams[sid] = prior
                    continue
                err = self._round(sid, spec, now)
                cur = dict(prior)
                if err:
                    cur.update(failures=int(prior.get("failures") or 0) + 1, last_error=err, next_at=now + BACKOFF_S)
                    if cur["failures"] >= DEAD_AFTER_FAILS and not prior.get("alerted"):
                        cur["alerted"] = bool(self.alert(
                            f"OBS stream '{sid}': the Office feed is failing ({err}). The page may show an "
                            "empty office or stay silent."))
                    log.warning("office feed '%s': %s", sid, err)
                else:
                    cur.update(failures=0, last_error="", last_ok=now, next_at=now + FEED_EVERY_S, alerted=False)
                streams[sid] = cur
        state = {"streams": streams, "at": now}
        save_state(state)
        return state


def feed_status(stream_id: str, entry: dict, now: float | None = None, state: dict | None = None) -> dict | None:
    """What ``obs_verify`` reports for a stream. None when the stream has no ``office_feed``;
    ``ok`` is None (not a failure) while no round has run yet."""
    if entry.get("office_feed") is not True:
        return None
    now = time.time() if now is None else now
    cur = ((state if state is not None else load_state()).get("streams") or {}).get(stream_id)
    if not cur:
        return {"enabled": True, "ok": None, "note": "no feed round yet (the stream is not running, or the feeder has not ticked)"}
    last_ok = cur.get("last_ok")
    age = round(now - last_ok, 1) if isinstance(last_ok, (int, float)) else None
    dead = int(cur.get("failures") or 0) >= DEAD_AFTER_FAILS or (age is not None and age > DEAD_AFTER_QUIET_S)
    out = {"enabled": True, "ok": not dead, "failures": int(cur.get("failures") or 0), "last_ok_age_s": age,
           "last_error": cur.get("last_error") or ""}
    if dead:
        out["error"] = ("the Office feed is dead: " + (out["last_error"] or "no successful send for %d s" % (age or 0))
                        + ". The service shows an idle office and no DJ.")
    return out
