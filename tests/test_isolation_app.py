"""Slice B: per-stream auto_restart on the app side (registry, host, status, monitor, tools)
and one in-process contract test wiring the app to the REAL agent module over HTTP."""
import json
import pathlib
import sys
import threading
from http.server import ThreadingHTTPServer
from urllib import request as urlrequest

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import ledger  # noqa: E402

from obs_studio_app import host, monitor, needs_action, registry, remote_host, status  # noqa: E402
from obs_studio_app.mcp import tools  # noqa: E402

T0 = 1_000_000.0


# ---------------------------------------------------------------- registry
def test_registry_keeps_auto_restart_and_defaults_it_on(tmp_path):
    reg = registry.Registry(str(tmp_path))
    reg.add({"id": "office", "page_url": "https://h.test/o", "auto_restart": False}, 4)
    reg.add({"id": "radio", "page_url": "https://h.test/r"}, 4)
    assert reg.get("office")["auto_restart"] is False and reg.get("radio")["auto_restart"] is True
    reg.update("office", {"monitor": False})                                  # an unrelated edit keeps it
    assert reg.get("office")["auto_restart"] is False
    with pytest.raises(registry.RegistryError):
        reg.update("radio", {"auto_restart": "no"})
    reg.update("office", {"auto_restart": None})                              # clearing = default on
    assert reg.get("office")["auto_restart"] is True


# -------------------------------------------------------------------- host
def test_stream_put_refuses_auto_restart_false_on_an_old_agent_before_the_put(monkeypatch):
    calls = []

    def fake(path, body=None, host_override=None, method=None):
        calls.append((method, path))
        return {"agent_version": 6} if path == "/state" else {"ok": True}
    monkeypatch.setattr(host, "agent_call", fake)
    with pytest.raises(host.AgentOutOfDate, match="auto_restart=false"):
        host.stream_put({"id": "office", "page_url": "https://h.test/o", "auto_restart": False}, 2)
    assert (("PUT", "/streams/office")) not in calls


def test_stream_put_carries_the_full_policy_in_the_settings_call(monkeypatch):
    seen = []
    monkeypatch.setattr(host, "agent_call", lambda path, body=None, ho=None, method=None: seen.append((path, body)) or {"agent_version": 7})
    host.stream_put({"id": "office", "page_url": "https://h.test/o", "auto_restart": False}, 2,
                    policy={"auto_restart": True, "restart_cap_per_hour": 3})
    assert seen[0] == ("/settings", {"max_streams": 2, "auto_restart": True, "restart_cap_per_hour": 3})


def test_a_failed_push_of_a_restricted_stream_rolls_the_registry_back(monkeypatch, tmp_path):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path))
    registry.Registry().add({"id": "office", "page_url": "https://h.test/o"}, 4)
    tools.set_config_resolver(lambda: {"remote_host_id": "h", "max_streams": 4})
    monkeypatch.setattr(host, "agent_call", lambda path, body=None, ho=None, method=None:
                        {"agent_version": 6} if path == "/state" else {"ok": True})
    with pytest.raises(host.AgentOutOfDate):
        tools.HANDLERS["obs_stream_update"]({"stream": "office", "auto_restart": False})
    assert registry.Registry().get("office")["auto_restart"] is True


# ------------------------------------------------------------------ status
def test_status_leads_with_the_agents_veto_and_reports_enforced_beside_saved():
    spec = {"slot": 0, "auto_restart": False}
    mac = {"veto": ledger.STREAM_OFF, "auto_restart_enforced": False, "stream_auto_restart": False,
           "monitor": True, "global_auto_restart": True}
    out = status.with_streams({"state": "sending", "agent_streams": {"office": {"state": "starting", "policy": mac}}},
                              {"office": spec})
    rec = out["streams"]["office"]["recovery"]
    assert out["streams"]["office"]["state"] == "starting"           # the label alone would hide the hold
    assert rec["veto"] == ledger.STREAM_OFF and rec["in_sync"] is True
    assert rec["saved"]["auto_restart"] is False and rec["enforced"]["restarts_allowed"] is False


