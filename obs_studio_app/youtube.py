"""Layer 4 of verification: does YouTube's public watch page say the broadcast
is live? Best effort only. There are no YouTube API credentials here, so the
answer is ``live``, ``not_live`` or ``unknown`` and nothing is ever reported ok
by default: no broadcast id, no network or an unparseable page is ``unknown``."""
from __future__ import annotations

import re
import urllib.error
import urllib.request

WATCH_URL = "https://www.youtube.com/watch?v="
BROADCAST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
TIMEOUT_S = 8.0


def watch_state(broadcast_id: str | None, fetch=None) -> dict:
    if not broadcast_id:
        return {"status": "unknown", "reason": "no youtube_broadcast_id on this stream"}
    if not BROADCAST_ID_RE.match(broadcast_id):
        return {"status": "unknown", "reason": "youtube_broadcast_id is not a video id"}
    try:
        html = (fetch or _fetch)(WATCH_URL + broadcast_id)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"status": "unknown", "reason": f"watch page not reachable ({type(exc).__name__})"}
    if '"isLiveNow":true' in html:
        return {"status": "live"}
    if '"isLiveNow":false' in html:
        return {"status": "not_live"}
    return {"status": "unknown", "reason": "isLiveNow not found on the watch page"}


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
        return resp.read(2_000_000).decode("utf-8", "replace")
