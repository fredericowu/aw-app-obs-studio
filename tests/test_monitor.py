"""The health monitor: ``decide`` with a fake clock (one test per policy row), the
runner against fakes, and the guarantees that it never stops/starts a stream or
reads the vault."""
import json

import pytest

from obs_studio_app import host, monitor, registry, remote_host, secrets_client, settings, status
from obs_studio_app.mcp import tools

CFG = {"monitor_interval_s": 120, "auto_restart": True, "restart_cap_per_hour": 3}
T0 = 100_000.0


def good():
    return {"ok": True, "process": {"ok": True, "uptime_s": 600}, "websocket": {"ok": True},
            "page": {"ok": True, "conn_state": "live", "covered": False, "upstream_ok_total": 40, "last_ok_age_s": 5},
            "audio": {"ok": True}}


def bad(code="cover"):
    v = good()
    v["ok"] = False
    if code == "cover":
        v["page"].update(ok=False, covered=True)
    elif code == "connecting":
        v["page"].update(ok=False, conn_state="connecting", upstream_ok_total=0)
    elif code == "no-access":
        v["page"].update(ok=False, conn_state="no-access", upstream_ok_total=40)
    elif code == "process":
        v["process"].update(ok=False)
    elif code == "scope":
        v["audio"].update(ok=False, blocked_paths=["/live.m3u8"])
    return v


def facts(verify=None, verify2="same", sid="office", **kw):
    f = {"registered": True, "autostart": True, "state": "sending", "intended": True, "restarts_last_hour": 0,
         "auto_restart_blocked": "", "verify": verify, "verify2": verify if verify2 == "same" else verify2}
    f.update(kw)
    return {"host_state": "sending", "agent_version": 4, "shipped_agent_version": 4, "streams": {sid: f}}


def step(f, state=None, now=T0, cfg=CFG):
    return monitor.decide(f, state or {}, now, cfg)


def kinds(actions):
    return [a["type"] for a in actions]


# --------------------------------------------------------------- healthy is quiet
def test_a_healthy_stream_makes_no_action_and_no_alert():
    state, actions = step(facts(good()))
    assert actions == [] and not state["streams"]["office"].get("episode")


def test_a_recovery_is_silent_and_resets_the_ladder():
    state, a1 = step(facts(bad()))
    assert kinds(a1) == ["recover", "alert"]
    state, a2 = step(facts(good()), state, T0 + 130)
    assert a2 == [] and state["streams"]["office"]["episode"] is None and state["streams"]["office"]["reported"] == []


# ------------------------------------------------------ 1. new streams are picked up
def test_a_stream_that_appears_later_is_checked_on_the_next_tick():
    state, _ = step(facts(good()))
    both = facts(good())
    both["streams"]["radio"] = dict(both["streams"]["office"], verify=bad(), verify2=bad())
    state, actions = step(both, state, T0 + 120)
    assert [a for a in actions if a["type"] == "recover"] == [{"type": "recover", "stream": "radio"}]


# ------------------------------------------- 2. auto-restart off: no restart, one alert
def test_auto_restart_off_reports_one_failure_and_never_recovers():
    cfg = dict(CFG, auto_restart=False)
    state, a1 = step(facts(bad()), cfg=cfg)
    assert kinds(a1) == ["alert"] and "NOT restarted" in a1[0]["text"] and "auto-restart is off" in a1[0]["text"]
    state, a2 = step(facts(bad()), state, T0 + 120, cfg)
    assert a2 == []                                              # one alert, not one per tick


def test_the_agent_saying_it_is_blocked_is_respected():
    f = facts(bad(), auto_restart_blocked="restart cap reached (3 in the last hour)")
    _, actions = step(f)
    assert kinds(actions) == ["alert"] and "cap reached" in actions[0]["text"]


# ------------------------------------------------------- 3. an intentional Stop stays stopped
def test_a_stream_the_owner_stopped_is_never_recovered_and_its_ladder_is_forgotten():
    state, a1 = step(facts(bad()))
    assert "recover" in kinds(a1)
    stopped = facts(bad(), intended=False, state="stopped")
    state, a2 = step(stopped, state, T0 + 120)
    assert a2 == [] and state["streams"]["office"] == {"last_checked": T0 + 120, "intent": False}


