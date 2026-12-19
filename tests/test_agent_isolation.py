"""Mac agent v7: per-stream auto_restart and the veto over every automatic path.
Fake clock, nothing touches a Mac. Design obs-settings-monitor-design-v1-isolation."""
import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import ledger  # noqa: E402
import watchdog  # noqa: E402

from test_stream_session import KEY, mk  # noqa: E402

NOW = 10_000.0
ALL = [watchdog.START_OUTPUT, watchdog.RESTART_OUTPUT, watchdog.REFRESH_SOURCE, watchdog.RESTART_OBS]


@pytest.fixture
def ha(tmp_path, monkeypatch):
    cfg = {"max_streams": 4, "auto_restart": True, "restart_cap_per_hour": 3}
    monkeypatch.setattr(agent, "ROOT", str(tmp_path))
    monkeypatch.setattr(agent, "STREAMS", {})
    monkeypatch.setattr(agent, "settings", lambda: cfg)
    monkeypatch.setattr(agent, "log", lambda *_: None)
    monkeypatch.setattr(agent.time, "sleep", lambda *_: None)
    monkeypatch.setattr(agent.os, "access", lambda *a: True)
    monkeypatch.setattr(agent, "bring_up_and_stream", lambda s, *a: None)
    agent.cfg = cfg
    return agent


def stream(tmp_path, sid, slot, alive=True, **extra):
    st = mk(tmp_path, sid, slot, **extra)
    os.makedirs(st.dir, exist_ok=True)
    st.bound, st.streaming, st.desired = True, True, "streaming"
    st.policy_fn = lambda: agent.stream_policy(st)
    agent.STREAMS[sid] = st
    st.ran, st.killed = [], []
    st.start_output = lambda: st.ran.append("start_output")
    st.stop_output = lambda: st.ran.append("stop_output")
    st.refresh_source = lambda: st.ran.append("refresh_source")
    st.stop_obs = lambda *a: (st.killed.append(sid), setattr(st, "pid", 0))
    st.alive = lambda: alive and not st.killed
    st.pid = 77 if alive else 0
    return st


def ledger_of(st):
    return st.restart_stamps()


# 1. global off
def test_global_off_every_automatic_path_does_nothing(ha, tmp_path):
    ha.cfg["auto_restart"] = False
    st = stream(tmp_path, "radio", 0)
    st.persist_desired()
    ha.act(st, ALL, NOW)
    assert st.ran == [] and st.killed == [] and ledger_of(st) == []
    # a died OBS: not relaunched, no ledger, intent kept
    dead = stream(tmp_path, "gone", 1, alive=False)
    dead.pid = 55                       # it died on its own
    dead.persist_desired()
    ha.supervise_once(NOW)
    assert dead.hold and dead.block_reason == ledger.GLOBAL_OFF and ledger_of(dead) == []
    # /recover
    with pytest.raises(ValueError, match="auto-restart is off"):
        ha.recover_stream(st)
    assert ledger_of(st) == [] and st.desired == "streaming"
    assert os.path.exists(st.p("desired.json")) and os.path.exists(dead.p("desired.json"))


def test_a_vetoed_watch_tick_does_not_read_as_retrying(ha, tmp_path, monkeypatch):
    ha.cfg["auto_restart"] = False
    st = stream(tmp_path, "radio", 0)
    monkeypatch.setattr(ha, "observe", lambda s, now: {"alive": True, "ws_ok": False, "want_stream": True,
                                                       "since_start_s": 999})
    st.wd.last_ws_ok = NOW - 500          # would be RESTART_OBS under no veto
    ha.watch_stream(st)
    assert st.wd.last_action == "" and st.killed == [] and st.wd.restarts == 0
    ha.cfg["auto_restart"] = True          # veto lifts: the clocks start clean, no instant kill
    ha.watch_stream(st)
    assert st.killed == []


