"""Second relay upstream for GET /api/apps/dj/*: routing, key isolation, 405, 503, verify."""
import json
import pathlib
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import relay  # noqa: E402
import streams  # noqa: E402

from obs_studio_app import host, needs_action, registry  # noqa: E402

PAGE_KEY, AUDIO_KEY = "PAGE-KEY-111", "AUDIO-KEY-222"
PLAYLIST = b"#EXTM3U\n#EXTINF:6.0,\nsegment?n=7\n"


def _upstream(name, answer=None):
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append((self.command, self.path, self.headers.get("X-Api-Key")))
            code, body, ctype = (answer or (lambda p: (200, b"<html><head></head>%s</html>" % name.encode(), "text/html")))(self.path)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def _dj(path):
    if path.startswith("/api/apps/dj/live.m3u8"):
        return 200, PLAYLIST, "application/vnd.apple.mpegurl"
    if path.startswith("/api/apps/dj/segment"):
        return 200, b"\x00\x01\x02", "video/mp2t"
    return 404, b"nope", "text/plain"


def _relay(page, audio, audio_key=lambda: AUDIO_KEY, stats=None):
    stats = stats or relay.Stats()
    srv = relay.make_relay(stats, f"http://127.0.0.1:{page.server_address[1]}", lambda: PAGE_KEY, 0,
                           f"http://127.0.0.1:{audio.server_address[1]}" if audio else "", audio_key)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}", stats


def _get(url):
    try:
        r = urllib.request.urlopen(url)
        return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_dj_get_goes_to_audio_upstream_with_audio_key_only_and_page_stays_on_page_upstream():
    page, pseen = _upstream("page")
    audio, aseen = _upstream("audio", _dj)
    base, st = _relay(page, audio)
    assert _get(base + "/api/apps/dj/live.m3u8") == (200, PLAYLIST)
    assert _get(base + "/api/apps/dj/segment?n=7")[1] == b"\x00\x01\x02"
    assert _get(base + "/")[0] == 200 and b"page" in _get(base + "/")[1]
    assert [k for _m, _p, k in aseen] == [AUDIO_KEY, AUDIO_KEY]                 # audio key only to audio
    assert all(k == PAGE_KEY for _m, _p, k in pseen) and pseen                  # page key only to page
    assert not any("/api/apps/dj/" in p for _m, p, _k in pseen)
    assert all(p.startswith("/api/apps/dj/") for _m, p, _k in aseen)
    snap = st.snapshot()
    assert snap["audio_upstream_ok"] == 2 and snap["upstream_ok"] == 2 and snap["upstream_bad"] == 0


def test_the_page_key_never_reaches_the_audio_upstream_and_vice_versa_even_on_errors():
    page, pseen = _upstream("page")
    audio, aseen = _upstream("audio", lambda p: (403, b"no", "text/plain"))
    base, _ = _relay(page, audio)
    assert _get(base + "/api/apps/dj/live.m3u8")[0] == 403
    _get(base + "/api/apps/the-aw-office/anything")
    assert {k for _m, _p, k in aseen} == {AUDIO_KEY}
    assert {k for _m, _p, k in pseen} == {PAGE_KEY}


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_other_methods_under_the_prefix_are_405_and_never_forwarded(method):
    page, pseen = _upstream("page")
    audio, aseen = _upstream("audio", _dj)
    base, st = _relay(page, audio)
    req = urllib.request.Request(base + "/api/apps/dj/live.m3u8", data=b"x" if method in ("POST", "PUT", "PATCH") else None,
                                 method=method)
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req)
    assert exc.value.code == 405
    assert aseen == [] and pseen == []
    assert st.snapshot()["upstream_bad"] == 0