def test_a_recover_refused_because_the_stream_was_stopped_meanwhile_says_nothing():
    state, _ = step(facts(bad()))
    state, alerts = monitor.after_recover(state, "office", "stream office is not intended to run: not recovering it")
    assert alerts == [] and state["streams"]["office"]["episode"] is None


# ------------------------------------------------------------ 4. cooldown, then one retry
def test_second_attempt_waits_one_interval_then_one_retry_then_failed_and_alert():
    state, a1 = step(facts(bad()))
    assert kinds(a1) == ["recover", "alert"] and "attempt 1 of 2" in a1[1]["text"]
    state, a2 = step(facts(bad()), state, T0 + 60)
    assert a2 == []                                              # inside the cooldown
    state, a3 = step(facts(bad()), state, T0 + 125)
    assert kinds(a3) == ["recover", "alert"] and "attempt 2 of 2" in a3[1]["text"]
    state, a4 = step(facts(bad()), state, T0 + 200)
    assert a4 == []                                              # cooldown again
    state, a5 = step(facts(bad()), state, T0 + 260)
    assert kinds(a5) == ["alert"] and "needs a person" in a5[0]["text"]
    state, a6 = step(facts(bad()), state, T0 + 400)
    assert a6 == []                                              # latched: nothing more, ever, until healthy


# ------------------------------------------- 5. the cap counts what the agent counted
def test_the_cap_counts_watchdog_relaunches_the_agent_already_recorded():
    f = facts(bad(), restarts_last_hour=3)                       # 3 automatic restarts by the watchdog
    state, actions = step(f)
    assert "recover" not in kinds(actions) and "cap reached" in actions[0]["text"]


# ---------------------------------------------- 6. content checks while OBS is sending
def test_fresh_add_cover_screen_is_detected_while_the_websocket_is_ok():
    v = bad("cover")
    assert v["websocket"]["ok"] is True
    assert monitor.assess(v, {}, 120)["code"] == "cover"
    _, actions = step(facts(v))
    assert "recover" in kinds(actions) and "cover screen" in actions[1]["text"]


def test_empty_connecting_scene_is_detected_while_obs_is_sending():
    f = monitor.assess(bad("connecting"), {}, 120)
    assert f["kind"] == "restartable" and f["code"] == "conn_state"


def test_a_zero_upstream_page_is_restartable_but_a_fresh_start_gets_a_grace():
    v = good()
    v["page"].update(upstream_ok_total=0, ok=False)
    assert monitor.assess(v, {}, 120)["code"] == "no_upstream"
    v["process"]["uptime_s"] = 30
    assert monitor.assess(v, {}, 120)["kind"] == "starting"


def test_stale_fetch_counts_only_for_a_page_that_has_shown_it_polls():
    v = good()
    v["page"].update(last_ok_age_s=900, upstream_ok_total=40)
    assert monitor.assess(v, {}, 120)["kind"] == "healthy"       # a page that never polled again: not stale
    ss = {}
    monitor.assess(dict(v, page=dict(v["page"], upstream_ok_total=30, last_ok_age_s=2)), ss, 120)
    monitor.assess(dict(v, page=dict(v["page"], upstream_ok_total=35, last_ok_age_s=2)), ss, 120)
    assert ss["polls_seen"] is True
    assert monitor.assess(v, ss, 120)["code"] == "stale_fetch"


def test_a_failure_must_be_confirmed_by_a_second_verify():
    state, actions = step(facts(bad(), verify2=good()))
    assert actions == []                                         # it flapped: no restart
    _, actions = step(facts(bad(), verify2=bad()))
    assert "recover" in kinds(actions)


# ------------------------------------------------------ not restartable: reported once
@pytest.mark.parametrize("kw,needle", [
    ({"verify": bad("scope")}, "refused"),
    ({"verify": good(), "state": "setup_error", "error": "no stream key delivered"}, "setup error"),
])
def test_unrestartable_failures_are_reported_once_and_never_restarted(kw, needle):
    f = facts(kw.pop("verify"), **kw)
    state, a1 = step(f)
    assert kinds(a1) == ["alert"] and needle in a1[0]["text"]
    _, a2 = step(f, state, T0 + 120)
    assert a2 == []