def test_status_disagreement_is_in_sync_false_and_no_agent_data_is_unknown():
    mac = {"veto": "", "auto_restart_enforced": True, "stream_auto_restart": True, "monitor": True}
    out = status.with_streams({"state": "sending", "agent_streams": {"office": {"state": "sending", "policy": mac}}},
                              {"office": {"slot": 0, "auto_restart": False}})
    assert out["streams"]["office"]["recovery"]["in_sync"] is False
    items = needs_action.from_status(out, 7)
    assert any(i["id"] == "policy-office" and i["action"]["kind"] == "reconcile" for i in items)
    unknown = status.with_streams({"state": "host_offline"}, {"office": {"slot": 0}})
    assert unknown["streams"]["office"]["state"] == "unknown"
    assert "recovery" not in unknown["streams"]["office"]            # nothing claimed without agent data
    assert not [i for i in needs_action.from_status(unknown, 7) if i["id"].startswith("policy")]


def test_an_old_agent_without_a_policy_block_reads_unknown_sync():
    out = status.with_streams({"state": "sending", "agent_streams": {"office": {"state": "sending"}}},
                              {"office": {"slot": 0}})
    assert out["streams"]["office"]["recovery"]["in_sync"] is None


# ----------------------------------------------------------------- monitor
def bad_verify():
    return {"ok": False, "process": {"ok": True, "uptime_s": 999}, "websocket": {"ok": False, "error": "inactive"},
            "page": {"ok": True}, "audio": {"ok": True}}


def good_verify():
    return {"ok": True, "process": {"ok": True, "uptime_s": 999}, "websocket": {"ok": True},
            "page": {"ok": True, "upstream_ok_total": 5, "last_ok_age_s": 1}, "audio": {"ok": True}}


def facts(verify, **extra):
    f = {"registered": True, "autostart": False, "state": "sending", "intended": True, "restarts_last_hour": 0,
         "auto_restart_blocked": "", "verify": verify, "verify2": verify, "monitor": True}
    f.update(extra)
    return {"host_state": "sending", "agent_version": 7, "shipped_agent_version": 7, "streams": {"office": f}}


CFG = {"monitor_interval_s": 120, "auto_restart": True, "restart_cap_per_hour": 3}


def test_excluded_stream_alerts_every_failure_episode_and_never_recovers():
    state, acts = monitor.decide(facts(bad_verify(), excluded=True), {}, T0, CFG)
    assert [a["type"] for a in acts] == ["alert"] and "NOT" not in acts[0]["text"] and "Auto-restart is off" in acts[0]["text"]
    state, acts = monitor.decide(facts(bad_verify(), excluded=True), state, T0 + 120, CFG)
    assert acts == []                                                 # the same episode stays quiet
    state, acts = monitor.decide(facts(good_verify(), excluded=True), state, T0 + 240, CFG)
    assert acts == []                                                 # healthy is silent
    state, acts = monitor.decide(facts(bad_verify(), excluded=True), state, T0 + 360, CFG)
    assert [a["type"] for a in acts] == ["alert"]                     # fail again: one more alert, no recover


def test_lifting_the_exclusion_resets_only_its_latch():
    state, _ = monitor.decide(facts(bad_verify(), excluded=True), {}, T0, CFG)
    state, acts = monitor.decide(facts(bad_verify(), excluded=False), state, T0 + 120, CFG)
    assert [a["type"] for a in acts] == ["recover", "alert"]          # judged afresh: recovery is allowed again


def test_a_mac_veto_blocks_the_recover_of_a_stream_that_is_not_excluded():
    state, acts = monitor.decide(facts(bad_verify(), veto=ledger.GLOBAL_OFF), {}, T0, CFG)
    assert [a["type"] for a in acts] == ["alert"] and "NOT restarted" in acts[0]["text"]


