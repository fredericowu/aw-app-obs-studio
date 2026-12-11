import obs_studio
import pytest


def test_usage(capsys):
    assert obs_studio.run([]) == 0
    assert obs_studio.run(["bogus"]) == 2
    assert "status" in capsys.readouterr().out


@pytest.mark.parametrize("state,rc", [("running", 0), ("host_offline", 3)])
def test_status(monkeypatch, capsys, state, rc):
    monkeypatch.setattr(obs_studio, "_call", lambda m, p: (200, {"state": state, "error": "e"}))
    assert obs_studio.run(["status"]) == rc
    assert state in capsys.readouterr().out
    assert obs_studio.run(["status", "--json"]) == rc


def test_status_http_failure(monkeypatch):
    monkeypatch.setattr(obs_studio, "_call", lambda m, p: (500, {}))
    assert obs_studio.run(["status"]) == 1


@pytest.mark.parametrize("args", [["bench", "--seconds"], ["bench", "--seconds", "oops"]])
def test_bench_bad_seconds_is_a_usage_error(args, capsys):
    from commands import obs_studio
    assert obs_studio.run(args) == 2
    assert "--seconds requires an integer" in capsys.readouterr().err