def test_old_agent_and_host_offline_are_reported_once_and_nothing_is_restarted():
    f = facts(bad())
    f["agent_version"] = 3
    state, a1 = step(f)
    assert kinds(a1) == ["alert"] and "agent out of date" in a1[0]["text"]
    off = {"host_state": "host_offline", "host_error": "down", "streams": {}}
    state, a2 = step(off)
    assert kinds(a2) == ["alert"] and step(off, state, T0 + 120)[1] == []
    state, back = step(facts(good()), state, T0 + 240)
    assert back == [] and "host:host_offline" not in state.get("reported", [])    # back: forgotten silently


def test_recover_failure_is_reported_once_and_latches_the_ladder():
    state, _ = step(facts(bad()))
    state, alerts = monitor.after_recover(state, "office", "agent out of date: it has no /recover")
    assert len(alerts) == 1 and state["streams"]["office"]["episode"]["failed"] is True
    assert monitor.after_recover(state, "office", "agent out of date: it has no /recover")[1] == []


def test_removed_and_unregistered_streams_are_forgotten_not_touched():
    state, _ = step(facts(bad()))
    state, actions = step({"host_state": "stopped", "agent_version": 4, "shipped_agent_version": 4, "streams": {}}, state, T0 + 120)
    assert actions == [] and state["streams"] == {}


# ------------------------------------------------------------- runner, with fakes
@pytest.fixture
def runner(monkeypatch, tmp_path):
    calls = {"recover": [], "stop": [], "start": [], "alerts": [], "settings": [], "vault": [], "mac_policy": None}
    registry.Registry().add({"id": "office", "page_url": "https://h.test/o", "stream_key_secret": "yt_o", "autostart": True}, 4)
    registry.Registry().add({"id": "radio", "page_url": "https://h.test/r", "stream_key_secret": "yt_r"}, 4)
    host_streams = {"office": {"state": "sending", "intended": True, "restarts_last_hour": 0, "auto_restart_blocked": ""},
                    "radio": {"state": "sending", "intended": True, "restarts_last_hour": 0, "auto_restart_blocked": ""}}
    monkeypatch.setattr(status, "obs_status", lambda cfg, host_override=None: {
        "state": "sending", "agent_version": 4, "agent_policy": calls["mac_policy"],
        "agent_streams": {k: dict(v, slot=0) for k, v in host_streams.items()}})
    monkeypatch.setattr(host, "shipped_agent_version", lambda: 4)
    verdicts = {"office": bad(), "radio": good()}
    monkeypatch.setattr(host, "stream_verify", lambda sid, o=None: verdicts[sid])
    monkeypatch.setattr(host, "stream_recover", lambda sid, o=None: calls["recover"].append(sid) or {"ok": True})
    monkeypatch.setattr(host, "stream_stop", lambda *a, **k: calls["stop"].append(a))
    monkeypatch.setattr(host, "stream_start", lambda *a, **k: calls["start"].append(a))
    def pushed(a, cap, *k, **kw):
        calls["settings"].append((a, cap))
        calls["mac_policy"] = {"auto_restart": a, "restart_cap_per_hour": cap}
    monkeypatch.setattr(host, "agent_settings", pushed)
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda *a, **k: calls["vault"].append(a) or "k")
    monkeypatch.setattr(monitor, "send_telegram", lambda text: calls["alerts"].append(text) or True)
    calls["host_streams"], calls["verdicts"] = host_streams, verdicts
    return calls


def test_run_once_recovers_only_the_unhealthy_stream_and_never_stops_starts_or_reads_the_vault(runner):
    monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert runner["recover"] == ["office"]
    assert runner["stop"] == [] and runner["start"] == [] and runner["vault"] == []
    assert len(runner["alerts"]) == 1 and "office" in runner["alerts"][0] and "radio" not in runner["alerts"][0]
    assert runner["settings"] == [(True, 3)]                                # the restart policy is pushed to the Mac
    assert json.loads(open(monitor.state_path()).read())["streams"]["radio"].get("episode") is None


def test_run_once_pushes_auto_restart_false_to_the_agent_end_to_end(runner):
    monitor.run_once({"remote_host_id": "h1", "auto_restart": False}, now=T0, sleep=lambda s: None)
    assert runner["settings"] == [(False, 3)]
    assert runner["recover"] == [] and "auto-restart is off" in runner["alerts"][0]
    runner["settings"].clear()
    monitor.run_once({"remote_host_id": "h1", "auto_restart": False}, now=T0 + 120, sleep=lambda s: None)
    assert runner["settings"] == [] and len(runner["alerts"]) == 1         # unchanged policy is not re-pushed; no repeat alert


