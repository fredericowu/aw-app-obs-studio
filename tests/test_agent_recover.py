"""Mac agent, slice 2: the persisted restart ledger, the auto-restart gate on every
automatic path (watchdog RESTART_OBS, supervisor relaunch, /recover), and /recover."""
import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import ledger  # noqa: E402
import watchdog  # noqa: E402

from test_stream_session import KEY, OTHER_KEY, mk  # noqa: E402

NOW = 10_000.0


@pytest.fixture
def ha(tmp_path, monkeypatch):
    cfg = {"max_streams": 4, "auto_restart": True, "restart_cap_per_hour": 3}
    monkeypatch.setattr(agent, "ROOT", str(tmp_path))
    monkeypatch.setattr(agent, "STREAMS", {})
    monkeypatch.setattr(agent, "settings", lambda: cfg)
    monkeypatch.setattr(agent, "log", lambda *_: None)
    monkeypatch.setattr(agent.time, "sleep", lambda *_: None)
    monkeypatch.setattr(agent.os, "access", lambda *a: True)
    monkeypatch.setattr(agent, "cfg", cfg, raising=False)
    return agent


def stream(tmp_path, sid, slot, alive=True, streaming=True, monkeypatch=None):
    st = mk(tmp_path, sid, slot)
    os.makedirs(st.dir, exist_ok=True)
    st.bound = True
    st.streaming, st.desired = streaming, "streaming" if streaming else "stopped"
    agent.STREAMS[sid] = st
    killed = []
    st.stop_obs = lambda *a: (killed.append(sid), setattr(st, "pid", 0))
    st.alive = lambda: alive and not killed
    st.pid = 77 if alive else 0
    st.kills = killed
    return st


# ----------------------------------------------------------------- ledger
def test_ledger_is_a_rolling_hour_and_survives_a_restart(tmp_path):
    path = str(tmp_path / "restarts.json")
    stamps = []
    for t in (100, 200, 300):
        stamps = ledger.add(stamps, t)
    ledger.save(path, stamps)
    assert ledger.count(ledger.load(path), 400) == 3
    assert ledger.count(ledger.load(path), 100 + 3600) == 2          # the oldest left the window
    assert ledger.allowed(stamps, 400, True, 3) == (False, "restart cap reached (3 in the last hour)")
    assert ledger.allowed(stamps, 400, False, 3)[1] == "auto-restart is off"
    assert ledger.allowed(stamps, 100 + 3600, True, 3)[0] is True
    assert ledger.load(str(tmp_path / "missing.json")) == []


# ------------------------------------------------- the gate on every automatic path
def test_watchdog_restart_obs_is_counted_and_capped_and_other_streams_are_untouched(ha, tmp_path):
    a, b = stream(tmp_path, "office", 0), stream(tmp_path, "radio", 1)
    for i in range(3):
        a.kills.clear()
        agent.act(a, [watchdog.RESTART_OBS], NOW + i)
        assert a.kills == ["office"]
    a.kills.clear()
    agent.act(a, [watchdog.RESTART_OBS], NOW + 4)                    # the 4th in the hour does not happen
    assert a.kills == [] and "cap" in a.block_reason
    assert ledger.count(a.restart_stamps(), NOW + 5) == 3
    assert b.kills == [] and b.restart_stamps() == [] and b.block_reason == ""
    assert mk(tmp_path, "office", 0).restart_stamps() == a.restart_stamps()   # persisted


def test_auto_restart_off_blocks_the_watchdog_and_the_supervisor(ha, tmp_path):
    ha.cfg["auto_restart"] = False
    a = stream(tmp_path, "office", 0)
    agent.act(a, [watchdog.RESTART_OBS], NOW)
    assert a.kills == [] and a.block_reason == "auto-restart is off" and a.restart_stamps() == []
    d = stream(tmp_path, "radio", 1, alive=False)
    d.pid = 55                                                      # OBS died on its own
    launched = []
    agent.bring_up_and_stream = lambda s, *a: launched.append(s.id)
    agent.supervise_once(NOW)
    assert launched == [] and d.hold and d.block_reason == "auto-restart is off"


def test_a_hand_killed_obs_is_not_relaunched_once_the_cap_is_spent(ha, tmp_path, monkeypatch):
    a = stream(tmp_path, "office", 0, alive=False)
    a.pid = 55
    for t in (NOW - 30, NOW - 20, NOW - 10):
        a.note_auto_restart(t)
    launched = []
    monkeypatch.setattr(agent, "bring_up_and_stream", lambda s, *a: launched.append(s.id))
    agent.supervise_once(NOW)
    assert launched == [] and a.hold and "cap" in a.block_reason
    agent.supervise_once(NOW + 100)                                  # still not, on later passes
    assert launched == []


