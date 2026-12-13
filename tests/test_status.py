import json
import urllib.error

import pytest

from obs_studio_app import remote_host, settings, status
from obs_studio_app.mcp import http_handler, tools


def _http_error(code, body="x"):
    import io
    return urllib.error.HTTPError("u", code, "m", {}, io.BytesIO(body.encode()))


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AW_BACKEND_URL", "http://backend/")
    monkeypatch.setenv("AW_WORKSPACE", "aw")
    monkeypatch.setenv("AW_WORKSPACE_HOST_TOKEN", "tok")
    remote_host.set_config_resolver(lambda: {"remote_host_id": "h1"})
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})


def fake_exec(monkeypatch, out="", code=0, exc=None):
    def _exec(command, timeout=30, host_override=None):
        if exc:
            raise exc
        return out, "", code
    monkeypatch.setattr(remote_host, "exec", _exec)


def test_defaults_come_from_environment():
    base, ws, token, host = remote_host._cfg()
    assert (base, ws, token, host) == ("http://backend", "aw", "tok", "h1")


def test_missing_env_names_what_is_absent(monkeypatch):
    monkeypatch.delenv("AW_WORKSPACE_HOST_TOKEN")
    with pytest.raises(remote_host.NotConfigured, match="AW_WORKSPACE_HOST_TOKEN"):
        remote_host._cfg()
    assert not remote_host.configured()
    assert "AW_WORKSPACE_HOST_TOKEN" in remote_host.missing_settings()


def test_no_host_id_is_setup_error(monkeypatch):
    remote_host.set_config_resolver(lambda: {})
    r = status.obs_status({})
    assert r["state"] == "setup_error" and "remote_host_id" in r["error"]


@pytest.mark.parametrize("exc,state", [
    (remote_host.HostOffline("o"), "host_offline"),
    (remote_host.HostNotFound("n"), "host_not_found"),
    (remote_host.HostCommandFailed("f"), "unreachable"),
    (RuntimeError("boom"), "unreachable"),
])
def test_errors_are_never_healthy(monkeypatch, exc, state):
    fake_exec(monkeypatch, exc=exc)
    assert status.obs_status({"remote_host_id": "h1"})["state"] == state


def test_nonzero_probe_is_unreachable(monkeypatch):
    fake_exec(monkeypatch, out="", code=7)
    assert status.obs_status({})["state"] == "unreachable"


def test_not_installed(monkeypatch):
    fake_exec(monkeypatch, out="OS=27.2.1 ARCH=arm64\nSTATE=NONE\n")
    r = status.obs_status({}, now=1000)
    assert r["state"] == "not_installed" and r["os"] == "27.2.1" and r["arch"] == "arm64"


def test_installed_fresh_and_stale(monkeypatch):
    st = json.dumps({"state": "installing", "updated_at": 990})
    fake_exec(monkeypatch, out=f"OS=1 ARCH=arm64\nSTATE={st}\n")
    assert status.obs_status({}, now=1000)["state"] == "installing"
    r = status.obs_status({}, now=990 + status.STALE_AFTER_S + 5)
    assert r["state"] == "stale" and r["agent_state"] == "installing"


def test_bad_state_file_is_setup_error(monkeypatch):
    fake_exec(monkeypatch, out="STATE={nope\n")
    assert status.obs_status({})["state"] == "setup_error"


def test_state_error_is_carried():
    assert status.classify({"state": "setup_error", "error": "x"})["error"] == "x"
    for bad in ({}, [], {"state": ""}, {"state": 3}):
        assert status.classify(bad)["state"] == "setup_error"


def test_non_object_state_file_is_setup_error(monkeypatch):
    fake_exec(monkeypatch, out="STATE=[]\n")
    assert status.obs_status({})["state"] == "setup_error"
    fake_exec(monkeypatch, out="STATE={}\n")
    assert status.obs_status({})["state"] == "setup_error"


def test_unfinished_snapshot_is_unreachable(monkeypatch):
    import urllib.request

    class Resp:
        def __init__(self, d): self.d = d
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.d

    def opener(req, timeout=0):
        if req.full_url.endswith("/exec"):
            return Resp(b'{"job_id": "j"}')
        return Resp(b'{"status": "timeout", "stdout": "OS=1 ARCH=arm64\\n"}')
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    assert status.obs_status({})["state"] == "unreachable"