def test_a_recover_refused_by_the_agent_is_alerted_once(runner, monkeypatch):
    def refuse(sid, o=None):
        raise host.AgentOutOfDate("agent out of date: it has no /recover")
    monkeypatch.setattr(host, "stream_recover", refuse)
    monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert any("refused or failed" in a for a in runner["alerts"]) and runner["stop"] == []   # no stop/start fallback


def test_monitor_status_tool_is_read_only(runner):
    monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})
    out = json.loads(tools.HANDLERS["obs_monitor_status"]({}))
    assert out["interval_s"] == 120 and out["auto_restart"] is True and out["streams"]["office"]["episode"]["attempts"] == 1
    assert runner["recover"] == ["office"]                                  # reading it did not run another recover


def test_agent_recover_404_means_out_of_date_with_no_stop_start_fallback(monkeypatch):
    monkeypatch.setattr(host, "agent_call", lambda *a, **k: (_ for _ in ()).throw(host.AgentError("not found")))
    with pytest.raises(host.AgentOutOfDate, match="agent out of date"):
        host.stream_recover("office")


def test_manifest_declares_the_monitor_settings_and_tool():
    m = json.loads(open("aw-app.json").read())
    props = m["config_schema"]["properties"]
    assert props["monitor_interval_s"]["default"] == 120 and props["auto_restart"]["default"] is True
    assert props["restart_cap_per_hour"]["default"] == 3
    assert "obs_monitor_status" in m["contributes"]["mcp"]["provides"]


def test_a_relaunched_process_in_the_second_sample_is_not_a_confirmation():
    young = good()
    young["process"]["uptime_s"] = 8
    _, actions = step(facts(bad("process"), verify2=young))
    assert "recover" not in kinds(actions)


def test_stale_fetch_uses_the_saved_polling_history_when_gathering(monkeypatch):
    stale = good()
    stale["page"]["last_ok_age_s"] = 500
    stale["page"]["upstream_ok_total"] = 40
    monkeypatch.setattr(host, "stream_verify", lambda sid: stale)
    monkeypatch.setattr(host, "shipped_agent_version", lambda: 4)
    monkeypatch.setattr(status, "obs_status", lambda c: {"state": "sending"})
    monkeypatch.setattr(status, "with_streams", lambda st, reg: {
        "state": "sending", "agent_version": 4, "streams": {"office": {"registered": True, "state": "sending", "intended": True}}})
    monkeypatch.setattr(registry.Registry, "list", lambda self: {"office": {}})
    state = {"streams": {"office": {"polls_seen": True, "last_ok_total": 40}}}
    got = monitor.gather(CFG, {}, sleep=lambda s: None, state=state)
    assert got["streams"]["office"]["verify2"] is stale
    assert "verify2" not in monitor.gather(CFG, {}, sleep=lambda s: None, state={})["streams"]["office"]


def test_a_v3_snapshot_without_intended_falls_back_to_streaming(monkeypatch):
    monkeypatch.setattr(host, "stream_verify", lambda sid: good())
    monkeypatch.setattr(host, "shipped_agent_version", lambda: 4)
    monkeypatch.setattr(status, "obs_status", lambda c: {"state": "sending"})
    monkeypatch.setattr(status, "with_streams", lambda st, reg: {
        "state": "sending", "agent_version": 3, "streams": {"office": {"registered": True, "state": "sending", "streaming": True, "intended": None}}})
    monkeypatch.setattr(registry.Registry, "list", lambda self: {"office": {}})
    assert monitor.gather(CFG, {}, sleep=lambda s: None)["streams"]["office"]["intended"] is True


@pytest.mark.parametrize("body,sent", [({"ok": True, "sent": 2, "failed": 0}, True), ({"ok": True, "sent": 1, "failed": 1}, False)])
def test_telegram_partial_delivery_counts_as_a_failed_alert(monkeypatch, body, sent):
    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(body).encode()
    monkeypatch.setattr(monitor.urllib.request, "urlopen", lambda req, timeout=0: R())
    assert monitor.send_telegram("x") is sent