def test_a_dead_obs_within_the_cap_is_relaunched_and_counted(ha, tmp_path, monkeypatch):
    a = stream(tmp_path, "office", 0, alive=False)
    a.pid = 55
    launched = []
    monkeypatch.setattr(agent, "bring_up_and_stream", lambda s, *a: launched.append(s.id))
    monkeypatch.setattr(agent.threading, "Thread", lambda target, args=(), daemon=True: type(
        "T", (), {"start": lambda self: target(*args)})())
    agent.supervise_once(NOW)            # the death is noticed and counted; the 2 s backoff holds the relaunch
    assert launched == []
    agent.supervise_once(NOW + 5)
    assert launched == ["office"] and ledger.count(a.restart_stamps(), NOW + 6) == 1


# ------------------------------------------------------------------ /recover
def test_recover_refuses_a_stream_that_is_not_intended_to_run(ha, tmp_path):
    a = stream(tmp_path, "office", 0, streaming=False)
    with pytest.raises(ValueError, match="not intended to run"):
        agent.recover_stream(a)
    assert a.kills == [] and a.restart_stamps() == []


def test_recover_refuses_at_the_cap_and_when_auto_restart_is_off(ha, tmp_path):
    a = stream(tmp_path, "office", 0)
    ha.cfg["auto_restart"] = False
    with pytest.raises(ValueError, match="auto-restart is off"):
        agent.recover_stream(a)
    ha.cfg["auto_restart"] = True
    for t in (agent.time.time() - 3, agent.time.time() - 2, agent.time.time() - 1):
        a.note_auto_restart(t)
    with pytest.raises(ValueError, match="cap reached"):
        agent.recover_stream(a)
    assert a.kills == []


def test_recover_restarts_only_that_stream_and_keeps_the_stream_intent(ha, tmp_path, monkeypatch):
    a, b = stream(tmp_path, "office", 0), stream(tmp_path, "radio", 1)
    a.takeover, a.server = True, "rtmps://x/live"
    a.persist_desired()
    desired_before = (pathlib.Path(a.dir) / "desired.json").read_text()
    steps = []
    monkeypatch.setattr(agent, "bring_up", lambda s, *a: steps.append(("bring_up", s.id)))
    monkeypatch.setattr(a, "start_output", lambda: steps.append(("start_output", "office")))
    a.ws = object()
    monkeypatch.setattr(agent.threading, "Thread", lambda target, args=(), daemon=True: type(
        "T", (), {"start": lambda self: target(*args)})())
    monkeypatch.setattr(a, "alive", lambda: True)
    agent.recover_stream(a)
    assert a.kills == ["office"] and steps == [("bring_up", "office"), ("start_output", "office")]
    assert a.streaming and a.takeover and a.desired == "streaming" and a.hold is False
    assert (pathlib.Path(a.dir) / "desired.json").read_text() == desired_before
    assert ledger.count(a.restart_stamps(), agent.time.time()) == 1
    assert b.kills == [] and b.restart_stamps() == []


def test_a_stop_during_a_recover_wins(ha, tmp_path, monkeypatch):
    a = stream(tmp_path, "office", 0)

    def bring_up(s, automatic=False):
        s.streaming, s.desired = False, "stopped"                    # the owner pressed Stop meanwhile
    monkeypatch.setattr(agent, "bring_up", bring_up)
    started = []
    monkeypatch.setattr(a, "start_output", lambda: started.append(1))
    monkeypatch.setattr(agent.threading, "Thread", lambda target, args=(), daemon=True: type(
        "T", (), {"start": lambda self: target(*args)})())
    agent.recover_stream(a)
    assert started == [] and a.kills == ["office", "office"]         # killed again, never restarted the output


# ------------------------------------------------------------- settings route
def test_settings_accept_auto_restart_false_and_the_cap(ha, tmp_path, monkeypatch):
    saved = {}
    monkeypatch.setattr(agent, "atomic_json", lambda path, cfg: saved.update(cfg))
    replies = []
    ctl = agent.Control.__new__(agent.Control)
    ctl._reply = lambda code, obj: replies.append((code, obj))
    ctl._host("POST", "/settings", {"auto_restart": False, "restart_cap_per_hour": 5})
    assert replies[-1] == (200, {"ok": True, "max_streams": 4, "auto_restart": False, "restart_cap_per_hour": 5})
    assert saved["auto_restart"] is False
    for bad in ({"auto_restart": "no"}, {"restart_cap_per_hour": -1}, {"restart_cap_per_hour": True}, {}):
        with pytest.raises(ValueError):
            ctl._host("POST", "/settings", bad)


