"""Settings panel slice: registry update, obs_stream_update / obs_restart, the panel
routes, Needs action rules and the panel script's guards."""
import json
import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from obs_studio_app import host, needs_action, registry, remote_host, routes, secrets_client
from obs_studio_app.mcp import tools
from obs_studio_app.panel import PANEL_HTML
from test_stream_session import KEY, FakeMac

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOCAL = "rtmp://127.0.0.1:1935/live"


class Mac(FakeMac):
    refuse = ""

    def exec(self, command, timeout=30, host_override=None):
        if self.refuse and "-X PUT" in command:
            return json.dumps({"error": self.refuse}), "", 0
        return super().exec(command, timeout, host_override)


@pytest.fixture
def mac(monkeypatch):
    m = Mac()
    m.key_reply = {"present": True, "mac": ""}
    monkeypatch.setattr(remote_host, "exec", m.exec)
    monkeypatch.setattr(remote_host, "upload", m.upload)
    monkeypatch.setattr(secrets_client, "fetch_secret", lambda name, reason: KEY)
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})
    return m


def add(**kw):
    registry.Registry().add({"id": "radio", "page_url": "https://h.test/r", "stream_key_secret": "yt_radio",
                             "audio": "page", **kw}, 4)


def run(name, **args):
    return json.loads(tools.HANDLERS[name](args))


# ---------------------------------------------------------------- registry.update
def test_update_changes_editable_fields_and_keeps_id_and_slot(tmp_path):
    reg = registry.Registry(str(tmp_path))
    old = reg.add({"id": "radio", "page_url": "https://h.test/r", "youtube_broadcast_id": "abc"}, 3)
    _, new = reg.update("radio", {"page_url": "https://h.test/r2", "audio": "page", "youtube_broadcast_id": ""})
    assert new["page_url"] == "https://h.test/r2" and new["audio"] == "page"
    assert "youtube_broadcast_id" not in new and new["slot"] == old["slot"] == 0
    assert reg.get("radio") == new


@pytest.mark.parametrize("bad", [{"id": "other"}, {"slot": 3}, {"bogus": 1}, {"page_url": "ftp://x"},
                                 {"stream_key_secret": "has space"}, {"fps": 0}, {}])
def test_update_refuses_and_leaves_the_registry_unchanged(tmp_path, bad):
    reg = registry.Registry(str(tmp_path))
    reg.add({"id": "radio", "page_url": "https://h.test/r"}, 3)
    before = reg.list()
    with pytest.raises(registry.RegistryError):
        reg.update("radio", bad)
    assert reg.list() == before


def test_update_keeps_one_key_one_encoder(tmp_path):
    reg = registry.Registry(str(tmp_path))
    reg.add({"id": "office", "page_url": "https://h.test/o", "stream_key_secret": "yt_o"}, 3)
    reg.add({"id": "radio", "page_url": "https://h.test/r", "stream_key_secret": "yt_r"}, 3)
    with pytest.raises(registry.RegistryError, match="one key, one encoder"):
        reg.update("radio", {"stream_key_secret": "yt_o"})
    with pytest.raises(registry.RegistryError, match="unknown stream"):
        reg.update("ghost", {"audio": "off"})


# ---------------------------------------------------------------- obs_stream_update
def test_stream_update_pushes_the_new_spec_to_the_mac(mac):
    add()
    out = run("obs_stream_update", stream="radio", page_url="https://h.test/new", autostart=True)
    assert out["stream"]["page_url"] == "https://h.test/new" and out["stream"]["autostart"] is True
    put = [c for c in mac.cmds if "-X PUT" in c]
    assert len(put) == 1 and "/streams/radio" in put[0] and "https://h.test/new" in put[0]
    assert registry.Registry().get("radio")["page_url"] == "https://h.test/new"


def test_stream_update_rolls_the_registry_back_when_the_mac_refuses_a_running_stream(mac):
    add()
    mac.refuse = "stream radio is running; stop it before changing it"
    with pytest.raises(host.AgentError, match="is running"):
        run("obs_stream_update", stream="radio", page_url="https://h.test/new")
    assert registry.Registry().get("radio")["page_url"] == "https://h.test/r"