# 2. excluded stream beside an eligible one
def test_excluded_stream_untouched_while_eligible_one_acts(ha, tmp_path):
    ex = stream(tmp_path, "office", 0, auto_restart=False)
    ok = stream(tmp_path, "radio", 1)
    before = (ex.pid, ex.started_at, ledger_of(ex))
    for s in (ex, ok):
        ha.act(s, ALL, NOW)
    assert ex.ran == [] and ex.killed == [] and (ex.pid, ex.started_at, ledger_of(ex)) == before
    assert ok.ran == ["start_output", "stop_output", "start_output", "refresh_source"] and ok.killed == ["radio"]
    assert ledger_of(ok) == [NOW]


def test_excluded_dead_obs_is_not_relaunched_but_intent_is_kept(ha, tmp_path):
    ex = stream(tmp_path, "office", 0, alive=False, auto_restart=False)
    ex.pid = 55                        # it died on its own
    ex.persist_desired()
    ha.supervise_once(NOW)
    assert ex.hold and ex.block_reason == ledger.STREAM_OFF and ledger_of(ex) == []
    assert ex.wd.restarts == 0 and ex.streaming and os.path.exists(ex.p("desired.json"))
    with pytest.raises(ValueError, match="auto-restart is off for this stream"):
        ha.recover_stream(ex)


# 4. persistence and the spec comparison
def put(ha, tmp_path, sid, slot, **extra):
    body = {"id": sid, "page_url": "https://aw.example.test/p", "slot": slot, **extra}
    return ha.add_stream(body)


def test_flag_survives_stream_json_an_agent_restart_and_a_put_that_omits_it(ha, tmp_path, monkeypatch):
    monkeypatch.setattr(agent.streams_mod.Stream, "start_servers", lambda self: None)
    monkeypatch.setattr(agent.streams_mod.Stream, "stop_servers", lambda self: None)
    st = put(ha, tmp_path, "office", 0, auto_restart=False)
    assert json.load(open(st.p("stream.json")))["auto_restart"] is False
    st.bound = True
    put(ha, tmp_path, "office", 0)                           # omits the key: stored value stays
    assert st.cfg["auto_restart"] is False
    assert json.load(open(st.p("stream.json")))["auto_restart"] is False
    ha.STREAMS.clear()                                       # agent restart
    monkeypatch.setattr(agent.streams_mod.Stream, "adopt", lambda self: None)
    ha.load_streams()
    assert ha.STREAMS["office"].cfg["auto_restart"] is False
    assert ha.veto_reason(ha.STREAMS["office"]) == ledger.STREAM_OFF


def test_omitted_monitor_keeps_the_stored_false(ha, tmp_path, monkeypatch):
    monkeypatch.setattr(agent.streams_mod.Stream, "start_servers", lambda self: None)
    st = put(ha, tmp_path, "office", 0, monitor=False)
    st.bound = True
    put(ha, tmp_path, "office", 0)
    assert st.cfg["monitor"] is False


def test_old_stream_json_without_the_key_is_not_excluded_and_reassert_on_a_running_stream_is_accepted(
        ha, tmp_path, monkeypatch):
    monkeypatch.setattr(agent.streams_mod.Stream, "start_servers", lambda self: None)
    st = stream(tmp_path, "radio", 0, page_url="https://aw.example.test/p")
    st.cfg.update(id="radio", slot=0, page_url="https://aw.example.test/p", audio="off", autostart=False)
    st.cfg.pop("auto_restart", None), st.cfg.pop("monitor", None)
    assert ha.veto_reason(st) == ""
    assert put(ha, tmp_path, "radio", 0, auto_restart=True, monitor=True) is st     # no refusal
    assert "auto_restart" not in st.cfg                                               # nothing changed
    put(ha, tmp_path, "radio", 0, auto_restart=False)                                 # live toggle, running
    assert st.cfg["auto_restart"] is False and ha.veto_reason(st) == ledger.STREAM_OFF