def test_no_access_is_reported_once_and_never_restarted():
    f = facts(bad("no-access"), verify2=bad("no-access"))
    assert monitor.assess(bad("no-access"), {}, 120)["code"] == "no_access"
    state, a1 = step(f)
    assert kinds(a1) == ["alert"] and "role in The AW Office" in a1[0]["text"]
    state, a2 = step(f, state, T0 + 120)
    assert a2 == []


# ------------------------------------------- PR #15 review threads (scope / v3 / host key / refusal)
def test_a_historical_403_does_not_mask_a_later_websocket_stall():
    v = bad()
    v["websocket"] = {"ok": False, "error": "bytes flat"}
    v["page"]["last_error"] = "upstream 403 GET /live.m3u8"    # stale text: the relay keeps it after traffic recovers
    assert monitor.assess(v, {}, 120)["kind"] == "restartable"


def test_a_current_page_asset_403_is_unrestartable_even_when_last_error_was_overwritten():
    v = bad("cover")
    v["page"].update(blocked_paths=["/layout.js"], last_error="upstream 500 GET /api/x")
    got = monitor.assess(v, {}, 120)
    assert got["kind"] == "unrestartable" and "/layout.js" in got["reason"]
    v["page"].update(blocked_paths=[], rejected_paths=["/api/world"])
    assert monitor.assess(v, {}, 120)["code"] == "scope"


def test_a_real_v3_snapshot_is_alerted_as_out_of_date_not_read_as_a_deliberate_stop(runner):
    """v3 agents report ``streaming`` and no ``intended``: through the real gather path."""
    runner["host_streams"]["office"] = {"state": "sending", "streaming": True}
    status_fn = status.obs_status
    status.obs_status = lambda cfg, host_override=None: {
        "state": "sending", "agent_version": 3, "agent_streams": {k: dict(v, slot=0) for k, v in runner["host_streams"].items()}}
    try:
        state = monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    finally:
        status.obs_status = status_fn
    assert any("agent out of date" in a and "office" in a for a in runner["alerts"])
    assert state["streams"]["office"]["intent"] is True and runner["recover"] == []


def test_the_policy_is_compared_with_what_the_mac_reports_not_with_a_cache(runner):
    runner["alerts"].clear()
    monitor.run_once({"remote_host_id": "mac-a", "auto_restart": False}, now=T0, sleep=lambda s: None)
    monitor.run_once({"remote_host_id": "mac-a", "auto_restart": False}, now=T0 + 120, sleep=lambda s: None)
    assert runner["settings"] == [(False, 3)]                   # the Mac now reports it: no re-push
    runner["mac_policy"] = None                                 # another Mac, or agent.json lost
    monitor.run_once({"remote_host_id": "mac-b", "auto_restart": False}, now=T0 + 240, sleep=lambda s: None)
    assert runner["settings"] == [(False, 3), (False, 3)]


def test_a_stop_during_the_recover_sends_no_restart_notice_at_all(runner, monkeypatch):
    def stopped(sid, o=None):
        raise host.AgentError("stream office is not intended to run: not recovering it")
    monkeypatch.setattr(host, "stream_recover", stopped)
    state = monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert runner["alerts"] == [] and state["streams"]["office"].get("episode") is None


def test_a_refused_recover_sends_the_failure_but_not_the_restarting_notice(runner, monkeypatch):
    def refuse(sid, o=None):
        raise host.AgentError("not restarting stream office: restart cap reached (3 in the last hour)")
    monkeypatch.setattr(host, "stream_recover", refuse)
    monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert len(runner["alerts"]) == 1 and "refused or failed" in runner["alerts"][0]
    assert not any("restarting it" in a for a in runner["alerts"])


def test_an_accepted_recover_still_sends_the_restarting_notice(runner):
    monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert runner["recover"] == ["office"] and "restarting it" in runner["alerts"][0]


# ------------------------------------------------------- per-stream monitor opt-out
def test_decide_ignores_a_stream_with_monitor_off_however_broken_it_is():
    f = facts(bad(), monitor=False)
    state, actions = step(f)
    assert actions == [] and state["streams"]["office"] == {"last_checked": T0, "monitor": False}
    state, actions = step(facts(bad("process"), monitor=False), state, T0 + 120)
    assert actions == []


def test_monitor_defaults_on_when_the_facts_do_not_say():
    assert "recover" in kinds(step(facts(bad()))[1])
    assert "recover" in kinds(step(facts(bad(), monitor=True))[1])