def test_dot_segments_under_the_prefix_are_refused_not_forwarded():
    page, pseen = _upstream("page")
    audio, aseen = _upstream("audio", _dj)
    base, _ = _relay(page, audio)
    import socket
    s = socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])))
    s.sendall(b"GET /api/apps/dj/../x HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    assert s.recv(64).startswith(b"HTTP/1.1 400")
    assert aseen == [] and pseen == []


def test_missing_audio_key_is_503_for_audio_paths_only_and_the_page_layer_stays_green():
    page, _ = _upstream("page")
    audio, aseen = _upstream("audio", _dj)
    base, st = _relay(page, audio, audio_key=lambda: "")
    assert _get(base + "/api/apps/dj/live.m3u8")[0] == 503
    assert aseen == []
    assert _get(base + "/")[0] == 200
    snap = st.snapshot()
    assert snap["upstream_bad"] == 0 and snap["last_error"] == ""
    assert snap["audio_upstream_bad"] == 1 and "audio key" in snap["audio_last_error"]


def test_audio_denials_are_tracked_apart_from_the_page_denials():
    page, _ = _upstream("page")
    audio, _ = _upstream("audio", lambda p: (401, b"", "text/plain"))
    base, st = _relay(page, audio)
    _get(base + "/api/apps/dj/live.m3u8")
    snap = st.snapshot()
    assert snap["audio_rejected_paths"] == ["/api/apps/dj/live.m3u8"]
    assert snap["rejected_paths"] == [] and snap["upstream_bad"] == 0


def test_without_audio_upstream_dj_paths_go_to_the_page_upstream_as_before():
    page, pseen = _upstream("page", _dj)
    base, st = _relay(page, None)
    assert _get(base + "/api/apps/dj/live.m3u8") == (200, PLAYLIST)
    assert pseen == [("GET", "/api/apps/dj/live.m3u8", PAGE_KEY)]
    with pytest.raises(urllib.error.HTTPError) as exc:   # unchanged: stock 501, not 405
        urllib.request.urlopen(urllib.request.Request(base + "/api/apps/dj/live.m3u8", method="PUT"))
    assert exc.value.code == 501
    assert st.snapshot()["audio_upstream_ok"] == 0


# ------------------------------------------------------------ registry / agent
def test_registry_audio_fields_set_together_and_validated(tmp_path):
    reg = registry.Registry(str(tmp_path))
    base = {"id": "office", "page_url": "https://o.test/"}
    with pytest.raises(registry.RegistryError, match="together"):
        reg.add({**base, "audio_upstream": "https://a.test"}, 4)
    with pytest.raises(registry.RegistryError, match="together"):
        reg.add({**base, "audio_key_secret": "k"}, 4)
    for bad in ("https://a.test/path", "https://a.test?x=1", "https://u:p@a.test", "http://a.test", "ftp://a.test"):
        with pytest.raises(registry.RegistryError, match="audio_upstream"):
            reg.add({**base, "audio_upstream": bad, "audio_key_secret": "k"}, 4)
    with pytest.raises(registry.RegistryError, match="NAME"):
        reg.add({**base, "audio_upstream": "https://a.test", "audio_key_secret": "has space"}, 4)
    e = reg.add({**base, "audio_upstream": "https://a.test/", "audio_key_secret": "aw_audio"}, 4)
    assert e["audio_upstream"] == "https://a.test" and e["audio_key_secret"] == "aw_audio"
    _old, new = reg.update("office", {"audio_upstream": "", "audio_key_secret": ""})
    assert "audio_upstream" not in new and "audio_key_secret" not in new
    with pytest.raises(registry.RegistryError, match="together"):
        reg.update("office", {"audio_upstream": "https://a.test"})


def test_agent_validate_cfg_keeps_a_valid_audio_upstream_and_rejects_a_bad_one():
    ok = agent.validate_cfg({"id": "office", "page_url": "https://o.test/", "slot": 0,
                             "audio_upstream": "https://a.test/"})
    assert ok["audio_upstream"] == "https://a.test"
    assert "audio_upstream" not in agent.validate_cfg({"id": "office", "page_url": "https://o.test/", "slot": 0})
    with pytest.raises(ValueError):
        agent.validate_cfg({"id": "office", "page_url": "https://o.test/", "slot": 0, "audio_upstream": "https://a.test/x"})


def test_old_agent_refuses_an_audio_upstream_stream_before_the_put(monkeypatch):
    calls = []
    monkeypatch.setattr(host, "agent_call", lambda path, body=None, ho=None, method=None:
                        calls.append((path, method)) or {"agent_version": 5})
    with pytest.raises(host.AgentOutOfDate):
        host.stream_put({"id": "office", "page_url": "https://o.test/", "audio_upstream": "https://a.test",
                         "audio_key_secret": "k"}, 4)
    assert ("/streams/office", "PUT") not in calls


def test_sync_page_key_writes_the_audio_key_file(monkeypatch):
    sent = {}
    monkeypatch.setattr(host, "_exec", lambda cmd, ho=None, t=30: "/Users/x\n")
    monkeypatch.setattr(host.remote_host, "upload", lambda src, dest, host_override=None: sent.update(dest=dest, body=open(src).read()))
    host.sync_page_key("office", AUDIO_KEY, None, filename="audio.key")
    assert sent["dest"].endswith("/streams/office/secrets/audio.key") and sent["body"] == AUDIO_KEY
    with pytest.raises(host.AgentError):
        host.sync_page_key("office", AUDIO_KEY, None, filename="../x")


# ------------------------------------------------------------------- verify
def _stream(tmp_path, cfg_extra, audio_key=None):
    cfg = {"id": "office", "page_url": "https://o.test/", "slot": 0, "audio": "page", **cfg_extra}
    s = streams.Stream(str(tmp_path), "/nonexistent/obs", cfg, lambda *_: None)
    if audio_key:
        streams._write_private(s.p("secrets", "audio.key"), audio_key)
    return s


def test_verify_names_the_audio_key_on_a_401_and_403_from_the_audio_upstream(tmp_path):
    s = _stream(tmp_path, {"audio_upstream": "https://a.test"}, AUDIO_KEY)
    s.stats.record_audio(401, "x", "/api/apps/dj/live.m3u8")
    out = agent.verify(s, sample_s=0.0)["audio"]
    assert out["ok"] is False and "audio key was rejected (401)" in out["error"]
    assert out["audio_key_rejected_paths"] == ["/api/apps/dj/live.m3u8"]
    s.stats.reset()
    s.stats.record_audio(403, "x", "/api/apps/dj/segment")
    out = agent.verify(s, sample_s=0.0)["audio"]
    assert "audio key's scope blocks" in out["error"] and "page key" not in out["error"]


def test_verify_reports_a_missing_audio_key_and_leaves_the_page_wording_alone(tmp_path):
    s = _stream(tmp_path, {"audio_upstream": "https://a.test"})
    out = agent.verify(s, sample_s=0.0)["audio"]
    assert out["ok"] is False and "audio key is not on the Mac" in out["error"]
    s2 = _stream(tmp_path / "b", {})
    s2.stats.record_upstream(401, "x", "/api/apps/dj/live.m3u8")
    assert "page key was rejected" in agent.verify(s2, sample_s=0.0)["audio"]["error"]


def test_needs_action_names_the_audio_key():
    items = needs_action.from_verify("office", {"audio": {
        "audio_key_rejected_paths": ["/api/apps/dj/live.m3u8"], "rejected_paths": ["/api/apps/dj/live.m3u8"],
        "audio_key_blocked_paths": [], "blocked_paths": [], "audio_upstream": "https://a.test",
        "audio_key_present": False}})
    texts = " | ".join(i["text"] if "text" in i else json.dumps(i) for i in items)
    assert "audio key was rejected" in texts and "no audio key on the Mac" in texts
    assert "page key was rejected" not in texts