# 5. no agent.json
def test_no_policy_delivered_vetoes_every_automatic_path(ha, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "settings", lambda: {"auto_restart": None, "restart_cap_per_hour": 3})
    st = stream(tmp_path, "radio", 0)
    assert agent.veto_reason(st) == ledger.NO_POLICY
    ha.act(st, ALL, NOW)
    assert st.ran == [] and st.killed == []


def test_settings_without_agent_json_has_no_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ROOT", str(tmp_path))
    assert agent.settings()["auto_restart"] is None
    assert ledger.veto(agent.settings(), {}) == ledger.NO_POLICY


# autostart revive at load
def test_autostart_revive_is_held_at_load_under_a_veto_and_intent_is_kept(ha, tmp_path, monkeypatch):
    monkeypatch.setattr(agent.streams_mod.Stream, "start_servers", lambda self: None)
    monkeypatch.setattr(agent.streams_mod.Stream, "adopt", lambda self: None)
    st = put(ha, tmp_path, "office", 0, autostart=True, auto_restart=False)
    deliver_key(st)
    st.streaming = True
    st.takeover, st.server = False, "rtmp://127.0.0.1:1935/live"
    st.persist_desired()
    ha.STREAMS.clear()
    ha.load_streams()
    s2 = ha.STREAMS["office"]
    assert s2.streaming and s2.hold and s2.block_reason == ledger.STREAM_OFF
    assert os.path.exists(s2.p("desired.json"))
    launched = []
    monkeypatch.setattr(ha, "bring_up_and_stream", lambda s, *a: launched.append(s.id))
    s2.bound = True
    ha.supervise_once(NOW)
    assert launched == []


def deliver_key(st):
    from test_stream_session import deliver
    deliver(st, KEY)


# 6. lifting a veto clears only its own hold
def test_lifting_a_veto_clears_only_the_hold_it_caused(ha, tmp_path):
    a = stream(tmp_path, "a", 0, alive=False)
    b = stream(tmp_path, "b", 1, alive=False)
    ha.cfg["auto_restart"] = False
    ha.apply_policy_change(a)
    b.hold, b.block_reason = True, "restart cap reached (3 in the last hour)"
    ha.cfg["auto_restart"] = True
    ha.apply_policy_change(a)
    ha.apply_policy_change(b)
    assert (a.hold, a.block_reason) == (False, "")
    assert b.hold and b.block_reason.startswith("restart cap")


def test_lifting_one_veto_keeps_the_hold_while_another_applies(ha, tmp_path):
    a = stream(tmp_path, "a", 0, alive=False, auto_restart=False)
    ha.cfg["auto_restart"] = False
    ha.apply_policy_change(a)
    ha.cfg["auto_restart"] = True
    ha.apply_policy_change(a)
    assert a.hold and a.block_reason == ledger.STREAM_OFF


def test_a_cap_is_not_a_veto_only_obs_restarts_are_capped(ha, tmp_path):
    st = stream(tmp_path, "radio", 0)
    st.note_auto_restart(NOW - 30), st.note_auto_restart(NOW - 20), st.note_auto_restart(NOW - 10)
    ha.act(st, ALL, NOW)
    assert st.ran == ["start_output", "stop_output", "start_output", "refresh_source"] and st.killed == []
    assert st.block_reason.startswith("restart cap")


def test_snapshot_reports_the_enforced_policy(ha, tmp_path):
    st = stream(tmp_path, "office", 0, auto_restart=False)
    pol = st.snapshot()["policy"]
    assert pol["veto"] == ledger.STREAM_OFF and pol["auto_restart_enforced"] is False
    assert pol["stream_auto_restart"] is False and pol["global_auto_restart"] is True
    assert ha.current_state()["policy"]["auto_restart"] is True