def test_stream_update_refuses_a_key_value_and_changes_nothing(mac):
    add()
    for k in ("key", "value", "stream_key", "page_key"):
        with pytest.raises(registry.RegistryError, match="NAME, never a value"):
            run("obs_stream_update", stream="radio", **{k: KEY})
    assert registry.Registry().get("radio").get("stream_key_secret") == "yt_radio"
    assert mac.cmds == [] and KEY not in json.dumps(registry.Registry().list())


# ---------------------------------------------------------------- obs_restart
def test_restart_refusal_comes_before_the_stop(mac):
    add()
    with pytest.raises(registry.RegistryError, match="takeover=true"):
        run("obs_restart", stream="radio")
    assert mac.cmds == [] and mac.uploads == []          # a refused restart leaves a running stream running


def test_restart_stops_then_starts_only_that_stream(mac):
    add()
    add_other = registry.Registry().add({"id": "office", "page_url": "https://h.test/o",
                                         "stream_key_secret": "yt_office"}, 4)
    out = run("obs_restart", stream="radio", rtmp_server=LOCAL)
    assert out["restarted"] is True and out["state"] == "starting"
    steps = [c for c in mac.cmds if "/stream/stop" in c or "/stream/start" in c]
    assert [("stop" if "/stream/stop" in c else "start") for c in steps] == ["stop", "start"]
    assert all("/streams/radio/" in c and "/streams/office" not in c for c in steps) and add_other["id"] == "office"
    assert all(KEY not in c for c in mac.cmds)


# ---------------------------------------------------------------- routes
@pytest.fixture
def client(mac):
    return TestClient(routes.build_routes())


def test_patch_and_restart_routes_address_their_own_stream(client, mac):
    add()
    r = client.patch("/streams/radio", json={"audio": "off"})
    assert r.status_code == 200 and r.json()["result"]["stream"]["audio"] == "off"
    r = client.post("/streams/radio/restart?takeover=false")
    assert r.status_code == 502 and "takeover=true" in r.json()["error"]
    r = client.post("/streams/radio/restart?takeover=true&rtmp_server=" + LOCAL)
    assert r.status_code == 200 and r.json()["result"]["restarted"] is True


def test_a_failed_operation_is_reported_as_failed(client, mac):
    add()
    mac.refuse = "stream radio is running; stop it before changing it"
    r = client.patch("/streams/radio", json={"audio": "off"})
    assert r.status_code == 502 and r.json()["ok"] is False and "is running" in r.json()["error"]


def test_no_obs_route_accepts_a_key_value(client, mac):
    add()
    r = client.patch("/streams/radio", json={"stream_key": KEY})
    assert r.status_code == 502 and KEY not in r.text
    paths = {getattr(rt, "path", "") for rt in routes.build_routes().routes}
    assert not any("key" in p.lower() and "sync" not in p for p in paths)


def test_panel_state_merges_registry_and_host_without_secret_values(client, mac, monkeypatch):
    add(page_key_secret="page_k")
    monkeypatch.setattr(remote_host, "exec", lambda *a, **k: (_ for _ in ()).throw(remote_host.HostOffline("down")))
    data = client.get("/panel/state").json()
    assert data["host_state"] == "host_offline" and data["streams"]["radio"]["spec"]["stream_key_secret"] == "yt_radio"
    assert data["needs_action"] and data["needs_action"][0]["id"] == "host" and KEY not in json.dumps(data)


