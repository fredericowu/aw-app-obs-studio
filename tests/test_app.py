import asyncio
import json

import pytest
from fastapi.testclient import TestClient

import obs_studio_app.plugin as plugin_mod
from obs_studio_app import mcp_config, remote_host, routes
from obs_studio_app.mcp import self_register, tools


class Ctx:
    config = {"remote_host_id": "h1"}

    def __init__(self, tmp_path):
        self.package_dir = str(tmp_path)
        self.registered = []
        self.routes = type("R", (), {"register": lambda s, app: self.registered.append(app)})()


def test_plugin_activate_writes_mcp_json_once(tmp_path):
    ctx = Ctx(tmp_path)
    p = plugin_mod.ObsStudioAppPlugin()
    asyncio.run(p.activate(ctx))
    assert ctx.registered
    path = tmp_path / "mcp.json"
    first = path.stat().st_mtime_ns
    assert "aw-obs-studio" in json.loads(path.read_text())["mcpServers"]
    mcp_config.write_mcp_json(str(tmp_path))
    assert path.stat().st_mtime_ns == first  # skip-write when unchanged
    asyncio.run(p.deactivate())


def test_self_entry_has_api_key(monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "k")
    entry = self_register.build_self_entry(9030)
    assert entry["headers"] == {"X-Api-Key": "k"} and entry["url"].endswith("/api/apps/obs-studio/mcp")
    monkeypatch.delenv("AW_WORKSPACE_API_KEY")
    assert "headers" not in self_register.build_self_entry(9030)


def test_routes(monkeypatch):
    monkeypatch.setattr(remote_host, "exec",
                        lambda *a, **k: (_ for _ in ()).throw(remote_host.HostOffline("d")))
    tools.set_config_resolver(lambda: {"remote_host_id": "h1"})
    c = TestClient(routes.build_routes())
    assert c.get("/status").json()["state"] == "host_offline"
    assert "aw-obs-studio" in c.get("/mcp.json").json()["mcpServers"]
    assert c.get("/mcp").status_code == 405
    r = c.post("/mcp", json={"id": 1, "method": "tools/list"})
    assert r.json()["result"]["tools"][0]["name"] == "obs_status"
    assert c.post("/mcp", json=[{"method": "notifications/initialized"}]).status_code == 202
    assert isinstance(c.post("/mcp", json=[{"id": 1, "method": "tools/list"}]).json(), list)
