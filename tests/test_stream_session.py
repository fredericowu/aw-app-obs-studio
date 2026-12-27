"""PR 3b: stream session, key delivery, start/stop/verify, watchdog rules,
stream states, same-key refusal and caller-scoped vault approval. The agent
half runs on the stdlib alone, with a fake websocket and a fake clock."""
import json
import os
import pathlib
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import obs_ws  # noqa: E402
import streams  # noqa: E402
import watchdog  # noqa: E402

from obs_studio_app import host, registry, remote_host, secrets_client, youtube, youtube_api  # noqa: E402
from obs_studio_app.mcp import tools  # noqa: E402

KEY = "abcd-efgh-ijkl-mnop-qrst"
OTHER_KEY = "zzzz-yyyy-xxxx-wwww-vvvv"


# ------------------------------------------------------------------ watchdog
def obs(**kw):
    base = {"alive": True, "ws_ok": True, "want_stream": True, "active": True, "reconnecting": False,
            "bytes": 100, "shell_age_s": 1.0, "since_start_s": 100.0, "audio": False}
    base.update(kw)
    return base


def test_healthy_stream_needs_no_action():
    wd = watchdog.Watchdog(0)
    for t, b in ((1, 100), (5, 200), (9, 300), (60, 400)):
        assert wd.step(obs(bytes=b), t) == []


def test_dead_obs_is_left_to_the_supervisor():
    assert watchdog.Watchdog(0).step(obs(alive=False, ws_ok=False), 99) == []


def test_websocket_silent_30s_with_the_process_alive_restarts_obs():
    wd = watchdog.Watchdog(0)
    assert wd.step(obs(ws_ok=False), 10) == []      # not yet
    assert wd.step(obs(ws_ok=False), 29.9) == []
    assert wd.step(obs(ws_ok=False), 30) == [watchdog.RESTART_OBS]


def test_inactive_output_that_is_wanted_is_started_not_when_reconnecting():
    wd = watchdog.Watchdog(0)
    assert wd.step(obs(active=False), 5) == [watchdog.START_OUTPUT]
    assert wd.step(obs(active=False, reconnecting=True), 6) == []   # OBS is already retrying


def test_output_not_wanted_is_left_alone():
    assert watchdog.Watchdog(0).step(obs(want_stream=False, active=False), 5) == []


def test_flat_bytes_restart_the_output_then_obs():
    wd = watchdog.Watchdog(0)
    assert wd.step(obs(bytes=500), 1) == []
    assert wd.step(obs(bytes=500), 20) == []                          # 19 s flat
    assert wd.step(obs(bytes=500), 21) == [watchdog.RESTART_OUTPUT]   # 20 s flat: first rung
    assert wd.step(obs(bytes=500), 30) == []
    assert wd.step(obs(bytes=500), 41.5) == [watchdog.RESTART_OBS]    # still flat 20 s later


def test_bytes_moving_again_resets_the_ladder():
    wd = watchdog.Watchdog(0)
    wd.step(obs(bytes=500), 1)
    assert wd.step(obs(bytes=500), 22) == [watchdog.RESTART_OUTPUT]
    assert wd.step(obs(bytes=900), 24) == []
    assert wd.step(obs(bytes=900), 45) == [watchdog.RESTART_OUTPUT]  # a fresh ladder, not RESTART_OBS


def test_no_shell_ping_refreshes_the_source_then_restarts_obs():
    wd = watchdog.Watchdog(0)
    assert wd.step(obs(shell_age_s=29), 1) == []
    assert wd.step(obs(shell_age_s=31), 2) == [watchdog.REFRESH_SOURCE]
    assert wd.step(obs(shell_age_s=40), 20) == []
    assert wd.step(obs(shell_age_s=60), 33) == [watchdog.RESTART_OBS]


def test_a_shell_that_never_pinged_is_judged_only_after_a_grace_period():
    wd = watchdog.Watchdog(0)
    assert wd.step(obs(shell_age_s=None, since_start_s=5), 1) == []
    assert wd.step(obs(shell_age_s=None, since_start_s=40), 2) == [watchdog.REFRESH_SOURCE]


def test_shell_pinging_again_forgets_the_refresh():
    wd = watchdog.Watchdog(0)
    wd.step(obs(shell_age_s=40), 1)
    wd.step(obs(shell_age_s=1), 2)
    assert wd.step(obs(shell_age_s=40), 3) == [watchdog.REFRESH_SOURCE]


def test_audio_silent_for_60s_is_reported_silent():
    wd = watchdog.Watchdog(0)
    wd.step(obs(audio=True, audio_active_age_s=10), 1)
    assert not wd.silent
    wd.step(obs(audio=True, audio_active_age_s=61), 2)
    assert wd.silent
    wd.step(obs(audio=True, audio_active_age_s=0.2), 3)
    assert not wd.silent
    wd2 = watchdog.Watchdog(0)           # never heard anything since the stream began
    wd2.step(obs(audio=True, audio_active_age_s=None), 30)
    assert not wd2.silent
    wd2.step(obs(audio=True, audio_active_age_s=None), 61)
    assert wd2.silent
    wd3 = watchdog.Watchdog(0)           # audio off: silence is not a fault
    wd3.step(obs(audio=False, audio_active_age_s=None), 500)
    assert not wd3.silent


def test_restart_backoff_doubles_to_a_cap_and_forgets_after_a_healthy_spell():
    assert [watchdog.backoff_s(n) for n in range(7)] == [2, 4, 8, 16, 32, 60, 60]
    wd = watchdog.Watchdog(0)
    wd.note_restart(100)
    assert not wd.may_restart(101.9) and wd.may_restart(102)
    wd.note_restart(110)
    assert not wd.may_restart(113.9) and wd.may_restart(114)
    assert wd.restarts == 2
    wd.note_healthy(200)
    wd.note_healthy(200 + watchdog.HEALTHY_RESET_S)
    wd.note_restart(400)
    assert wd.may_restart(402)           # back to the 2 s step


# --------------------------------------------------------------- the session
def mk(tmp_path, sid="office", slot=0, **extra):
    cfg = {"id": sid, "slot": slot, "page_url": "https://aw.example.test/p"}
    cfg.update(extra)
    return streams.Stream(str(tmp_path), "/x/OBS", cfg, lambda *_: None)


def deliver(st, key=KEY, server="rtmp://127.0.0.1:1935/live"):
    os.makedirs(st.p("secrets"), mode=0o700, exist_ok=True)
    path = st.p("secrets", "session.json")
    with open(path, "w") as f:
        json.dump({"server": server, "key": key}, f)
    os.chmod(path, 0o644)   # fs/upload promises no mode: the agent must tighten it
    return path