def test_policy_mismatch_is_alerted_once_and_forgotten_when_in_sync():
    state, acts = monitor.decide(facts(good_verify(), in_sync=False), {}, T0, CFG)
    assert len(acts) == 1 and "different recovery policy" in acts[0]["text"]
    state, acts = monitor.decide(facts(good_verify(), in_sync=False), state, T0 + 120, CFG)
    assert acts == []
    state, acts = monitor.decide(facts(good_verify(), in_sync=True), state, T0 + 240, CFG)
    state, acts = monitor.decide(facts(good_verify(), in_sync=False), state, T0 + 360, CFG)
    assert len(acts) == 1


@pytest.fixture
def data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path))
    return tmp_path


def _run(monkeypatch, push, cfg, agent_policy=None, alerts=None):
    monkeypatch.setattr(status, "obs_status", lambda c, host_override=None: {
        "state": "sending", "agent_version": 7, "agent_policy": agent_policy, "agent_streams": {}})
    monkeypatch.setattr(host, "shipped_agent_version", lambda: 7)
    monkeypatch.setattr(host, "agent_settings", push)
    monkeypatch.setattr(monitor, "send_telegram", lambda t: (alerts.append(t) if alerts is not None else None) or True)
    return monitor.run_once(dict(cfg, remote_host_id="h"), now=T0, sleep=lambda s: None)


def test_an_undeliverable_restrictive_policy_is_alerted_once(data_home, monkeypatch):
    alerts = []

    def refuse(*a, **k):
        raise host.AgentError("the host agent is not answering")
    _run(monkeypatch, refuse, {"auto_restart": False}, alerts=alerts)
    _run(monkeypatch, refuse, {"auto_restart": False}, alerts=alerts)
    assert len(alerts) == 1 and "could not be told" in alerts[0]
    quiet = []
    _run(monkeypatch, refuse, {"auto_restart": True}, alerts=quiet)   # a non-restrictive miss is only logged
    assert quiet == []


def test_a_successful_push_reports_what_the_mac_answered(data_home, monkeypatch):
    echo = {"ok": True, "auto_restart": False, "restart_cap_per_hour": 3}
    state = _run(monkeypatch, lambda *a, **k: echo, {"auto_restart": False},
                 agent_policy={"auto_restart": True, "restart_cap_per_hour": 3})
    assert state["policy"]["enforced"] == {"auto_restart": False, "restart_cap_per_hour": 3} and state["policy"]["in_sync"] is True
    lying = {"ok": True, "auto_restart": True, "restart_cap_per_hour": 3}       # the Mac did not take it
    state = _run(monkeypatch, lambda *a, **k: lying, {"auto_restart": False},
                 agent_policy={"auto_restart": True, "restart_cap_per_hour": 3})
    assert state["policy"]["enforced"]["auto_restart"] is True and state["policy"]["in_sync"] is False


def test_the_undeliverable_alert_rearms_after_the_policy_matches_again(data_home, monkeypatch):
    alerts = []

    def refuse(*a, **k):
        raise host.AgentError("down")
    mismatch = {"auto_restart": True, "restart_cap_per_hour": 3}
    match = {"auto_restart": False, "restart_cap_per_hour": 3}
    _run(monkeypatch, refuse, {"auto_restart": False}, agent_policy=mismatch, alerts=alerts)    # fails: alert
    _run(monkeypatch, refuse, {"auto_restart": False}, agent_policy=match, alerts=alerts)       # Mac took it elsewhere
    _run(monkeypatch, refuse, {"auto_restart": False}, agent_policy=mismatch, alerts=alerts)    # fails again
    assert len(alerts) == 2


def test_not_configured_does_not_crash_the_push(data_home, monkeypatch):
    def nc(*a, **k):
        raise remote_host.NotConfigured("no host")
    _run(monkeypatch, nc, {"auto_restart": False})                    # must not raise


def test_no_push_when_the_mac_already_reports_the_saved_policy(data_home, monkeypatch):
    pushed = []
    _run(monkeypatch, lambda *a, **k: pushed.append(a),
         {"auto_restart": False}, agent_policy={"auto_restart": False, "restart_cap_per_hour": 3})
    assert pushed == []


