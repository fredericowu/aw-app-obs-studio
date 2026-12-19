import json

import pytest

from obs_studio_app import host, registry, remote_host, secrets_client, status
from obs_studio_app.mcp import tools

SPEC = {"id": "office", "page_url": "https://h.test/api/apps/office/?source=live",
        "page_key_secret": "aw_office_live_key", "stream_key_secret": "youtube_stream_key"}


def test_slots_are_assigned_once_and_never_reused_by_order(tmp_path):
    reg = registry.Registry(str(tmp_path))
    assert reg.add(SPEC, 3)["slot"] == 0
    assert reg.add({**SPEC, "id": "radio", "stream_key_secret": "yt_radio"}, 3)["slot"] == 1
    reg.remove("office")
    assert reg.list()["radio"]["slot"] == 1  # radio keeps its ports when office goes away
    assert reg.add({**SPEC, "id": "third", "stream_key_secret": "yt_third"}, 3)["slot"] == 0  # the freed slot is reused, not shifted


def test_registry_enforces_max_streams_and_unique_ids(tmp_path):
    reg = registry.Registry(str(tmp_path))
    reg.add(SPEC, 1)
    with pytest.raises(registry.RegistryError, match="max_streams is 1"):
        reg.add({**SPEC, "id": "radio", "stream_key_secret": "yt_radio"}, 1)
    with pytest.raises(registry.RegistryError, match="already exists"):
        reg.add(SPEC, 2)


@pytest.mark.parametrize("bad", [{"id": "../x"}, {"id": "Office"}, {"page_url": "ftp://x"}, {"page_url": ""},
                                 {"page_key_secret": "has space"}, {"page_key_secret": "a;b"}, {"fps": 0},
                                 {"width": True}, {"bitrate_kbps": "6000"}])
def test_registry_rejects_bad_input(tmp_path, bad):
    with pytest.raises(registry.RegistryError):
        registry.Registry(str(tmp_path)).add({**SPEC, **bad}, 3)


def test_registry_holds_secret_names_never_values(tmp_path):
    reg = registry.Registry(str(tmp_path))
    reg.add({**SPEC, "stream_key_secret": "yt_radio"}, 3)
    text = open(reg.path).read()
    assert "yt_radio" in text and "key_value" not in text
    with pytest.raises(registry.RegistryError):  # a pasted key is not a name: spaces/long strings refused
        reg.add({**SPEC, "id": "x1", "stream_key_secret": "abcd efgh"}, 3)


def test_corrupt_registry_is_an_error_not_an_empty_list(tmp_path):
    reg = registry.Registry(str(tmp_path))
    (tmp_path / "streams.json").write_text("{not json")
    with pytest.raises(registry.RegistryError, match="unreadable"):
        reg.list()
    (tmp_path / "streams.json").write_text(json.dumps([1]))
    with pytest.raises(registry.RegistryError):
        reg.list()


def test_with_streams_reports_drift_on_either_side():
    registered = {"office": {"slot": 0}, "radio": {"slot": 1}}
    out = {"state": "running", "agent_streams": {
        "office": {"state": "running", "slot": 0, "error": ""},
        "ghost": {"state": "stopped", "slot": 3, "error": ""}}}
    merged = status.with_streams(out, registered)["streams"]
    assert merged["office"]["state"] == "running"
    assert merged["radio"]["state"] == "missing_on_host" and "obs_stream_reconcile" in merged["radio"]["error"]
    assert merged["ghost"]["state"] == "not_in_registry" and merged["ghost"]["registered"] is False
    assert "agent_streams" not in status.with_streams(out, registered)


def test_with_streams_never_claims_health_without_agent_data():
    merged = status.with_streams({"state": "host_offline"}, {"office": {"slot": 0}})["streams"]
    assert merged["office"]["state"] == "unknown" and "host_offline" in merged["office"]["error"]


def test_stale_agent_data_is_not_passed_through(monkeypatch):
    probe = 'OS=1 ARCH=arm64\nSTATE={"state": "running", "updated_at": 1, "streams": {"a1": {"state": "running"}}}\n'
    monkeypatch.setattr(remote_host, "exec", lambda *a, **k: (probe, "", 0))
    out = status.obs_status({"remote_host_id": "h"}, now=10_000)
    assert out["state"] == "stale" and "agent_streams" not in out


@pytest.fixture
def fake_host(monkeypatch):
    calls = []
    monkeypatch.setattr(host, "stream_put", lambda spec, mx, ho=None, pol=None: calls.append(("put", spec["id"], mx)))
    monkeypatch.setattr(host, "stream_delete", lambda sid, ho=None: calls.append(("del", sid)))
    monkeypatch.setattr(host, "sync_page_key", lambda sid, val, ho=None: calls.append(("key", sid, len(val))))
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda name, reason: "K" * 40)
    return calls


