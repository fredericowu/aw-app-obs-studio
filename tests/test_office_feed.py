"""The Office feed sender: both PUTs, cadence, backoff, stop when not intended, no token leak."""
import json
import logging
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from obs_studio_app import office_feed as of, registry
from obs_studio_app.mcp import tools

TOKEN = "SECRET-JWT-VALUE-xyz"


def _reg(tmp_path, **extra):
    reg = registry.Registry(str(tmp_path / "reg"))
    reg.add({"id": "office", "page_url": "https://office.test/?source=live&sound=1", **extra}, 4)
    return reg


class Fake:
    """A fake service: records every PUT, can be told to fail."""

    def __init__(self):
        self.calls, self.code, self.raise_exc = [], 200, None

    def put(self, url, token, body):
        self.calls.append((url, token, body))
        if self.raise_exc:
            raise self.raise_exc
        return self.code


def _feeder(tmp_path, fake, now_playing=None, intended=("office",), token=TOKEN, alerts=None, **extra):
    return of.Feeder(put=fake.put, fetch=lambda: now_playing, token=lambda: token, intended=lambda c: set(intended),
                     alert=(lambda t: alerts.append(t) or True) if alerts is not None else None,
                     reg=_reg(tmp_path, **extra))


def test_sends_hub_feed_then_dj_feed_to_the_page_url_host_with_the_bearer(tmp_path):
    fake = Fake()
    playing = {"entries": [{"title": "Song A", "engine": "x", "start": 90.0, "end": 190.0}]}
    f = _feeder(tmp_path, fake, playing, office_feed=True)
    f.run_once({}, now=100.0)
    assert [c[0] for c in fake.calls] == ["https://office.test/api/hub-feed", "https://office.test/api/dj-feed"]
    assert all(c[1] == TOKEN for c in fake.calls)
    assert fake.calls[0][2] == b""
    body = json.loads(fake.calls[1][2])
    assert body == {"v": 1, "state": "on_air",
                    "entries": [{"title": "Song A", "engine": "x", "start": 90.0, "end": 190.0}]} and "now" not in body


def test_a_stream_without_office_feed_sends_nothing(tmp_path):
    fake = Fake()
    _feeder(tmp_path, fake).run_once({}, now=1.0)
    assert fake.calls == []


def test_a_stream_that_is_not_intended_to_run_sends_nothing_and_stops_when_intent_ends(tmp_path):
    fake = Fake()
    intent = {"office"}
    f = of.Feeder(put=fake.put, fetch=lambda: None, token=lambda: TOKEN, intended=lambda c: set(intent),
                  reg=_reg(tmp_path, office_feed=True))
    f.run_once({}, now=0.0)
    assert len(fake.calls) == 2
    intent.clear()
    f.run_once({}, now=of.INTENT_TTL_S + 31)          # intent cache expired, stream no longer intended
    assert len(fake.calls) == 2
    assert of.load_state()["streams"] == {}


def test_cadence_is_30_seconds(tmp_path):
    fake = Fake()
    f = _feeder(tmp_path, fake, office_feed=True)
    f.run_once({}, now=0.0)
    f.run_once({}, now=10.0)
    assert len(fake.calls) == 2                        # not due yet
    f.run_once({}, now=30.0)
    assert len(fake.calls) == 4


def test_failure_backs_off_to_60_seconds_then_recovers_and_alerts_once_when_dead(tmp_path):
    fake, alerts = Fake(), []
    f = _feeder(tmp_path, fake, alerts=alerts, office_feed=True)
    fake.code = 404
    f.run_once({}, now=0.0)
    assert len(fake.calls) == 1                        # hub-feed failed, dj-feed not attempted
    f.run_once({}, now=30.0)
    assert len(fake.calls) == 1                        # still backing off
    f.run_once({}, now=60.0)
    assert len(fake.calls) == 2
    st = of.load_state()["streams"]["office"]
    assert st["failures"] == 2 and "hub-feed answered HTTP 404" in st["last_error"] and alerts
    f.run_once({}, now=120.0)
    f.run_once({}, now=180.0)
    assert len(alerts) == 1                            # alerted once, not every round
    fake.code = 200
    f.run_once({}, now=240.0)
    assert of.load_state()["streams"]["office"]["failures"] == 0
    assert of.feed_status("office", {"office_feed": True}, now=241.0)["ok"] is True


def test_transport_failure_is_reported_without_the_token(tmp_path):
    fake = Fake()
    fake.raise_exc = urllib.error.URLError(f"boom {TOKEN}")
    f = _feeder(tmp_path, fake, office_feed=True)
    f.run_once({}, now=0.0)
    blob = json.dumps(of.load_state())
    assert TOKEN not in blob and "unreachable" in blob


def test_no_token_is_its_own_named_failure_and_nothing_is_sent(tmp_path):
    fake = Fake()
    f = _feeder(tmp_path, fake, token="", office_feed=True)
    f.run_once({}, now=0.0)
    assert fake.calls == [] and "no workspace identity token" in of.load_state()["streams"]["office"]["last_error"]