def test_settings_defaults():
    assert settings.resolve(None) == {"remote_host_id": "", "max_streams": 2, "monitor_interval_s": 120,
                                      "auto_restart": True, "restart_cap_per_hour": 3}
    # falsy values are real settings: they must not silently fall back to the default
    assert settings.resolve({"auto_restart": False})["auto_restart"] is False
    assert settings.resolve({"auto_restart": "false"})["auto_restart"] is False
    assert settings.resolve({"restart_cap_per_hour": 0})["restart_cap_per_hour"] == 0
    assert settings.resolve({"monitor_interval_s": 5})["monitor_interval_s"] == 30
    assert settings.resolve({"remote_host_id": "z"})["remote_host_id"] == "z"
    assert settings.resolve({"max_streams": 99})["max_streams"] == 8
    assert settings.resolve({"max_streams": "junk"})["max_streams"] == 2


@pytest.mark.asyncio
async def test_mcp_roundtrip(monkeypatch):
    fake_exec(monkeypatch, exc=remote_host.HostOffline("down"))
    init = await http_handler.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init["result"]["serverInfo"]["name"] == "aw-obs-studio"
    assert await http_handler.handle_request({"method": "notifications/initialized"}) is None
    lst = await http_handler.handle_request({"id": 2, "method": "tools/list"})
    assert [t["name"] for t in lst["result"]["tools"]] == [
        "obs_status", "obs_install", "obs_stream_list", "obs_stream_add", "obs_stream_update", "obs_stream_reconcile", "obs_stream_remove",
        "obs_stream_sync_secrets", "obs_start", "obs_restart", "obs_stop", "obs_verify", "obs_monitor_status", "obs_ensure_scope", "obs_bench", "obs_screenshot"]
    call = await http_handler.handle_request(
        {"id": 3, "method": "tools/call", "params": {"name": "obs_status", "arguments": {}}})
    assert json.loads(call["result"]["content"][0]["text"])["state"] == "host_offline"
    bad = await http_handler.handle_request(
        {"id": 4, "method": "tools/call", "params": {"name": "nope"}})
    assert bad["result"]["isError"]
    assert "error" in await http_handler.handle_request({"id": 5, "method": "zzz"})


@pytest.mark.asyncio
async def test_mcp_known_and_unknown_errors(monkeypatch):
    monkeypatch.setitem(tools.HANDLERS, "obs_status",
                        lambda a: (_ for _ in ()).throw(remote_host.NotConfigured("nc")))
    r = await http_handler.handle_request(
        {"id": 1, "method": "tools/call", "params": {"name": "obs_status"}})
    assert r["result"]["isError"] and "nc" in r["result"]["content"][0]["text"]
    monkeypatch.setitem(tools.HANDLERS, "obs_status",
                        lambda a: (_ for _ in ()).throw(ValueError("zz")))
    r = await http_handler.handle_request(
        {"id": 1, "method": "tools/call", "params": {"name": "obs_status"}})
    assert r["result"]["isError"] and "zz" in r["result"]["content"][0]["text"]


def test_http_status_mapping(monkeypatch):
    import urllib.request
    for code, exc in ((409, remote_host.HostOffline), (404, remote_host.HostNotFound),
                      (502, remote_host.HostCommandFailed), (500, RuntimeError)):
        def opener(req, timeout=0, c=code):
            raise _http_error(c)
        monkeypatch.setattr(urllib.request, "urlopen", opener)
        with pytest.raises(exc):
            remote_host._call("POST", "/exec", body={})


def test_exec_and_files(monkeypatch, tmp_path):
    import urllib.request

    class Resp:
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.data

    seen = []
    def opener(req, timeout=0):
        seen.append(req.full_url)
        if req.full_url.endswith("/exec"):
            return Resp(b'{"job_id": "j"}')
        if req.full_url.endswith("/wait"):
            return Resp(b'{"stdout": "hi", "exit_code": 0}')
        if "/fs/download" in req.full_url:
            return Resp(b"bytes")
        return Resp(b"")
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    assert remote_host.exec("echo hi") == ("hi", "", 0)
    f = tmp_path / "a"
    f.write_bytes(b"x")
    assert remote_host.upload(str(f), "/r/a") == {}
    assert remote_host.download("/r/a", str(tmp_path / "d" / "b")) == 5
    assert all("/api/workspaces/aw/remote-hosts/h1" in u for u in seen)
