import obs_studio
import pytest


def test_usage(capsys):
    assert obs_studio.run([]) == 0
    assert obs_studio.run(["bogus"]) == 2
    assert "status" in capsys.readouterr().out


@pytest.mark.parametrize("state,rc", [("running", 0), ("host_offline", 3)])
def test_status(monkeypatch, capsys, state, rc):
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: (200, {"state": state, "error": "e"}))
    assert obs_studio.run(["status"]) == rc
    assert state in capsys.readouterr().out
    assert obs_studio.run(["status", "--json"]) == rc


def test_status_http_failure(monkeypatch):
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: (500, {}))
    assert obs_studio.run(["status"]) == 1


@pytest.mark.parametrize("args", [["bench", "office", "--seconds"], ["bench", "office", "--seconds", "oops"]])
def test_bench_bad_seconds_is_a_usage_error(args, capsys):
    from commands import obs_studio
    assert obs_studio.run(args) == 2
    assert "--seconds requires an integer" in capsys.readouterr().err


@pytest.mark.parametrize("args", [["bench"], ["bench", "--seconds", "5"], ["screenshot"], ["streams", "rm"],
                                  ["streams", "sync-secrets"], ["streams", "add"]])
def test_every_stream_verb_requires_a_stream_id(monkeypatch, args, capsys):
    calls = []
    monkeypatch.setattr(obs_studio, "_call", lambda *a, **k: calls.append(a) or (200, {}))
    assert obs_studio.run(args) == 2
    assert not calls  # nothing is sent when the stream is missing: no default stream
    assert "stream" in capsys.readouterr().err


def test_streams_add_sends_names_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: seen.update(m=m, p=p, **k) or (200, {"ok": True}))
    rc = obs_studio.run(["streams", "add", "radio", "--page-url", "https://h.test/r", "--page-key-secret", "k_radio",
                         "--stream-key-secret", "yt_radio", "--audio", "page"])
    assert rc == 0 and seen["m"] == "POST" and seen["p"] == "/streams"
    assert seen["body"] == {"id": "radio", "page_url": "https://h.test/r", "page_key_secret": "k_radio",
                            "stream_key_secret": "yt_radio", "audio": "page"}
    assert obs_studio.run(["streams", "add", "radio"]) == 2  # --page-url is required


def test_bench_and_status_paths(monkeypatch):
    seen = []
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: seen.append((m, p)) or (200, {"state": "running"}))
    obs_studio.run(["bench", "office", "--with", "radio", "--seconds", "30"])
    obs_studio.run(["bench", "--result"])
    obs_studio.run(["status", "radio"])
    obs_studio.run(["streams", "list"])
    assert seen == [("POST", "/streams/office/bench?seconds=30&with_streams=radio"), ("GET", "/bench"),
                    ("GET", "/status?stream=radio"), ("GET", "/streams")]


def test_ensure_scope_calls_the_app_route(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: seen.append((m, p)) or (
        200, {"ok": True, "result": {"scope": "office-live-read", "changed": False, "applied": False}}))
    assert obs_studio.run(["ensure-scope", "--dry-run"]) == 0
    assert seen == [("POST", "/ensure-scope?scope=office-live-read&dry_run=true")]
    monkeypatch.setattr(obs_studio, "_call", lambda m, p, **k: (502, {"ok": False, "error": "no scope named 'x'"}))
    assert obs_studio.run(["ensure-scope", "x"]) == 1
    assert "no scope named" in capsys.readouterr().err