def test_the_token_is_never_logged(tmp_path, caplog):
    fake = Fake()
    fake.code = 500
    with caplog.at_level(logging.DEBUG):
        _feeder(tmp_path, fake, office_feed=True).run_once({}, now=0.0)
    assert TOKEN not in caplog.text and TOKEN not in json.dumps(of.load_state())


def test_verify_reports_a_dead_feed_as_its_own_problem(tmp_path, monkeypatch):
    fake = Fake()
    fake.code = 503
    f = _feeder(tmp_path, fake, office_feed=True)
    for t in (0.0, 60.0):
        f.run_once({}, now=t)
    st = of.feed_status("office", {"office_feed": True}, now=61.0)
    assert st["ok"] is False and "Office feed is dead" in st["error"] and "503" in st["error"]
    assert of.feed_status("office", {}, now=61.0) is None
    assert of.feed_status("office", {"office_feed": True}, now=1.0, state={})["ok"] is None


def test_obs_verify_fails_on_a_dead_feed_and_is_untouched_without_office_feed(tmp_path, monkeypatch):
    fake = Fake()
    fake.code = 503
    reg = _reg(tmp_path, office_feed=True)
    f = of.Feeder(put=fake.put, fetch=lambda: None, token=lambda: TOKEN, intended=lambda c: {"office"}, reg=reg)
    for t in (0.0, 60.0):
        f.run_once({}, now=t)
    monkeypatch.setattr(tools, "_reg", lambda: reg)
    monkeypatch.setattr(tools.host, "stream_verify", lambda sid, o=None: {"ok": True})
    monkeypatch.setattr(tools, "_key_matches_vault", lambda sid, e, o: {"key_matches_vault": True})
    monkeypatch.setattr(tools.youtube, "watch_state", lambda b: {})
    monkeypatch.setattr(tools, "_known_stream", lambda a: "office")
    monkeypatch.setattr(tools, "_override", lambda a: None)
    out = json.loads(tools._obs_verify({"stream": "office"}))
    assert out["ok"] is False and out["office_feed"]["ok"] is False
    reg.update("office", {"office_feed": False})
    out = json.loads(tools._obs_verify({"stream": "office"}))
    assert out["ok"] is True and "office_feed" not in out


def test_office_feed_is_a_registry_bool_off_by_default_and_live_editable(tmp_path):
    reg = registry.Registry(str(tmp_path))
    e = reg.add({"id": "office", "page_url": "https://o.test/"}, 4)
    assert "office_feed" not in e
    with pytest.raises(registry.RegistryError, match="true or false"):
        reg.update("office", {"office_feed": "yes"})
    assert reg.update("office", {"office_feed": True})[1]["office_feed"] is True
    assert "office_feed" not in reg.update("office", {"office_feed": False})[1]


def test_end_to_end_against_a_real_http_server(tmp_path):
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_PUT(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.append((self.path, self.headers.get("Authorization"), self.rfile.read(n)))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    reg = registry.Registry(str(tmp_path / "r"))
    reg.add({"id": "office", "page_url": f"http://127.0.0.1:{srv.server_address[1]}/?source=live", "office_feed": True}, 4)
    f = of.Feeder(fetch=lambda: {"standby": True}, token=lambda: TOKEN, intended=lambda c: {"office"}, reg=reg)
    f.run_once({}, now=5.0)
    assert [p for p, _a, _b in seen] == ["/api/hub-feed", "/api/dj-feed"]
    assert all(a == "Bearer " + TOKEN for _p, a, _b in seen)
    assert json.loads(seen[1][2]) == {"v": 1, "state": "standby", "entries": []}


# ---- the DJ mapping, pinned against the service's own shape() (aw-office dj_client.py)
def _e(title="T", start=0.0, end=10.0, engine="e"):
    return {"title": title, "engine": engine, "start": start, "end": end}


@pytest.mark.parametrize("raw,want", [
    (None, {"v": 1, "state": "offline", "entries": []}),
    ("x", {"v": 1, "state": "offline", "entries": []}),
    ({"standby": True, "entries": [_e()]}, {"v": 1, "state": "standby", "entries": []}),
    ({"entries": []}, {"v": 1, "state": "offline", "entries": []}),
    ({"entries": [_e()]}, {"v": 1, "state": "on_air", "entries": [_e()]}),
    ({"entries": [_e(title=""), _e(title="x" * 61), _e(title="bad\x07"), _e(start=True), _e(end=None), "s"]},
     {"v": 1, "state": "offline", "entries": []}),
    ({"entries": [{"title": "A", "start": 1, "end": 2, "evil": "z"}]},
     {"v": 1, "state": "on_air", "entries": [{"title": "A", "engine": "", "start": 1.0, "end": 2.0}]}),
])
def test_shape_feed_matches_the_service_mapping(raw, want):
    assert of.shape_feed(raw, 5.0) == want


def test_shape_feed_keeps_the_tracks_nearest_the_station_clock_in_playback_order():
    entries = [_e(title=f"t{i}", start=i * 10.0, end=i * 10.0 + 10) for i in range(10)]
    out = of.shape_feed({"entries": entries}, 52.0)["entries"]
    assert len(out) == 4
    assert [e["title"] for e in out] == sorted(e["title"] for e in out)
    assert "t5" in [e["title"] for e in out]       # the track spanning `now`