def test_a_cap_hold_survives_a_veto_on_then_off_and_the_ledger_is_unchanged(ha, tmp_path):
    st = stream(tmp_path, "radio", 0, alive=False)
    st.pid = 55                                         # OBS died on its own
    for t in (NOW - 30, NOW - 20, NOW - 10):
        st.note_auto_restart(t)
    ha.supervise_once(NOW)                              # the cap holds it
    assert st.hold and not st.veto_hold and st.block_reason.startswith("restart cap")
    stamps = ledger_of(st)
    ha.cfg["auto_restart"] = False
    ha.apply_policy_change(st)
    ha.supervise_once(NOW + 1)
    assert st.hold and not st.veto_hold and st.policy_fn()["veto"] == ledger.GLOBAL_OFF
    ha.cfg["auto_restart"] = True
    ha.apply_policy_change(st)
    launched = []
    ha.bring_up_and_stream = lambda s, *a: launched.append(s.id)
    ha.supervise_once(NOW + 100)
    assert st.hold and launched == [] and ledger_of(st) == stamps
    assert st.block_reason.startswith("restart cap")    # the cause is shown again, not the lifted veto


def test_a_veto_hold_lifted_is_a_deferred_revive_that_is_not_counted(ha, tmp_path, monkeypatch):
    st = stream(tmp_path, "radio", 0, alive=False)
    st.pid = 55
    ha.cfg["auto_restart"] = False
    ha.supervise_once(NOW)
    assert st.hold and st.veto_hold and ledger_of(st) == []
    ha.cfg["auto_restart"] = True
    ha.apply_policy_change(st)
    launched = []
    monkeypatch.setattr(ha, "bring_up_and_stream", lambda s, *a: launched.append(s.id))
    ha.supervise_once(NOW + 100)
    assert launched == ["radio"] and ledger_of(st) == []   # intended: a postponed revive, not a recovery


def _real_bring_up_and_stream():
    src = open(agent.__file__).read()
    ns = {}
    exec(compile(src[src.index("def bring_up_and_stream"):src.index("def key_check")], "x", "exec"), agent.__dict__, ns)
    return ns["bring_up_and_stream"]


def _queued_launch(ha, st, automatic, toggles):
    import threading
    started = []
    st.start_obs = lambda: started.append("obs")
    st.start_output = lambda: started.append("output")
    run = _real_bring_up_and_stream()
    with agent.BRINGUP:                          # another stream owns the bring-up lock
        t = threading.Thread(target=run, args=(st, automatic))
        t.start()
        for v in toggles:                        # policy changes while it waits
            ha.cfg["auto_restart"] = v
            ha.apply_policy_change(st)
    t.join(5)
    assert not t.is_alive()
    return started


def test_a_veto_cancels_an_automatic_launch_already_waiting_for_the_host_wide_lock(ha, tmp_path):
    st = stream(tmp_path, "radio", 0, alive=False)
    assert _queued_launch(ha, st, True, [False]) == []
    assert st.hold and st.veto_hold and ledger_of(st) == []


def test_off_on_off_while_queued_still_aborts_the_automatic_launch(ha, tmp_path):
    st = stream(tmp_path, "radio", 0, alive=False)
    assert _queued_launch(ha, st, True, [False, True, False]) == []     # the lift must not make it "explicit"


def test_an_explicit_start_is_not_aborted_by_a_veto(ha, tmp_path):
    st = stream(tmp_path, "radio", 0, alive=False)
    started = _queued_launch(ha, st, False, [False])
    assert started and started[0] == "obs"


def test_recover_does_not_start_output_when_a_veto_arrives_during_the_bring_up(ha, tmp_path, monkeypatch):
    st = stream(tmp_path, "radio", 0, alive=True)
    st.ws = object()

    def bring_up(s, automatic=False):            # the page is loading; the operator turns recovery off
        ha.cfg["auto_restart"] = False
        ha.apply_policy_change(s)
    monkeypatch.setattr(ha, "bring_up", bring_up)
    st.alive = lambda: True
    ha._recover_run(st)
    assert "start_output" not in st.ran