def test_run_once_never_verifies_alerts_or_recovers_a_monitor_off_stream_but_still_watches_the_rest(runner, monkeypatch):
    registry.Registry().update("office", {"monitor": False})
    verified = []
    monkeypatch.setattr(host, "stream_verify", lambda sid, o=None: verified.append(sid) or runner["verdicts"][sid])
    runner["verdicts"]["radio"] = bad("process")                 # radio breaks, office is broken too but opted out
    state = monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert "office" not in verified and set(verified) == {"radio"}
    assert runner["recover"] == ["radio"] and all("office" not in a for a in runner["alerts"])
    assert state["streams"]["office"]["monitor"] is False


def test_the_registry_defaults_monitor_on_and_takes_it_live(tmp_path):
    reg = registry.Registry(str(tmp_path))
    assert reg.add({"id": "office", "page_url": "https://h.test/o"}, 2)["monitor"] is True
    old, new = reg.update("office", {"monitor": False})
    assert old["monitor"] is True and new["monitor"] is False and reg.get("office")["monitor"] is False
    assert reg.update("office", {"monitor": None})[1]["monitor"] is True      # cleared: back to the default
    with pytest.raises(registry.RegistryError, match="monitor must be true or false"):
        reg.update("office", {"monitor": "false"})                            # a string must not read as "on"


def test_obs_stream_update_pushes_monitor_to_the_mac_and_rolls_back_a_refusal(runner, monkeypatch):
    calls = []

    def fake(path, body=None, o=None, method=None):
        calls.append((method, path, body))
        return {"agent_version": 5} if path == "/state" else {"stream": {}}
    monkeypatch.setattr(host, "agent_call", fake)
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})
    out = json.loads(tools.HANDLERS["obs_stream_update"]({"stream": "office", "monitor": False}))
    assert out["stream"]["monitor"] is False
    assert [c for c in calls if c[0] == "PUT"][-1][2]["monitor"] is False


def test_an_agent_older_than_v5_gets_no_stream_mutation_for_monitor_false(runner, monkeypatch):
    calls = []

    def v4(path, body=None, o=None, method=None):
        calls.append((method, path))
        return {"agent_version": 4}
    monkeypatch.setattr(host, "agent_call", v4)
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})
    with pytest.raises(host.AgentOutOfDate, match="monitor=false"):
        tools.HANDLERS["obs_stream_update"]({"stream": "radio", "monitor": False, "page_url": "https://h.test/r2"})
    assert not [c for c in calls if c[0] == "PUT"]                                # nothing created or changed on the Mac
    assert registry.Registry().get("radio")["monitor"] is True and registry.Registry().get("radio")["page_url"] == "https://h.test/r"
    monkeypatch.setattr(tools, "_config_resolver", lambda: {"remote_host_id": "h1", "max_streams": 3})
    with pytest.raises(host.AgentOutOfDate):
        tools.HANDLERS["obs_stream_add"]({"id": "third", "page_url": "https://h.test/t", "monitor": False})
    assert not [c for c in calls if c[0] == "PUT"] and "third" not in registry.Registry().list()


def test_status_shows_the_monitor_flag_per_stream():
    reg = {"office": {"slot": 0, "monitor": False}, "radio": {"slot": 1}}
    out = status.with_streams({"state": "sending", "agent_streams": {"office": {"state": "sending"}, "radio": {"state": "sending"}}}, reg)
    assert out["streams"]["office"]["monitor"] is False and out["streams"]["radio"]["monitor"] is True


def test_a_recover_re_ensures_the_youtube_broadcast_only_with_credentials(runner, monkeypatch):
    from obs_studio_app import youtube_api
    ensured = []
    monkeypatch.setattr(youtube_api, "ensure_in_background", lambda sid: ensured.append(sid))
    monkeypatch.setattr(youtube_api, "credentials_configured", lambda *a, **k: False)
    monitor.run_once({"remote_host_id": "h1"}, now=T0, sleep=lambda s: None)
    assert runner["recover"] == ["office"] and ensured == []
    runner["recover"].clear()
    monkeypatch.setattr(youtube_api, "credentials_configured", lambda *a, **k: True)
    monitor.run_once({"remote_host_id": "h1"}, now=T0 + 600, sleep=lambda s: None)
    assert ensured == runner["recover"] and ensured