def test_snapshot_exposes_intent_restarts_and_the_block(ha, tmp_path):
    a = stream(tmp_path, "office", 0)
    a.note_auto_restart(agent.time.time() - 5)
    a.block_reason = "restart cap reached (3 in the last hour)"
    snap = a.snapshot()
    assert snap["intended"] is True and snap["restarts_last_hour"] == 1
    assert snap["auto_restart_blocked"].startswith("restart cap")
    assert stream(tmp_path, "radio", 1, streaming=False).snapshot()["intended"] is False


def test_an_autostart_stream_resumes_after_a_mac_restart_but_others_do_not(tmp_path):
    st = mk(tmp_path, "office", 0, autostart=True)
    os.makedirs(os.path.join(st.dir, "secrets"), mode=0o700, exist_ok=True)
    (pathlib.Path(st.dir) / "secrets" / "session.json").write_text(json.dumps({"server": "rtmp://127.0.0.1/x", "key": KEY}))
    (pathlib.Path(st.dir) / "desired.json").write_text(json.dumps({"streaming": True, "takeover": False, "server": "rtmp://127.0.0.1/x"}))
    st.alive = lambda: False
    assert st.resume_if_streaming() is True and st.desired == "streaming"
    other = mk(tmp_path, "office", 0)
    other.alive = lambda: False
    assert other.resume_if_streaming() is False


def test_load_streams_restores_autostart_intent_when_there_is_no_obs_to_adopt(ha, tmp_path, monkeypatch):
    st = mk(tmp_path, "office", 0, autostart=True)
    os.makedirs(os.path.join(st.dir, "secrets"), mode=0o700, exist_ok=True)
    (pathlib.Path(st.dir) / "secrets" / "session.json").write_text(json.dumps({"server": "rtmp://127.0.0.1/x", "key": KEY}))
    (pathlib.Path(st.dir) / "desired.json").write_text(json.dumps({"streaming": True, "server": "rtmp://127.0.0.1/x"}))
    st.alive, st.adopt, st.start_servers = (lambda: False), (lambda: False), (lambda: None)
    monkeypatch.setattr(agent, "new_stream", lambda cfg: st)
    os.makedirs(os.path.join(agent.ROOT, "streams", "office"), exist_ok=True)
    (pathlib.Path(agent.ROOT) / "streams" / "office" / "stream.json").write_text(json.dumps({"id": "office"}))
    agent.STREAMS.clear()
    agent.load_streams()
    assert agent.STREAMS["office"].streaming is True


def test_a_second_recover_is_refused_while_the_first_worker_is_queued(ha, tmp_path, monkeypatch):
    a = stream(tmp_path, "office", 0)
    queued = []
    monkeypatch.setattr(agent.threading, "Thread", lambda target, args=(), daemon=True: type(
        "T", (), {"start": lambda self: queued.append(1)})())
    agent.recover_stream(a)
    with pytest.raises(ValueError, match="already being recovered"):
        agent.recover_stream(a)
    assert len(queued) == 1 and a.restart_stamps().__len__() == 1


# ----------------------------------------------- per-stream monitor opt-out on the Mac
def test_monitor_off_blocks_every_automatic_restart_of_that_stream_only(ha, tmp_path, monkeypatch):
    a, b = stream(tmp_path, "office", 0), stream(tmp_path, "radio", 1)
    a.cfg["monitor"] = False
    agent.act(a, [watchdog.RESTART_OBS], NOW)                        # watchdog
    assert a.kills == [] and a.block_reason == "monitor is off for this stream" and a.restart_stamps() == []
    with pytest.raises(ValueError, match="monitor is off"):          # the monitor's /recover
        agent.recover_stream(a)
    d = stream(tmp_path, "gone", 2, alive=False)
    d.pid, d.cfg["monitor"] = 55, False
    launched = []
    monkeypatch.setattr(agent, "bring_up_and_stream", lambda s, *a: launched.append(s.id))
    agent.supervise_once(NOW)                                        # supervisor relaunch of a dead OBS
    assert launched == [] and d.hold
    agent.act(b, [watchdog.RESTART_OBS], NOW)                        # radio keeps the normal policy
    assert b.kills == ["radio"] and ledger.count(b.restart_stamps(), NOW + 1) == 1


