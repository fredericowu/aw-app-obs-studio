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