def test_screenshot_png_route_serves_the_captured_file(client, monkeypatch, tmp_path):
    add()
    shot = tmp_path / "s.png"
    shot.write_bytes(b"\x89PNG\r\n")
    monkeypatch.setitem(tools.HANDLERS, "obs_screenshot", lambda a: json.dumps({"path": str(shot), "bytes": 6}))
    r = client.get("/streams/radio/screenshot.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content.startswith(b"\x89PNG")
    monkeypatch.setitem(tools.HANDLERS, "obs_screenshot",
                        lambda a: (_ for _ in ()).throw(host.AgentError("obs-websocket is not reachable")))
    r = client.get("/streams/radio/screenshot.png")
    assert r.status_code == 502 and "not reachable" in r.json()["error"]


def test_hosts_route(client, monkeypatch):
    monkeypatch.setattr(remote_host, "list_hosts", lambda: [{"id": "h1", "name": "mac", "online": True}])
    assert client.get("/hosts").json()["hosts"][0]["id"] == "h1"
    monkeypatch.setattr(remote_host, "list_hosts", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert client.get("/hosts").status_code == 502


def test_panel_is_served_html(client):
    r = client.get("/panel")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"] and "Needs action" in r.text


# ---------------------------------------------------------------- needs action
def test_needs_action_rules():
    ids = lambda items: {i["id"] for i in items}  # noqa: E731
    assert ids(needs_action.from_status({"state": "not_installed"}, 3)) == {"install"}
    old = needs_action.from_status({"state": "stopped", "agent_version": 2, "streams": {}}, 3)
    assert [i["id"] for i in old] == ["agent-old"] and old[0]["action"]["kind"] == "install"
    miss = needs_action.from_status({"state": "stopped", "streams": {"radio": {"state": "missing_on_host", "registered": True}}}, 3)
    assert miss[0]["action"]["kind"] == "reconcile" and miss[0]["stream"] == "radio"
    off = needs_action.from_status({"state": "host_offline", "error": "x"}, 3)
    assert off[0]["action"] is None
    assert needs_action.from_status({"state": "stopped", "agent_version": 3, "streams": {"radio": {"state": "stopped", "registered": True, "page_key": True}}}, 3) == []
    nokey = needs_action.from_status({"state": "stopped", "streams": {"radio": {"state": "stopped", "registered": True, "page_key": False}}}, 3)
    assert nokey[0]["action"]["kind"] == "sync-secrets"
    blocked = needs_action.from_verify("radio", {"audio": {"blocked_paths": ["/dj/x.m3u8"]}})
    assert blocked[0]["action"]["kind"] == "ensure-scope" and blocked[0]["stream"] == "radio"
    rejected = needs_action.from_verify("radio", {"audio": {"rejected_paths": ["/dj/x.m3u8"]}})
    assert rejected[0]["action"]["kind"] == "sync-secrets"
    assert needs_action.from_verify("radio", {"audio": {}, "page": {}, "key_matches_vault": True}) == []


# ---------------------------------------------------------------- panel script guards
def _script():
    return re.search(r"<script>(.*)</script>", PANEL_HTML, re.S).group(1)


def test_panel_script_has_no_modal_calls():
    # the iframe sandbox has no allow-modals: these would be dead buttons
    assert not re.search(r"\b(confirm|alert|prompt)\s*\(", _script())


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_panel_script_parses(tmp_path):
    f = tmp_path / "panel.js"
    f.write_text(_script())
    out = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


def test_every_row_action_is_addressed_to_its_own_stream_id():
    calls = re.findall(r"API \+ '/streams/' \+ encodeURIComponent\((\w+(?:\.\w+)?)\)", _script())
    assert calls.count("sid") >= 5 and set(calls) <= {"sid", "it.stream"}
    assert "/streams/office" not in PANEL_HTML and "/streams/radio" not in PANEL_HTML


def test_panel_sends_a_key_only_to_the_secrets_app_and_never_renders_it():
    s = _script()
    assert "SECRETS + '/secrets'" in s
    assert not re.search(r"API \+ '[^']*',\s*\{[^}]*(newkey|a-key)", s)
    assert "innerHTML" not in s and "localStorage" not in s


def test_manifest_provides_every_tool_and_declares_the_panel():
    m = json.loads((ROOT / "aw-app.json").read_text())
    assert sorted(m["contributes"]["mcp"]["provides"]) == sorted(t["name"] for t in tools.TOOLS)
    assert m["contributes"]["settings_panels"][0]["schema_form"] == "advanced"
    assert "ui:code" not in m["permissions"]


def test_list_hosts_maps_the_backend_collection(monkeypatch):
    import io
    import urllib.request
    monkeypatch.setenv("AW_BACKEND_URL", "http://backend/")
    monkeypatch.setenv("AW_WORKSPACE", "aw")
    monkeypatch.setenv("AW_WORKSPACE_HOST_TOKEN", "tok")
    seen = {}

    def fake(req, timeout=0):
        seen["url"], seen["auth"] = req.full_url, req.headers.get("Authorization")
        return io.BytesIO(json.dumps({"count": 1, "hosts": [
            {"id": "abc", "hostname": "mini", "friendly_name": "Mac mini", "os": "darwin", "connected": True}]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert remote_host.list_hosts() == [{"id": "abc", "name": "Mac mini", "online": True, "os": "darwin"}]
    assert seen["url"] == "http://backend/api/workspaces/aw/remote-hosts" and seen["auth"] == "Bearer tok"


def test_restart_reads_the_keys_before_it_stops_anything(mac, monkeypatch):
    add(page_key_secret="page_k")

    def refuse(name, reason):
        raise secrets_client.SecretError("secret does not exist")
    monkeypatch.setattr(secrets_client, "fetch_secret", refuse)
    with pytest.raises(secrets_client.SecretError):
        run("obs_restart", stream="radio", rtmp_server=LOCAL)
    assert not [c for c in mac.cmds if "/stream/stop" in c]       # the running stream is left running
    # a page-key refusal (stream key fine) also happens before the stop
    monkeypatch.setattr(secrets_client, "fetch_secret",
                        lambda name, reason: KEY if name == "yt_radio" else refuse(name, reason))
    with pytest.raises(secrets_client.SecretError):
        run("obs_restart", stream="radio", rtmp_server=LOCAL)
    assert not [c for c in mac.cmds if "/stream/stop" in c]


def test_a_failed_update_cannot_roll_back_a_later_successful_one(mac, monkeypatch):
    import threading
    add()
    release, a_in_put = threading.Event(), threading.Event()
    calls = []

    def put(spec, max_streams, override=None, policy=None):
        calls.append(spec["page_url"])
        if spec["page_url"].endswith("/a"):
            a_in_put.set()
            release.wait(5)
            raise host.AgentError("refused")
    monkeypatch.setattr(host, "stream_put", put)
    errs = []
    ta = threading.Thread(target=lambda: errs.append(_try(lambda: run(
        "obs_stream_update", stream="radio", page_url="https://h.test/a"))))
    ta.start()
    assert a_in_put.wait(5)
    tb = threading.Thread(target=lambda: _try(lambda: run("obs_stream_update", stream="radio", page_url="https://h.test/b")))
    tb.start()
    tb.join(0.3)
    assert tb.is_alive()               # B waits for A: the per-stream operation is serialized
    release.set()
    ta.join(5); tb.join(5)
    assert calls == ["https://h.test/a", "https://h.test/b"]
    assert registry.Registry().get("radio")["page_url"] == "https://h.test/b"   # B's success survived A's rollback


def _try(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def test_page_asset_denials_from_the_agent_become_an_ensure_scope_action():
    items = needs_action.from_verify("office", {"page": {"ok": True, "blocked_paths": ["/reload.js"],
                                                         "warning": "upstream returned 403"}, "audio": {}})
    assert items and items[0]["action"]["kind"] == "ensure-scope" and "/reload.js" in items[0]["text"]
    both = needs_action.from_verify("office", {"page": {"blocked_paths": ["/reload.js"]},
                                               "audio": {"blocked_paths": ["/live.m3u8"]}})
    assert len([i for i in both if i["action"] and i["action"]["kind"] == "ensure-scope"]) == 1


def test_panel_confirmations_live_on_the_button_and_add_never_overwrites_a_key():
    s = _script()
    assert "armed[" not in s and "dataset.armed" in s          # a redraw replaces the button and its confirmation
    assert "revokeObjectURL" in s
    add_fn = s[s.index("$('add-btn').onclick"):]
    assert add_fn.index("already exists") < add_fn.index("storeSecret(keyname")


def test_no_access_page_state_is_one_needs_action_item_per_stream():
    v = {"page": {"conn_state": "no-access"}, "audio": {}, "key_matches_vault": True}
    items = needs_action.from_verify("office", v)
    assert len(items) == 1 and items[0]["stream"] == "office" and "no role in The AW Office" in items[0]["text"]
    assert needs_action.from_verify("radio", v)[0]["id"] != items[0]["id"]
