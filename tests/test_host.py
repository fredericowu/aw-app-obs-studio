import json

import pytest

from obs_studio_app import host, remote_host, status


class Recorder:
    def __init__(self, out="", code=0):
        self.cmds, self.uploads, self.out, self.code = [], [], out, code

    def exec(self, command, timeout=30, host_override=None):
        self.cmds.append(command)
        if command.strip() == "echo $HOME":
            return "/Users/aw\n", "", 0
        return self.out, "", self.code

    def upload(self, local, remote, timeout=300.0, host_override=None):
        with open(local, "rb") as fh:
            self.uploads.append((remote, fh.read()))
        return {}


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(remote_host, "exec", r.exec)
    monkeypatch.setattr(remote_host, "upload", r.upload)
    return r


def test_install_uploads_agent_runs_installer_detached(rec):
    out = host.install()
    assert out["state"] == "installing" and out["sha256"] == host.OBS_SHA256
    remotes = [r for r, _ in rec.uploads]
    for name in host.AGENT_FILES:
        assert f"/Users/aw/.aw-obs-studio/agent/{name}" in remotes
    assert "/Users/aw/Library/LaunchAgents/com.aw.obs-studio-agent.plist" in remotes
    last = rec.cmds[-1]
    assert "nohup" in last and host.OBS_SHA256 in last and "launchctl bootstrap" in last
    plist = dict(rec.uploads)["/Users/aw/Library/LaunchAgents/com.aw.obs-studio-agent.plist"].decode()
    assert "/Users/aw/.aw-obs-studio/agent/agent.py" in plist and "<key>KeepAlive</key>" in plist


def test_install_pins_the_build():
    assert host.OBS_URL.endswith("OBS-Studio-33.0.3-macOS-Apple.dmg")
    assert len(host.OBS_SHA256) == 64


def test_office_key_travels_by_upload_only(rec):
    host.set_office_key("sekret-value-123")
    assert all("sekret-value-123" not in c for c in rec.cmds)
    assert dict(rec.uploads)["/Users/aw/.aw-obs-studio/secrets/office.key"] == b"sekret-value-123"
    assert "chmod 600" in rec.cmds[-1]


@pytest.mark.parametrize("bad", ["", "has space", "x" * 600])
def test_office_key_rejects_malformed(rec, bad):
    with pytest.raises(host.AgentError):
        host.set_office_key(bad)


def test_agent_call_never_embeds_the_token(rec):
    rec.out = json.dumps({"state": "running"})
    assert host.agent_call("/state")["state"] == "running"
    cmd = rec.cmds[-1]
    assert "$(cat $HOME/.aw-obs-studio/secrets/control.token" in cmd
    assert "http://127.0.0.1:47810/state" in cmd and "-m 20" in cmd


def test_agent_call_reports_errors(rec):
    rec.out = json.dumps({"error": "bench already running"})
    with pytest.raises(host.AgentError, match="already running"):
        host.bench_start(120)
    rec.out = "not json"
    with pytest.raises(host.AgentError, match="not answering"):
        host.bench_result()


def test_exec_failure_is_agent_error(rec):
    rec.code = 1
    with pytest.raises(host.AgentError):
        host.agent_call("/state")


def test_screenshot_downloads_png(rec, monkeypatch, tmp_path):
    rec.out = json.dumps({"path": "/Users/aw/.aw-obs-studio/shots/s.png"})
    seen = {}

    def fake_download(remote, local, timeout=300.0, host_override=None):
        seen["remote"], seen["local"] = remote, local
        return 1234
    monkeypatch.setattr(remote_host, "download", fake_download)
    out = host.screenshot(dest_dir=str(tmp_path))
    assert out["bytes"] == 1234 and seen["remote"].endswith("s.png")
    assert seen["local"].startswith(str(tmp_path))


def test_install_in_flight_and_failed_states():
    assert status.classify(None, install={"phase": "downloading", "done": False}) == {
        "state": "installing", "phase": "downloading"}
    failed = status.classify(None, install={"phase": "failed", "done": True, "error": "sha256 mismatch"})
    assert failed == {"state": "setup_error", "error": "sha256 mismatch"}
    assert status.classify(None, install={"phase": "installed", "done": True})["state"] == "not_installed"


def test_probe_reads_install_file():
    facts, state, install = status._parse_probe(
        'OS=27.2 ARCH=arm64\nSTATE=NONE\nINSTALL={"phase": "mounting", "done": false}\n')
    assert state is None and install["phase"] == "mounting" and facts["os"] == "27.2"


def test_tool_handlers_and_routes(rec, monkeypatch):
    from fastapi.testclient import TestClient

    from obs_studio_app import routes
    from obs_studio_app.mcp import tools

    rec.out = json.dumps({"state": "none", "path": "/x/s.png"})
    monkeypatch.setattr(remote_host, "download", lambda *a, **k: 7)
    assert json.loads(tools.HANDLERS["obs_install"]({}))["state"] == "installing"
    assert "state" in json.loads(tools.HANDLERS["obs_bench"]({"action": "result"}))
    assert tools.HANDLERS["obs_bench"]({"seconds": 30})
    assert json.loads(tools.HANDLERS["obs_screenshot"]({}))["bytes"] == 7
    assert json.loads(tools.HANDLERS["obs_set_office_key"]({"value": "abc"})) == {"ok": True}
    assert "abc" not in json.dumps(rec.cmds)

    client = TestClient(routes.build_routes())
    assert client.post("/install").json()["ok"] is True
    assert client.get("/bench").json()["ok"] is True
    assert client.post("/bench?seconds=15").json()["ok"] is True
    assert client.post("/screenshot").json()["bytes"] == 7
    monkeypatch.setattr(remote_host, "exec", lambda *a, **k: (_ for _ in ()).throw(
        remote_host.HostOffline("down")))
    r = client.post("/bench")
    assert r.status_code == 502 and r.json()["ok"] is False