# ------------------------------------------- contract: app <-> the REAL agent
@pytest.fixture
def real_agent(tmp_path, monkeypatch):
    cfg = {"max_streams": 4, "auto_restart": True, "restart_cap_per_hour": 3}
    monkeypatch.setattr(agent, "ROOT", str(tmp_path / "mac"))
    monkeypatch.setattr(agent, "STREAMS", {})
    monkeypatch.setattr(agent, "settings", lambda: cfg)
    monkeypatch.setattr(agent, "log", lambda *_: None)
    monkeypatch.setattr(agent.streams_mod.Stream, "start_servers", lambda self: setattr(self, "bound", True))
    monkeypatch.setattr(agent.streams_mod.Stream, "stop_servers", lambda self: None)
    monkeypatch.setattr(agent, "listener_check", lambda: {}, raising=False)
    monkeypatch.setattr(agent, "settings_write", None, raising=False)
    agent.os.makedirs(agent.p("secrets"), exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), agent.Control)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tok = agent.control_token()

    def over_http(path, body=None, host_override=None, method=None):
        method = method or ("POST" if body is not None else "GET")
        req = urlrequest.Request("http://127.0.0.1:%d%s" % (srv.server_port, path), method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Aw-Token": tok})
        try:
            with urlrequest.urlopen(req, timeout=10) as r:
                out = json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            out = json.loads(e.read()) if hasattr(e, "read") else {"error": str(e)}
        if isinstance(out, dict) and out.get("error"):
            raise host.AgentError(str(out["error"]))
        return out
    monkeypatch.setattr(host, "agent_call", over_http)
    yield cfg
    srv.shutdown()


def test_contract_excluded_stream_flows_registry_to_agent_to_status_to_monitor(real_agent, data_home, monkeypatch):
    tools.set_config_resolver(lambda: {"remote_host_id": "h", "max_streams": 4})
    monkeypatch.setattr(tools, "_sync_page_key", lambda *a, **k: {})
    monkeypatch.setattr(tools, "_sync_audio_key", lambda *a, **k: {})
    tools.HANDLERS["obs_stream_add"]({"id": "office", "page_url": "https://h.test/o", "auto_restart": False})
    s = agent.STREAMS["office"]
    assert s.cfg["auto_restart"] is False and agent.veto_reason(s) == ledger.STREAM_OFF
    s.streaming, s.desired = True, "streaming"
    snap = s.snapshot()
    mac_state = {"state": "sending", "agent_version": agent.AGENT_VERSION,
                 "agent_policy": {"auto_restart": True, "restart_cap_per_hour": 3},
                 "agent_streams": {"office": dict(snap, intended=True, state="sending")}}
    monkeypatch.setattr(status, "obs_status", lambda c, host_override=None: mac_state)
    st = json.loads(tools.HANDLERS["obs_status"]({}))
    assert st["streams"]["office"]["recovery"]["veto"] == ledger.STREAM_OFF
    assert st["streams"]["office"]["recovery"]["in_sync"] is True and st["policy"]["in_sync"] is True
    monkeypatch.setattr(host, "shipped_agent_version", lambda: agent.AGENT_VERSION)
    monkeypatch.setattr(host, "stream_verify", lambda sid, o=None: bad_verify())
    recovers, alerts = [], []
    monkeypatch.setattr(host, "stream_recover", lambda sid, o=None: recovers.append(sid))
    monkeypatch.setattr(monitor, "send_telegram", lambda t: alerts.append(t) or True)
    monitor.run_once({"remote_host_id": "h"}, now=T0, sleep=lambda s_: None)
    assert recovers == [] and len(alerts) == 1                          # alerted, never restarted
    # and the real agent itself refuses a recover if something asked
    with pytest.raises(ValueError, match="auto-restart is off for this stream"):
        agent.recover_stream(s)