def test_session_file_is_tightened_to_0600_when_read(tmp_path):
    st = mk(tmp_path)
    path = deliver(st)
    assert st.read_session()["key"] == KEY
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("body", ["", "{", "[]", '{"key": ""}', '{"key": 5}', '{"server": "x"}'])
def test_a_malformed_session_is_no_session(tmp_path, body):
    st = mk(tmp_path)
    os.makedirs(st.p("secrets"), exist_ok=True)
    open(st.p("secrets", "session.json"), "w").write(body)
    assert st.read_session() is None and not st.has_key()


def test_key_mac_proves_possession_without_exposing_the_key(tmp_path):
    import hashlib
    import hmac
    st = mk(tmp_path)
    assert st.key_mac("n1") == ""
    deliver(st)
    mac = st.key_mac("n1")
    assert mac == hmac.new(KEY.encode(), b"n1", hashlib.sha256).hexdigest()
    assert mac != st.key_mac("n2") and KEY not in mac


def test_stored_errors_never_carry_the_key(tmp_path):
    st = mk(tmp_path)
    deliver(st)
    st.set_error("StartStream failed: bad ingest rtmp://x/live/%s refused" % KEY)
    assert KEY not in st.last_error and "[redacted]" in st.last_error
    assert KEY not in json.dumps(st.snapshot())


def test_snapshot_reports_only_whether_a_key_is_delivered(tmp_path):
    st = mk(tmp_path)
    assert st.snapshot()["key_delivered"] is False
    deliver(st)
    snap = st.snapshot()
    assert snap["key_delivered"] is True and KEY not in json.dumps(snap)


class FakeWs:
    def __init__(self):
        self.calls, self.active, self.bytes, self.audio_active_at = [], False, 0, 0.0

    def request(self, kind, data=None):
        self.calls.append((kind, data))
        if kind == "GetStreamStatus":
            return {"outputActive": self.active, "outputReconnecting": False, "outputBytes": self.bytes}
        if kind == "StartStream":
            self.active = True
        if kind == "StopStream":
            self.active = False
        if kind == "GetStats":
            return {"activeFps": 30.0, "renderTotalFrames": 1000, "renderSkippedFrames": 0,
                    "outputTotalFrames": 1000, "outputSkippedFrames": 0}
        return {}


def test_start_output_hands_the_key_to_obs_over_the_websocket_only(tmp_path, monkeypatch):
    st = mk(tmp_path)
    deliver(st)
    st.ws = FakeWs()
    monkeypatch.setattr(st, "alive", lambda: True)
    assert st.start_output() is True
    kinds = [c[0] for c in st.ws.calls]
    assert kinds.index("SetStreamServiceSettings") < kinds.index("StartStream")
    svc = dict(st.ws.calls)["SetStreamServiceSettings"]["streamServiceSettings"]
    assert svc["key"] == KEY and svc["server"] == "rtmp://127.0.0.1:1935/live"
    assert st.baseline["renderTotalFrames"] == 1000
    assert KEY not in json.dumps(st.snapshot())


def test_start_output_without_a_session_does_nothing(tmp_path, monkeypatch):
    st = mk(tmp_path)
    st.ws = FakeWs()
    monkeypatch.setattr(st, "alive", lambda: True)
    assert st.start_output() is False and st.ws.calls == []


@pytest.fixture
def host_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ROOT", str(tmp_path))
    monkeypatch.setattr(agent, "STREAMS", {})
    monkeypatch.setitem(agent.HOST, "bench", None)
    monkeypatch.setattr(agent, "settings", lambda: {"max_streams": 2, "auto_restart": True, "restart_cap_per_hour": 3})
    monkeypatch.setattr(agent, "bring_up_and_stream", lambda s, *a: None)
    return agent


def add(host_agent, tmp_path, sid, slot, key=None, **extra):
    st = mk(tmp_path, sid, slot, **extra)
    st.bound = True   # its listeners are up: setup_error must come from the refusal alone
    host_agent.STREAMS[sid] = st
    if key:
        deliver(st, key)
    return st


def test_start_refuses_without_a_delivered_key(host_agent, tmp_path):
    st = add(host_agent, tmp_path, "office", 0)
    with pytest.raises(ValueError, match="no stream key"):
        agent.start_stream(st, {"takeover": True})
    assert st.state() == "setup_error" and not st.streaming


def test_a_real_ingest_needs_takeover(host_agent, tmp_path):
    st = add(host_agent, tmp_path, "office", 0)
    deliver(st, KEY, "rtmps://a.rtmps.youtube.com:443/live2")
    with pytest.raises(ValueError, match="takeover=true"):
        agent.start_stream(st, {"takeover": False})
    assert not st.streaming and st.state() == "setup_error"
    agent.start_stream(st, {"takeover": True})
    assert st.streaming and st.takeover and st.desired == "streaming" and st.refusal == ""


def test_a_local_sink_needs_no_takeover(host_agent, tmp_path):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    agent.start_stream(st, {})
    assert st.streaming and st.takeover is False


@pytest.mark.parametrize("server", ["http://x/live", "rtmp://user:pw@127.0.0.1/live", "nope", "rtmp://127.0.0.1/l?k=1"])
def test_a_bad_ingest_url_is_refused(host_agent, tmp_path, server):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    with pytest.raises(ValueError, match="rtmp"):
        agent.start_stream(st, {"server": server, "takeover": True})


def test_two_streams_with_the_same_key_are_refused_and_the_second_key_is_dropped(host_agent, tmp_path):
    a = add(host_agent, tmp_path, "office", 0, KEY)
    b = add(host_agent, tmp_path, "radio", 1, KEY)
    with pytest.raises(ValueError, match="same as stream 'office'"):
        agent.start_stream(b, {})
    assert not b.has_key() and not b.streaming and b.state() == "setup_error"
    assert a.has_key()
    c = add(host_agent, tmp_path, "third", 2, OTHER_KEY)
    agent.start_stream(c, {})                      # a different key is fine
    assert c.streaming


