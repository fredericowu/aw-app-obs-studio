"""Slice D: a refused path stays evidence until that path succeeds or OBS restarts, so a
403 at page load is still there after the 120 s window (the stream is not judged restartable)."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import relay  # noqa: E402


def clock(monkeypatch, t):
    monkeypatch.setattr(relay.time, "time", lambda: t[0])


def test_a_403_at_page_load_is_still_reported_after_the_120s_window(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    s = relay.Stats()
    s.record_upstream(403, "upstream 403", "/api/apps/the-aw-office/md.js")
    t[0] += 600
    snap = s.snapshot()
    assert snap["denied_paths"] == ["/api/apps/the-aw-office/md.js"]


def test_a_401_and_an_audio_refusal_persist_the_same_way(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    s = relay.Stats()
    s.record_upstream(401, "x", "/a.js")
    s.record_audio(403, "x", "/live.m3u8")
    t[0] += 600
    snap = s.snapshot()
    assert snap["rejected_paths"] == ["/a.js"] and snap["audio_denied_paths"] == ["/live.m3u8"]


def test_a_success_on_that_path_clears_it_and_only_that_path(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    s = relay.Stats()
    s.record_upstream(403, "x", "/a.js")
    s.record_upstream(403, "x", "/b.js")
    t[0] += 600
    s.record_upstream(200, "", "/a.js")
    assert s.snapshot()["denied_paths"] == ["/b.js"]


def test_an_obs_restart_clears_the_evidence(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    s = relay.Stats()
    s.record_upstream(403, "x", "/a.js")
    s.record_audio(401, "x", "/live.m3u8")
    s.clear_refusals()
    t[0] += 600
    snap = s.snapshot()
    assert snap["denied_paths"] == [] and snap["audio_rejected_paths"] == []


def test_recovery_and_restart_show_immediately_not_after_two_minutes(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    s = relay.Stats()
    s.record_upstream(403, "x", "/a.js")
    s.record_upstream(200, "", "/a.js")
    s.record_audio(403, "x", "/live.m3u8")
    s.record_audio(200, "", "/live.m3u8")
    snap = s.snapshot()
    assert snap["denied_paths"] == [] and snap["audio_denied_paths"] == []
    s.record_upstream(403, "x", "/b.js")
    s.record_audio(401, "x", "/c.m3u8")
    s.clear_refusals()
    snap = s.snapshot()
    assert snap["denied_paths"] == [] and snap["audio_rejected_paths"] == []


def test_a_long_run_of_distinct_denied_paths_is_bounded_and_still_reported(monkeypatch):
    t = [1000.0]
    clock(monkeypatch, t)
    s = relay.Stats()
    for i in range(500):
        s.record_audio(403, "x", "/seg%d.ts" % i)
        s.record_upstream(403, "x", "/p%d.js" % i)
    snap = s.snapshot()
    assert len(snap["audio_denied_paths"]) == relay.MAX_REFUSED and len(snap["denied_paths"]) == relay.MAX_REFUSED
    assert "/seg499.ts" in snap["audio_denied_paths"]


def test_a_successful_event_stream_clears_its_refusal(monkeypatch):
    import http.server, threading, urllib.request
    t = [1000.0]
    s = relay.Stats()
    s.record_upstream(403, "x", "/events")

    class Up(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(b"data: x\\n\\n")
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    srv = relay.make_relay(s, "http://127.0.0.1:%d" % up.server_port, lambda: "k", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    urllib.request.urlopen("http://127.0.0.1:%d/events" % srv.server_port, timeout=5).read()
    srv.shutdown(); up.shutdown()
    assert s.snapshot()["denied_paths"] == []