def test_stream_add_registers_pushes_and_syncs_the_page_key(fake_host):
    out = json.loads(tools.HANDLERS["obs_stream_add"](SPEC))
    assert out["stream"]["slot"] == 0 and out["page_key"] == "synced"
    assert fake_host == [("put", "office", 2), ("key", "office", 40)]
    assert "K" * 40 not in json.dumps(out)


def test_stream_add_rolls_back_when_the_mac_refuses(monkeypatch, fake_host):
    monkeypatch.setattr(host, "stream_put", lambda *a, **k: (_ for _ in ()).throw(host.AgentError("slot clash")))
    with pytest.raises(host.AgentError):
        tools.HANDLERS["obs_stream_add"](SPEC)
    assert registry.Registry().list() == {}  # nothing half-registered


def test_stream_add_reports_a_gated_secret_without_failing(monkeypatch, fake_host):
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda *a: (_ for _ in ()).throw(
        secrets_client.SecretError("approval-gated")))
    out = json.loads(tools.HANDLERS["obs_stream_add"](SPEC))
    assert "not synced: approval-gated" in out["page_key"] and "office" in registry.Registry().list()


def test_stream_remove_deletes_on_the_mac_then_in_the_registry(fake_host):
    tools.HANDLERS["obs_stream_add"](SPEC)
    fake_host.clear()
    tools.HANDLERS["obs_stream_remove"]({"stream": "office"})
    assert fake_host == [("del", "office")] and registry.Registry().list() == {}


def test_stream_remove_refused_by_the_mac_keeps_the_registry_entry(monkeypatch, fake_host):
    tools.HANDLERS["obs_stream_add"](SPEC)
    monkeypatch.setattr(host, "stream_delete", lambda *a, **k: (_ for _ in ()).throw(
        host.AgentError("stream office is running; stop it first")))
    with pytest.raises(host.AgentError, match="running"):
        tools.HANDLERS["obs_stream_remove"]({"stream": "office"})
    assert "office" in registry.Registry().list()


def test_actions_require_a_known_stream_with_no_default(fake_host):
    for name in ("obs_bench", "obs_screenshot", "obs_stream_remove", "obs_stream_sync_secrets"):
        with pytest.raises(registry.RegistryError):
            tools.HANDLERS[name]({})
        with pytest.raises(registry.RegistryError):
            tools.HANDLERS[name]({"stream": "office"}) if name != "obs_stream_remove" else \
                (_ for _ in ()).throw(registry.RegistryError("x"))
    schema = {t["name"]: t["inputSchema"] for t in tools.TOOLS}
    for name in ("obs_bench", "obs_screenshot", "obs_stream_remove", "obs_stream_sync_secrets"):
        assert "stream" in schema[name]["required"]


def test_secrets_client_lists_before_reading_and_never_prompts_for_a_gated_secret(monkeypatch):
    seen = []

    def call(method, path, body=None):
        seen.append((method, path))
        if method == "GET":
            return 200, {"secrets": [{"name": "gated", "auto_approve": False}, {"name": "open", "auto_approve": True}]}
        return 200, {"value": "V"}
    monkeypatch.setattr(secrets_client, "_call", call)
    with pytest.raises(secrets_client.SecretError, match="needs a human approval"):
        secrets_client.fetch_secret("gated", "r")
    with pytest.raises(secrets_client.SecretError, match="does not exist"):
        secrets_client.fetch_secret("missing", "r")
    assert all(m == "GET" for m, _ in seen)  # no read call was made for either
    assert secrets_client.fetch_secret("open", "r") == "V"


def test_listener_report_reaches_obs_status(monkeypatch):
    listeners = {"agent_ports_loopback_only": True, "obs_websocket_exposed_ports": [4455]}
    probe = ("OS=1 ARCH=arm64\nSTATE=" + json.dumps({"state": "running", "updated_at": 100, "listeners": listeners,
                                                      "streams": {"a1": {"state": "running"}}}) + "\n")
    monkeypatch.setattr(remote_host, "exec", lambda *a, **k: (probe, "", 0))
    out = status.obs_status({"remote_host_id": "h"}, now=110)
    assert out["listeners"]["obs_websocket_exposed_ports"] == [4455]


def test_missing_on_host_stream_is_recreated_from_the_stored_spec(fake_host):
    tools.HANDLERS["obs_stream_add"](SPEC)
    fake_host.clear()
    out = json.loads(tools.HANDLERS["obs_stream_reconcile"]({"stream": "office"}))
    assert fake_host == [("put", "office", 2), ("key", "office", 40)]
    assert out["stream"]["slot"] == 0  # same slot, so the same ports as before
    with pytest.raises(registry.RegistryError):
        tools.HANDLERS["obs_stream_reconcile"]({"stream": "ghost"})