def test_stopping_clears_the_refusal_and_the_wish_to_stream(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    agent.start_stream(st, {})
    assert os.path.exists(st.p("desired.json"))
    monkeypatch.setattr(st, "stop_output", lambda: None)
    monkeypatch.setattr(st, "stop_obs", lambda *a: None)
    monkeypatch.setattr(agent.time, "sleep", lambda *_: None)
    agent.stop_stream(st)
    assert not st.streaming and st.desired == "stopped" and not os.path.exists(st.p("desired.json"))
    assert st.state() == "stopped"


def test_max_streams_is_enforced_at_start(host_agent, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "settings", lambda: {"max_streams": 1})
    a = add(host_agent, tmp_path, "office", 0, KEY)
    b = add(host_agent, tmp_path, "radio", 1, OTHER_KEY)
    monkeypatch.setattr(a, "alive", lambda: True)
    with pytest.raises(ValueError, match="max_streams"):
        agent.start_stream(b, {})


def test_an_adopted_obs_resumes_streaming_after_an_agent_restart(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    agent.start_stream(st, {"takeover": False})
    fresh = mk(tmp_path)                           # what the next agent builds from disk
    monkeypatch.setattr(fresh, "alive", lambda: True)
    assert fresh.resume_if_streaming() is True and fresh.streaming and fresh.desired == "streaming"
    gone = mk(tmp_path)                            # OBS did not survive: nothing resumes by itself
    monkeypatch.setattr(gone, "alive", lambda: False)
    assert gone.resume_if_streaming() is False and not gone.streaming


# -------------------------------------------------------------------- states
def streaming(tmp_path, monkeypatch, **live):
    st = mk(tmp_path)
    deliver(st)
    st.streaming, st.desired, st.bound = True, "streaming", True
    monkeypatch.setattr(st, "alive", lambda: True)
    now = 1000.0
    st.wd.reset(now - 100)
    st.live = {"at": now, "active": True, "reconnecting": False, "bytes": 5, **live}
    st.stats.record_report(30, "ANGLE Metal", 0)
    return st, now


def test_state_sending_only_when_everything_is_true(tmp_path, monkeypatch):
    st, now = streaming(tmp_path, monkeypatch)
    st.wd.bytes_changed_at = now
    assert st.stream_state(now + 0.1) == "sending"


def test_state_walks_through_starting_retrying_covered_silent(tmp_path, monkeypatch):
    st, now = streaming(tmp_path, monkeypatch, active=False)
    assert st.stream_state(now) == "starting"
    st.live["reconnecting"] = True
    assert st.stream_state(now) == "retrying"
    st.live.update(reconnecting=False, active=True)
    st.wd.bytes_changed_at = now
    st.stats.reset()                                 # the page stopped reporting
    assert st.stream_state(now) == "covered"
    st.stats.record_report(30, "gpu", 0)
    st.wd.silent = True
    assert st.stream_state(now) == "silent"
    st.wd.silent = False
    st.wd.bytes_changed_at = now - 25                # bytes flat 25 s
    assert st.stream_state(now) == "retrying"
    st.wd.bytes_changed_at = now
    st.wd.last_action, st.wd.last_action_at = watchdog.RESTART_OUTPUT, now - 5
    assert st.stream_state(now) == "retrying"        # the watchdog just acted
    st.live["at"] = now + 40
    st.wd.bytes_changed_at = now + 40
    assert st.stream_state(now + 40) == "sending"


def test_a_stale_observation_is_never_sending(tmp_path, monkeypatch):
    st, now = streaming(tmp_path, monkeypatch)
    assert st.stream_state(now + 60) == "retrying"
    st.live = None
    st.wd.restarts = 0
    assert st.stream_state(now) == "starting"


def test_state_without_streaming_keeps_the_pr3a_meanings(tmp_path, monkeypatch):
    st = mk(tmp_path)
    st.bound = True
    assert st.stream_state() == "stopped"
    st.desired = "running"
    assert st.stream_state() == "starting"
    monkeypatch.setattr(st, "alive", lambda: True)
    assert st.stream_state() == "running"        # OBS up, nothing streaming: never "sending"
    st.bound = False
    assert st.stream_state() == "setup_error"


def test_host_state_is_sending_only_when_a_stream_is(host_agent, tmp_path, monkeypatch):
    st, now = streaming(tmp_path, monkeypatch)
    st.wd.bytes_changed_at = time_now = __import__("time").time()
    st.live["at"] = time_now
    host_agent.STREAMS["office"] = st
    monkeypatch.setattr(agent.os, "access", lambda *a, **k: True)
    monkeypatch.setattr(agent, "listener_check", lambda: {})
    assert agent.current_state()["state"] == "sending"
    st.live["active"] = False                       # OBS up but the output is not active
    assert agent.current_state()["state"] == "starting"


# ------------------------------------------------------ watchdog acting on OBS
def test_actions_map_to_obs_operations_by_pid_never_by_name(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    ran = []
    monkeypatch.setattr(st, "start_output", lambda: ran.append("start"))
    monkeypatch.setattr(st, "stop_output", lambda: ran.append("stop"))
    monkeypatch.setattr(st, "refresh_source", lambda: ran.append("refresh"))
    monkeypatch.setattr(st, "stop_obs", lambda *a: ran.append("kill"))
    monkeypatch.setattr(agent.time, "sleep", lambda *_: None)
    agent.act(st, [watchdog.START_OUTPUT, watchdog.RESTART_OUTPUT, watchdog.REFRESH_SOURCE, watchdog.RESTART_OBS], 50)
    assert ran == ["start", "stop", "start", "refresh", "kill"]
    assert st.wd.restarts == 1 and not st.wd.may_restart(51) and st.wd.may_restart(52)


def test_observe_reports_a_dead_obs_and_a_silent_websocket(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    monkeypatch.setattr(st, "alive", lambda: False)
    assert agent.observe(st, 10)["ws_ok"] is False and agent.observe(st, 10)["alive"] is False
    monkeypatch.setattr(st, "alive", lambda: True)
    st.ws = FakeWs()
    st.ws.active, st.ws.bytes = True, 42
    o = agent.observe(st, 10)
    assert o["ws_ok"] and o["active"] and o["bytes"] == 42

    class Dead:
        def request(self, *a):
            raise obs_ws.ObsWsError("closed by OBS")
    st.ws = Dead()
    assert agent.observe(st, 10)["ws_ok"] is False and st.ws is None


def test_watch_tick_records_what_it_saw_and_acts_on_it(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    st.streaming, st.desired, st.bound = True, "streaming", True
    monkeypatch.setattr(st, "alive", lambda: True)
    st.ws = FakeWs()
    started = []
    monkeypatch.setattr(st, "start_output", lambda: started.append(1))
    agent.watch_stream(st)
    assert started == [1] and st.live["active"] is False   # inactive but wanted: start it
    assert st.watch_busy.acquire(blocking=False)           # the lock was released
    st.watch_busy.release()


# ----------------------------------------------------------------- verification
def test_verify_reports_each_layer_separately_and_never_ok_by_default(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    st.stream_started = True
    monkeypatch.setattr(st, "alive", lambda: True)
    st.pid = 99
    st.ws = FakeWs()
    st.ws.active = True
    st.baseline = {"renderTotalFrames": 0, "renderSkippedFrames": 0, "outputTotalFrames": 0, "outputSkippedFrames": 0}
    ticks = iter([{"outputBytes": 1000}, {"outputBytes": 90000}])
    real = st.ws.request

    def req(kind, data=None):
        if kind == "GetStreamStatus":
            return {"outputActive": True, "outputReconnecting": False, **next(ticks)}
        return real(kind, data)
    st.ws.request = req
    monkeypatch.setattr(agent, "process_table", lambda: ({99: (1.0, 2048)}, {}))
    st.stats.record_report(30, "ANGLE (Apple, ANGLE Metal Renderer: Apple M5 Pro)", 0, "live")
    st.stats.record_upstream(200)
    out = agent.verify(st, sample_s=0)
    assert out["websocket"]["ok"] and out["websocket"]["bytes_advancing"] and out["page"]["ok"]
    assert out["process"]["ok"] and out["ok"] is True
    assert "youtube" not in out and KEY not in json.dumps(out)   # layer 4 and the key live in the app


def test_verify_fails_when_bytes_are_flat_or_the_renderer_is_software(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    monkeypatch.setattr(st, "alive", lambda: True)
    st.pid = 99
    st.ws = FakeWs()
    st.ws.active, st.ws.bytes = True, 1000          # never moves
    monkeypatch.setattr(agent, "process_table", lambda: ({99: (1.0, 2048)}, {}))
    st.stats.record_report(30, "Google SwiftShader", 0)
    out = agent.verify(st, sample_s=0)
    assert out["websocket"]["bytes_advancing"] is False and out["websocket"]["ok"] is False
    assert out["page"]["ok"] is False and out["ok"] is False


def _healthy_stream(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    monkeypatch.setattr(st, "alive", lambda: True)
    st.pid = 99
    st.ws = FakeWs()
    st.ws.active = True
    st.baseline = {"renderTotalFrames": 0, "renderSkippedFrames": 0, "outputTotalFrames": 0, "outputSkippedFrames": 0}
    ticks = iter([{"outputBytes": 1000}, {"outputBytes": 90000}])
    real = st.ws.request

    def req(kind, data=None):
        if kind == "GetStreamStatus":
            return {"outputActive": True, "outputReconnecting": False, **next(ticks)}
        return real(kind, data)
    st.ws.request = req
    monkeypatch.setattr(agent, "process_table", lambda: ({99: (1.0, 2048)}, {}))
    return st


GPU = "ANGLE (Apple, ANGLE Metal Renderer: Apple M5 Pro)"


def test_verify_fails_when_the_page_has_no_successful_upstream_even_at_full_fps(host_agent, tmp_path, monkeypatch):
    """The 2026-12-12 incident: every asset 403ed, the page drew ~29 fps of an empty scene, verify said ok."""
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_report(29.5, GPU, 0, "connecting")
    st.stats.record_upstream(403, "upstream 403 GET /api/apps/the-aw-office/gestures.js")
    out = agent.verify(st, sample_s=0)
    assert out["websocket"]["ok"] is True                  # the encoder itself is fine
    assert out["page"]["ok"] is False and out["ok"] is False
    assert out["page"]["upstream_ok_total"] == 0 and out["page"]["upstream_bad"] == 1
    assert "gestures.js" in out["page"]["error"]


def test_verify_names_a_blocked_page_asset_and_the_ensure_scope_fix(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_report(29.5, GPU, 0, "connecting")
    st.stats.record_upstream(200)
    st.stats.record_upstream(403, "upstream 403 GET /api/apps/the-aw-office/models.js", "/api/apps/the-aw-office/models.js")
    out = agent.verify(st, sample_s=0)
    assert out["page"]["ok"] is False and out["page"]["blocked_paths"] == ["/api/apps/the-aw-office/models.js"]
    assert "ensure-scope" in out["page"]["warning"] and "models.js" in out["page"]["error"]


def test_verify_flags_a_scope_that_blocks_the_dj_audio_paths(host_agent, tmp_path, monkeypatch):
    """audio=page with the scope 403ing the DJ playlist: a failing audio layer naming the path, not silence."""
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.cfg["audio"] = "page"
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(403, "upstream 403 GET /api/apps/dj/live.m3u8", "/api/apps/dj/live.m3u8")
    out = agent.verify(st, sample_s=0)
    assert out["page"]["ok"] is True                         # the scene itself loads
    assert out["audio"]["ok"] is False and out["ok"] is False
    assert out["audio"]["blocked_paths"] == ["/api/apps/dj/live.m3u8"]
    assert "live.m3u8" in out["audio"]["error"]


def test_verify_reports_a_rejected_page_key_apart_from_a_scope_block(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.cfg["audio"] = "page"
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(401, "x", "/api/apps/dj/live.m3u8")
    out = agent.verify(st, sample_s=0)
    assert out["audio"]["ok"] is False and out["audio"]["blocked_paths"] == []
    assert out["audio"]["rejected_paths"] == ["/api/apps/dj/live.m3u8"]
    assert "rejected" in out["audio"]["error"] and "scope" not in out["audio"]["error"]


def test_reasserting_a_spec_retries_the_binds_of_an_unbound_stream(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    body = {**st.cfg, "autostart": False}
    st.cfg = agent.validate_cfg(body)
    st.bound = False
    monkeypatch.setattr(st, "alive", lambda: False)
    assert agent.add_stream(body) is not st                 # recreated so the listeners are retried


def test_a_denied_non_audio_path_does_not_fail_the_audio_layer(host_agent, tmp_path, monkeypatch):
    """/reload.js 403 only loses the remote reload; it is page.upstream_bad, not an audio failure."""
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.cfg["audio"] = "page"
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(403, "x", "/api/apps/the-aw-office/reload.js")
    out = agent.verify(st, sample_s=0)
    assert out["audio"]["ok"] is True and out["audio"]["blocked_paths"] == [] and out["ok"] is True
    assert out["page"]["upstream_bad"] == 1


def test_a_401_on_a_non_audio_path_still_fails_the_audio_layer(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.cfg["audio"] = "page"
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(401, "x", "/api/apps/the-aw-office/reload.js")
    out = agent.verify(st, sample_s=0)
    assert out["ok"] is False and out["audio"]["rejected_paths"] == ["/api/apps/the-aw-office/reload.js"]


def test_a_401_is_a_rejected_key_not_a_scope_problem(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.cfg["audio"] = "page"
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(401, "upstream 401", "/api/apps/dj/live.m3u8")
    out = agent.verify(st, sample_s=0)
    assert out["audio"]["ok"] is False and out["ok"] is False
    assert out["audio"]["blocked_paths"] == [] and out["audio"]["rejected_paths"] == ["/api/apps/dj/live.m3u8"]
    assert "rejected (401)" in out["audio"]["error"] and "scope" not in out["audio"]["error"]


def test_audio_blocked_paths_are_ignored_when_the_stream_has_no_audio(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.cfg["audio"] = "off"
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(403, "x", "/api/apps/dj/live.m3u8")
    out = agent.verify(st, sample_s=0)
    assert out["audio"]["ok"] is True and out["audio"]["blocked_paths"] == []


def test_reasserting_an_unchanged_spec_succeeds_while_the_stream_runs(host_agent, tmp_path, monkeypatch):
    """obs_stream_reconcile must be safe on a live stream; a changed spec still needs a stop."""
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    body = {**st.cfg, "autostart": False}
    st.cfg = agent.validate_cfg(body)                      # as save_stream persisted it
    st.bound = True
    assert agent.add_stream(body) is st
    with pytest.raises(ValueError, match="is running"):
        agent.add_stream({**body, "audio": "off" if body.get("audio") == "page" else "page"})


def test_verify_fails_when_the_page_is_stuck_connecting_despite_upstream_ok(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_upstream(200)
    st.stats.record_report(30, GPU, 0, "connecting")
    out = agent.verify(st, sample_s=0)
    assert out["page"]["ok"] is False and out["ok"] is False
    assert out["page"]["conn_state"] == "connecting" and "CONNECTING" in out["page"]["error"]


def test_verify_fails_a_no_access_page_with_its_own_error_even_with_upstream_ok(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_upstream(200)
    st.stats.record_report(30, GPU, 0, "no-access")
    out = agent.verify(st, sample_s=0)
    assert out["page"]["ok"] is False and out["ok"] is False and out["page"]["conn_state"] == "no-access"
    assert "no role in The AW Office" in out["page"]["error"] and "Settings" in out["page"]["error"]
    assert "CONNECTING" not in out["page"]["error"]


@pytest.mark.parametrize("pill", ["unreachable", "unconfigured"])
def test_verify_fails_on_office_upstream_outage_even_with_relay_200s(host_agent, tmp_path, monkeypatch, pill):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_upstream(200)                          # SSE heartbeats still answer 200
    st.stats.record_report(30, GPU, 0, pill)
    out = agent.verify(st, sample_s=0)
    assert out["page"]["ok"] is False and out["ok"] is False and pill.upper() in out["page"]["error"]


def test_verify_passes_for_a_page_that_loaded_once_and_only_animates(host_agent, tmp_path, monkeypatch):
    import time
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_upstream(200)
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + 61)   # the load is older than any sliding window
    st.stats.record_report(30, GPU, 0, "")
    out = agent.verify(st, sample_s=0)
    assert out["page"]["upstream_ok"] == 0 and out["page"]["upstream_ok_total"] == 1
    assert out["page"]["ok"] is True


def test_verify_passes_when_page_upstream_ok_and_pill_is_live_or_absent(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_upstream(200)
    st.stats.record_report(30, GPU, 0, "")                 # a page without a connection pill
    assert agent.verify(st, sample_s=0)["page"]["ok"] is True


def test_probe_reports_the_connection_pill_and_the_report_endpoint_stores_it():
    import relay
    assert 'getElementById("conn")' in relay.PROBE_JS and "conn: connState()" in relay.PROBE_JS
    stats = relay.Stats()
    srv = relay.make_relay(stats, "http://127.0.0.1:1", lambda: "k", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"fps": 30, "renderer": GPU, "errors": 0, "conn": "connecting"}).encode()
        urllib.request.urlopen(urllib.request.Request(
            "http://127.0.0.1:%d/__aw/report" % srv.server_address[1], data=body, method="POST"))
    finally:
        srv.shutdown()
    assert stats.snapshot()["conn_state"] == "connecting"


def test_verify_with_obs_down_names_the_failure(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    monkeypatch.setattr(st, "alive", lambda: False)
    out = agent.verify(st, sample_s=0)
    assert out["ok"] is False and out["process"]["ok"] is False and out["websocket"]["error"]


# ---------------------------------------------------------------- control API
@pytest.fixture
def control(host_agent, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "control_token", lambda: "tok")
    srv = agent.ThreadingHTTPServer(("127.0.0.1", 0), agent.Control)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body or {}).encode(),
                                     headers={"X-Aw-Token": "tok"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    yield call
    srv.shutdown()


def test_control_api_start_refusal_key_check_and_stop(control, host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0)
    code, out = control("POST", "/streams/office/stream/start", {"takeover": True})
    assert code == 400 and "no stream key" in out["error"]
    assert control("POST", "/streams/office/key/check", {"nonce": "n"}) == (200, {"present": False, "mac": ""})
    deliver(st, KEY, "rtmps://a.rtmps.youtube.com:443/live2")
    code, out = control("POST", "/streams/office/stream/start", {"takeover": False})
    assert code == 400 and "takeover" in out["error"]
    code, out = control("POST", "/streams/office/key/check", {"nonce": "n"})
    assert out["present"] and out["mac"] == st.key_mac("n") and KEY not in json.dumps(out)
    code, out = control("GET", "/streams/office/state")
    assert out["state"] == "setup_error" and KEY not in json.dumps(out)
    monkeypatch.setattr(st, "stop_output", lambda: None)
    monkeypatch.setattr(st, "stop_obs", lambda *a: None)
    monkeypatch.setattr(agent.time, "sleep", lambda *_: None)
    assert control("POST", "/streams/office/stream/stop")[0] == 200
    assert control("GET", "/streams/office/state")[1]["state"] == "stopped"


def test_control_api_refuses_a_bench_on_a_streaming_stream(control, host_agent, tmp_path):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    agent.start_stream(st, {})
    code, out = control("POST", "/streams/office/bench/start", {"seconds": 10})
    assert code == 409 and "streaming" in out["error"]


# ------------------------------------------------------------ audio meter events
def test_volume_meter_events_mark_audio_activity():
    ws = obs_ws.ObsWs(events=obs_ws.EVENT_INPUT_VOLUME_METERS)
    ws._on_event({"eventType": "InputVolumeMeters", "eventData": {"inputs": [
        {"inputName": "x", "inputLevelsMul": [[0.0, 0.0, 0.0]]}]}})
    assert ws.meter_seen_at and not ws.audio_active_at          # a meter, but silence
    ws._on_event({"eventType": "InputVolumeMeters", "eventData": {"inputs": [
        {"inputName": "x", "inputLevelsMul": [[0.2, 0.3, 0.3]]}]}})
    assert ws.audio_active_at
    ws2 = obs_ws.ObsWs()
    ws2._on_event({"eventType": "StreamStateChanged", "eventData": {}})
    assert not ws2.meter_seen_at


# =============================================================== the app side
class FakeMac:
    def __init__(self):
        self.cmds, self.uploads, self.agent = [], [], []

    def exec(self, command, timeout=30, host_override=None):
        self.cmds.append(command)
        if command.strip() == "echo $HOME":
            return "/Users/aw\n", "", 0
        if "/stream/start" in command:
            return json.dumps({"ok": True, "state": "starting"}), "", 0
        if "/key/check" in command:
            return json.dumps(self.key_reply), "", 0
        if "/verify" in command:
            return json.dumps(self.verify_reply), "", 0
        return "{}", "", 0

    def upload(self, local, remote, timeout=300.0, host_override=None):
        with open(local, "rb") as fh:
            self.uploads.append((remote, fh.read(), oct(os.stat(local).st_mode & 0o777)))
        return {}


@pytest.fixture
def mac(monkeypatch):
    m = FakeMac()
    m.key_reply = {"present": True, "mac": ""}
    m.verify_reply = {"stream": "office", "ok": True, "process": {"ok": True}, "websocket": {"ok": True},
                      "page": {"ok": True}}
    monkeypatch.setattr(remote_host, "exec", m.exec)
    monkeypatch.setattr(remote_host, "upload", m.upload)
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda name, reason: {
        "yt_office": KEY, "yt_radio": OTHER_KEY, "page_k": "P" * 30}.get(name, "?"))
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})
    return m


def add_stream(**kw):
    spec = {"id": "office", "page_url": "https://h.test/p", "page_key_secret": "page_k",
            "stream_key_secret": "yt_office", **kw}
    registry.Registry().add(spec, 4)


def run(name, **args):
    return json.loads(tools.HANDLERS[name](args))


def test_obs_start_refuses_a_real_ingest_without_takeover_before_reading_the_vault(mac, monkeypatch):
    add_stream()
    reads = []
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda *a: reads.append(a) or KEY)
    with pytest.raises(registry.RegistryError, match="takeover=true"):
        run("obs_start", stream="office")
    with pytest.raises(registry.RegistryError, match="takeover=true"):
        run("obs_start", stream="office", takeover="yes")      # only a real boolean true counts
    assert reads == [] and mac.uploads == [] and mac.cmds == []


def test_obs_start_to_a_local_sink_delivers_the_key_by_upload_only(mac):
    add_stream()
    out = run("obs_start", stream="office", rtmp_server="rtmp://127.0.0.1:1935/live")
    assert out["state"] == "starting" and out["target"] == "local test sink"
    assert KEY not in json.dumps(out) and all(KEY not in c for c in mac.cmds)
    session = [u for u in mac.uploads if u[0].endswith("/streams/office/secrets/session.json")]
    assert len(session) == 1 and json.loads(session[0][1]) == {"server": "rtmp://127.0.0.1:1935/live", "key": KEY}
    assert session[0][2] == "0o600"
    assert any("chmod 600" in c and "session.json" in c for c in mac.cmds)
    start = [c for c in mac.cmds if "/stream/start" in c][0]
    assert '"takeover": false' in start and KEY not in start


def test_obs_start_real_ingest_with_takeover_is_allowed_and_labelled(mac):
    add_stream()
    out = run("obs_start", stream="office", takeover=True)
    assert out["target"] == "real ingest" and out["takeover"] is True
    start = [c for c in mac.cmds if "/stream/start" in c][0]
    assert "rtmps://a.rtmps.youtube.com" in start and '"takeover": true' in start


def test_obs_start_needs_a_stream_key_secret(mac):
    registry.Registry().add({"id": "office", "page_url": "https://h.test/p"}, 4)
    with pytest.raises(registry.RegistryError, match="stream_key_secret"):
        run("obs_start", stream="office", takeover=True)


def test_two_streams_may_not_name_the_same_key_secret(mac):
    add_stream()
    with pytest.raises(registry.RegistryError, match="one key, one encoder"):
        registry.Registry().add({"id": "radio", "page_url": "https://h.test/q", "stream_key_secret": "yt_office"}, 4)


def test_obs_start_never_leaks_the_key_through_an_error(mac, monkeypatch):
    add_stream()

    def boom(*a, **k):
        raise host.AgentError("agent said no for key %s" % KEY)
    monkeypatch.setattr(host, "stream_start", boom)
    with pytest.raises(host.AgentError) as e:
        run("obs_start", stream="office", takeover=True)
    assert KEY not in str(e.value) and "[redacted]" in str(e.value)


def test_obs_start_is_per_stream(mac):
    add_stream()
    registry.Registry().add({"id": "radio", "page_url": "https://h.test/q", "stream_key_secret": "yt_radio"}, 4)
    run("obs_start", stream="radio", takeover=True)
    assert [u[0] for u in mac.uploads if "session.json" in u[0]] == ["/Users/aw/.aw-obs-studio/streams/radio/secrets/session.json"]
    with pytest.raises(registry.RegistryError):
        run("obs_start", takeover=True)                       # no default stream
    with pytest.raises(registry.RegistryError):
        run("obs_start", stream="ghost", takeover=True)


def test_obs_stop_and_verify_need_a_stream(mac):
    add_stream()
    assert run("obs_stop", stream="office")["state"] == "stopped"
    assert any("/streams/office/stream/stop" in c for c in mac.cmds)
    for name in ("obs_stop", "obs_verify", "obs_start"):
        with pytest.raises(registry.RegistryError):
            run(name)


def _mac_for(key):
    import hashlib
    import hmac

    def check(nonce):
        return hmac.new(key.encode(), nonce.encode(), hashlib.sha256).hexdigest()
    return check


def test_key_matches_vault_true_false_and_unreadable(mac, monkeypatch):
    add_stream()
    check = {"k": _mac_for(KEY)}

    def exec_(command, timeout=30, host_override=None):
        if "/key/check" in command:
            nonce = json.loads(command.split("-d ", 1)[1].split("' ")[0].strip("'"))["nonce"]
            return json.dumps({"present": True, "mac": check["k"](nonce)}), "", 0
        return mac.exec(command, timeout, host_override)
    monkeypatch.setattr(remote_host, "exec", exec_)
    out = run("obs_verify", stream="office")
    assert out["key_matches_vault"] is True and out["ok"] is True
    check["k"] = _mac_for(OTHER_KEY)                       # the Mac holds yesterday's key
    out = run("obs_verify", stream="office")
    assert out["key_matches_vault"] is False and out["ok"] is False
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda *a: (_ for _ in ()).throw(
        secrets_client.SecretError("gate on")))
    out = run("obs_verify", stream="office")
    assert out["key_matches_vault"] is None and "vault not readable" in out["reason"] and out["ok"] is False
    assert KEY not in json.dumps(out) and OTHER_KEY not in json.dumps(out)


def test_verify_says_no_key_when_none_was_delivered(mac):
    add_stream()
    mac.key_reply = {"present": False, "mac": ""}
    out = run("obs_verify", stream="office")
    assert out["key_matches_vault"] is False and out["ok"] is False


def test_verify_reports_layer_4_as_needs_oauth_by_default(mac, monkeypatch):
    add_stream()
    monkeypatch.setattr(youtube, "_fetch", lambda url: (_ for _ in ()).throw(AssertionError("must not fetch")))
    out = run("obs_verify", stream="office")
    assert out["youtube"]["status"] == "needs_oauth" and "OAuth" in out["youtube"]["reason"]


@pytest.mark.parametrize("html,want", [('..."isLiveNow":true...', "live"), ('"isLiveNow":false', "not_live"),
                                       ("<html>consent wall</html>", "unknown")])
def test_youtube_watch_state_parses_best_effort(html, want):
    assert youtube.watch_state("dQw4w9WgXcQ", fetch=lambda url: html)["status"] == want


def test_youtube_unreachable_or_bad_id_is_unknown_never_ok():
    def down(url):
        raise urllib.error.URLError("no route")
    assert youtube.watch_state("dQw4w9WgXcQ", fetch=down)["status"] == "unknown"
    assert youtube.watch_state("../../x", fetch=lambda u: '"isLiveNow":true')["status"] == "unknown"
    assert youtube.watch_state(None)["status"] == "unknown"


def test_registry_validates_the_ingest_url():
    reg = registry.Registry()
    base = {"id": "office", "page_url": "https://h.test/p"}
    for bad in ("http://x/l", "rtmp://u:p@h/l", "nope", "rtmp://h/l?key=1"):
        with pytest.raises(registry.RegistryError, match="rtmp_server"):
            reg.add({**base, "rtmp_server": bad}, 4)
    assert reg.add({**base, "rtmp_server": "rtmp://127.0.0.1:1935/live"}, 4)["rtmp_server"].startswith("rtmp://127")


def test_stream_key_sync_rejects_a_malformed_key(mac):
    for bad in ("", "has space", "x" * 600):
        with pytest.raises(host.AgentError):
            host.sync_stream_key("office", bad, "rtmp://127.0.0.1/l")
    assert mac.uploads == []


# ------------------------------------------------- caller-scoped vault approval
def _secrets_api(monkeypatch, entry, read=(200, {"value": "V"})):
    seen = []

    def call(method, path, body=None):
        seen.append((method, path, body))
        if method == "GET":
            return 200, {"secrets": [dict(name="k", **entry)]}
        return read
    monkeypatch.setattr(secrets_client, "_call", call)
    return seen


def test_an_allowlisted_app_reads_a_gated_secret_unattended(monkeypatch):
    seen = _secrets_api(monkeypatch, {"auto_approve": False, "auto_approve_for": "agent:other, agent:obs-studio"})
    assert secrets_client.fetch_secret("k", "why") == "V"
    method, path, body = seen[-1]
    assert (method, path) == ("POST", "/api/apps/secrets/secrets/k/read")
    assert body["agent"] == "obs-studio" and body["reason"] == "why"


def test_an_open_gate_still_works_and_identifies_the_app(monkeypatch):
    seen = _secrets_api(monkeypatch, {"auto_approve": True})
    assert secrets_client.fetch_secret("k", "why") == "V"
    assert seen[-1][2]["agent"] == "obs-studio"


@pytest.mark.parametrize("allow", ["", "agent:other", "agent:obs-studio-x", "obs-studio", "agent:*"])
def test_another_identity_does_not_unlock_a_gated_secret_and_no_read_is_made(monkeypatch, allow):
    seen = _secrets_api(monkeypatch, {"auto_approve": False, "auto_approve_for": allow})
    with pytest.raises(secrets_client.SecretError, match="agent:obs-studio"):
        secrets_client.fetch_secret("k", "why")
    assert all(m == "GET" for m, _, _ in seen)


def test_a_read_that_stays_pending_is_not_a_value(monkeypatch):
    _secrets_api(monkeypatch, {"auto_approve": True}, read=(200, {"status": "pending", "request_id": "r"}))
    with pytest.raises(secrets_client.SecretError, match="waiting for a human"):
        secrets_client.fetch_secret("k", "why")


# ------------------------------------------------------------------------- CLI
def test_cli_start_stop_verify_need_a_stream_and_pass_takeover_explicitly(monkeypatch, capsys):
    import obs_studio
    calls = []
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: calls.append((m, p)) or (200, {"ok": True}))
    for verb in ("start", "stop", "verify"):
        assert obs_studio.run([verb]) == 2
    assert calls == []
    assert obs_studio.run(["start", "office"]) == 0
    assert obs_studio.run(["start", "office", "--takeover", "--rtmp-server", "rtmps://a/b c"]) == 0
    assert obs_studio.run(["stop", "office"]) == 0 and obs_studio.run(["verify", "office"]) == 0
    assert calls == [("POST", "/streams/office/start?takeover=false"),
                     ("POST", "/streams/office/start?takeover=true&rtmp_server=rtmps%3A%2F%2Fa%2Fb%20c"),
                     ("POST", "/streams/office/stop"), ("GET", "/streams/office/verify")]


# ------------------------------------------------------------- review round 1
def test_stop_kills_obs_even_when_the_websocket_hangs(host_agent, tmp_path, monkeypatch):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    agent.start_stream(st, {})
    killed = []

    def hang():
        raise TimeoutError("timed out")
    monkeypatch.setattr(st, "stop_output", hang)
    monkeypatch.setattr(st, "stop_obs", lambda *a: killed.append(1))
    monkeypatch.setattr(agent.time, "sleep", lambda *_: None)
    with pytest.raises(TimeoutError):
        agent.stop_stream(st)
    assert killed == [1] and not st.streaming and st.desired == "stopped"


class OutputWs(FakeWs):
    """Like OBS: service settings are refused while the output runs."""

    def request(self, kind, data=None):
        if kind == "SetStreamServiceSettings" and self.active:
            raise obs_ws.ObsWsError("OutputRunning")
        if kind == "SetStreamServiceSettings":
            self.service = data["streamServiceSettings"]
        return super().request(kind, data)


def test_a_repeated_start_with_a_rotated_key_restarts_the_output_with_the_new_key(tmp_path, monkeypatch):
    st = mk(tmp_path)
    deliver(st)
    st.ws = OutputWs()
    monkeypatch.setattr(st, "alive", lambda: True)
    monkeypatch.setattr(streams.time, "sleep", lambda *_: None)
    assert st.start_output() and st.ws.service["key"] == KEY
    st.ws.calls.clear()
    assert st.start_output() and st.ws.calls == [("GetStreamStatus", None)]   # same session: untouched
    deliver(st, OTHER_KEY)
    st.reapply = True
    assert st.start_output() is True
    kinds = [c[0] for c in st.ws.calls]
    assert kinds.index("StopStream") < kinds.index("SetStreamServiceSettings") < kinds.index("StartStream")
    assert st.ws.service["key"] == OTHER_KEY and st.last_error == ""


def test_an_adopted_output_is_trusted_unless_an_explicit_start_asks(tmp_path, monkeypatch):
    st = mk(tmp_path)
    deliver(st)
    st.ws = OutputWs()
    st.ws.active = True
    monkeypatch.setattr(st, "alive", lambda: True)
    monkeypatch.setattr(streams.time, "sleep", lambda *_: None)
    assert st.start_output() and "StopStream" not in [c[0] for c in st.ws.calls]   # the watchdog path
    st.applied = None
    st.reapply = True
    assert st.start_output() and "StopStream" in [c[0] for c in st.ws.calls]       # an explicit start


def test_start_is_refused_while_the_stream_is_in_a_running_bench(host_agent, tmp_path):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    assert agent.reserve_bench(["office"], 10) is not None
    with pytest.raises(ValueError, match="running bench"):
        agent.start_stream(st, {})
    assert not st.streaming


def test_a_bench_cannot_be_reserved_for_a_streaming_stream(host_agent, tmp_path):
    st = add(host_agent, tmp_path, "office", 0, KEY)
    agent.start_stream(st, {})
    with pytest.raises(ValueError, match="streaming"):
        agent.reserve_bench(["office"], 10)
    assert (agent.HOST["bench"] or {}).get("state") != "running"


def test_verify_lists_current_page_401s_apart_from_audio_paths(host_agent, tmp_path, monkeypatch):
    st = _healthy_stream(host_agent, tmp_path, monkeypatch)
    st.stats.record_report(29.5, GPU, 0, "live")
    st.stats.record_upstream(200)
    st.stats.record_upstream(401, "x", "/layout.js")
    st.stats.record_upstream(401, "x", "/api/apps/dj/live.m3u8")
    out = agent.verify(st, sample_s=0)
    assert out["page"]["rejected_paths"] == ["/layout.js"]


class PendingWs(OutputWs):
    """OBS accepts StartStream but reports the output inactive while it connects."""
    def request(self, kind, data=None):
        r = super().request(kind, data)
        if kind == "StartStream":
            self.active = False
            time.sleep(0.2)
        return r


def test_concurrent_start_output_issues_one_start_stream(tmp_path, monkeypatch):
    # relaunch path and watchdog both start the output right after a relaunch
    st = mk(tmp_path)
    deliver(st)
    st.ws = PendingWs()
    monkeypatch.setattr(st, "alive", lambda: True)
    ts = [threading.Thread(target=st.start_output) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert [c[0] for c in st.ws.calls].count("StartStream") == 1


def test_start_output_does_not_restart_a_connecting_output(tmp_path, monkeypatch):
    st = mk(tmp_path)
    deliver(st)
    st.ws = PendingWs()
    monkeypatch.setattr(st, "alive", lambda: True)
    assert st.start_output() and st.start_output()
    assert [c[0] for c in st.ws.calls].count("StartStream") == 1
    st.output_started_at -= streams.OUTPUT_SETTLE_S + 1     # still inactive after the settle: retry
    assert st.start_output()
    assert [c[0] for c in st.ws.calls].count("StartStream") == 2


def test_repeated_explicit_starts_do_not_bypass_the_connecting_guard(tmp_path, monkeypatch):
    # an explicit start sets reapply; an identical session must still not double-start
    st = mk(tmp_path)
    deliver(st)
    st.ws = PendingWs()
    monkeypatch.setattr(st, "alive", lambda: True)
    for _ in range(2):
        st.reapply = True
        assert st.start_output()
    assert [c[0] for c in st.ws.calls].count("StartStream") == 1


def test_obs_start_real_ingest_ensures_the_broadcast_in_background(mac, monkeypatch):
    add_stream()
    ensured = []
    monkeypatch.setattr(youtube_api, "credentials_configured", lambda *a, **k: True)
    monkeypatch.setattr(youtube_api, "ensure_in_background", lambda sid: ensured.append(sid))
    out = run("obs_start", stream="office", takeover=True)
    assert ensured == ["office"] and out["youtube"] == "ensuring in background"


def test_obs_start_without_oauth_reports_needs_oauth_and_still_starts(mac, monkeypatch):
    add_stream()
    monkeypatch.setattr(youtube_api, "credentials_configured", lambda *a, **k: False)
    monkeypatch.setattr(youtube_api, "ensure_in_background", lambda sid: pytest.fail("no credentials, no ensure"))
    out = run("obs_start", stream="office", takeover=True)
    assert out["youtube"] == "needs_oauth" and out["state"]


def test_obs_start_local_sink_never_touches_youtube(mac, monkeypatch):
    add_stream()
    monkeypatch.setattr(youtube_api, "credentials_configured", lambda *a, **k: pytest.fail("must not ask"))
    out = run("obs_start", stream="office", rtmp_server="rtmp://127.0.0.1:1935/live")
    assert out["youtube"].startswith("skipped")