def test_monitor_turned_off_and_on_again_takes_effect_on_a_running_stream_without_a_stop(ha, tmp_path):
    st = stream(tmp_path, "office", 0)
    body = {"id": "office", "page_url": "https://h.test/o", "audio": "page", "slot": 0}
    st.cfg = agent.validate_cfg(body)
    del st.cfg["monitor"]                                            # a stream.json written by a v4 agent
    assert agent.add_stream(body) is st and st.cfg.get("monitor", True) is True     # no-op, not "is running"
    assert agent.add_stream({**body, "monitor": False}) is st and st.cfg["monitor"] is False
    assert json.load(open(os.path.join(st.dir, "stream.json")))["monitor"] is False   # persisted: survives an agent restart
    assert not agent.auto_restart_gate(st, NOW)[0]
    assert agent.add_stream({**body, "monitor": True}) is st and agent.auto_restart_gate(st, NOW)[0]
    with pytest.raises(ValueError, match="is running"):              # any other change still needs a stop
        agent.add_stream({**body, "monitor": True, "audio": "off"})


def test_validate_cfg_defaults_monitor_on_and_refuses_a_non_boolean():
    base = {"id": "office", "page_url": "https://h.test/o", "slot": 0}
    assert agent.validate_cfg(base)["monitor"] is True
    assert agent.validate_cfg({**base, "monitor": False})["monitor"] is False
    with pytest.raises(ValueError, match="monitor must be true or false"):
        agent.validate_cfg({**base, "monitor": "false"})


def test_the_snapshot_reports_the_monitor_flag(ha, tmp_path):
    st = stream(tmp_path, "office", 0)
    assert st.snapshot()["monitor"] is True
    st.cfg["monitor"] = False
    assert st.snapshot()["monitor"] is False


# --------------------------------------------- review 1 of PR #17: toggling monitor live
def _dead_with_pid(ha, tmp_path, monkeypatch):
    a = stream(tmp_path, "office", 0, alive=False)
    a.pid = 55
    a.cfg = agent.validate_cfg({"id": "office", "page_url": "https://h.test/o", "slot": 0})
    launched = []
    monkeypatch.setattr(agent, "bring_up_and_stream", lambda s, *a: launched.append(s.id))
    monkeypatch.setattr(agent.threading, "Thread", lambda target, args=(), daemon=True: type(
        "T", (), {"start": lambda self: target(*args)})())
    return a, launched


def test_disabling_monitor_during_restart_backoff_cancels_the_pending_relaunch(ha, tmp_path, monkeypatch):
    a, launched = _dead_with_pid(ha, tmp_path, monkeypatch)
    agent.supervise_once(NOW)                         # the death is counted and a relaunch authorised (2 s backoff)
    assert launched == [] and not a.hold
    body = {k: v for k, v in a.cfg.items()}
    agent.add_stream({**body, "monitor": False})
    agent.supervise_once(NOW + 3)
    assert launched == []


def test_reenabling_monitor_clears_only_the_hold_the_opt_out_caused(ha, tmp_path, monkeypatch):
    a, launched = _dead_with_pid(ha, tmp_path, monkeypatch)
    a.cfg["monitor"] = False
    agent.supervise_once(NOW)                         # dies with monitor off: refused and held
    assert a.hold and a.block_reason == agent.MONITOR_OFF
    body = {k: v for k, v in a.cfg.items()}
    agent.add_stream({**body, "monitor": True})
    assert not a.hold and a.block_reason == ""
    agent.supervise_once(NOW + 5)
    assert launched == ["office"]
    other = stream(tmp_path, "radio", 1, alive=False)
    other.cfg = agent.validate_cfg({"id": "radio", "page_url": "https://h.test/r", "slot": 1, "monitor": False})
    other.hold, other.block_reason = True, "restart cap reached (3 in the last hour)"   # unrelated hold
    agent.add_stream({**other.cfg, "monitor": True})
    assert other.hold and "cap" in other.block_reason


def test_a_failed_monitor_save_changes_nothing_live_and_a_retry_still_persists(ha, tmp_path, monkeypatch):
    st = stream(tmp_path, "office", 0)
    st.cfg = agent.validate_cfg({"id": "office", "page_url": "https://h.test/o", "slot": 0})
    body = dict(st.cfg)
    real = agent.save_stream
    monkeypatch.setattr(agent, "save_stream", lambda cfg: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        agent.add_stream({**body, "monitor": False})
    assert st.cfg["monitor"] is True and agent.auto_restart_gate(st, NOW)[0]
    monkeypatch.setattr(agent, "save_stream", real)
    agent.add_stream({**body, "monitor": False})
    assert json.load(open(os.path.join(st.dir, "stream.json")))["monitor"] is False
