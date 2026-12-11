"""Host-agent pieces that run on the Mac, tested here on the stdlib alone."""
import base64
import hashlib
import json
import os
import socket
import sys
import threading
import urllib.request
import pathlib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import obs_ws  # noqa: E402
import relay  # noqa: E402


def test_auth_string_matches_the_v5_spec():
    secret = base64.b64encode(hashlib.sha256(b"pwsalt").digest())
    want = base64.b64encode(hashlib.sha256(secret + b"chal").digest()).decode()
    assert obs_ws.auth_string("pw", "salt", "chal") == want


@pytest.mark.parametrize("size", [5, 300, 70000])
def test_frames_round_trip(size):
    a, b = socket.socketpair()
    payload = ("x" * size).encode()
    frame = obs_ws.encode_frame(payload)
    assert frame[1] & 0x80  # client frames are masked
    a.sendall(frame)
    op, data = obs_ws.read_frame(b)
    assert op == 0x1 and data == payload


def _fake_obs(server, password):
    """A tiny obs-websocket v5 server: handshake, Hello, auth, one request."""
    conn, _ = server.accept()
    head = b""
    while b"\r\n\r\n" not in head:
        head += conn.recv(1024)
    key = [l for l in head.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0].split(b": ")[1]
    accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
    conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")

    def send(obj):
        raw = json.dumps(obj).encode()
        conn.sendall(bytes([0x81, len(raw)]) + raw if len(raw) < 126
                     else bytes([0x81, 126]) + len(raw).to_bytes(2, "big") + raw)
    send({"op": 0, "d": {"authentication": {"challenge": "c", "salt": "s"}}})
    _, ident = obs_ws.read_frame(conn)
    ok = json.loads(ident)["d"].get("authentication") == obs_ws.auth_string(password, "s", "c")
    send({"op": 2, "d": {}} if ok else {"op": 5, "d": {}})
    if not ok:
        return
    _, req = obs_ws.read_frame(conn)
    d = json.loads(req)["d"]
    ok_status = d["requestType"] != "Boom"
    send({"op": 7, "d": {"requestId": d["requestId"], "requestType": d["requestType"],
                         "requestStatus": {"result": ok_status, "code": 600, "comment": "no"},
                         "responseData": {"activeFps": 30.0}}})


def _serve(password):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    threading.Thread(target=_fake_obs, args=(server, password), daemon=True).start()
    return server.getsockname()[1]


def test_ws_client_authenticates_and_requests():
    port = _serve("right")
    ws = obs_ws.ObsWs(port=port, password="right").connect()
    assert ws.request("GetStats")["activeFps"] == 30.0
    ws.close()


def test_ws_client_rejects_bad_password():
    port = _serve("right")
    with pytest.raises(obs_ws.ObsWsError):
        obs_ws.ObsWs(port=port, password="wrong").connect()


def test_ws_request_failure_is_reported():
    port = _serve("pw")
    ws = obs_ws.ObsWs(port=port, password="pw").connect()
    with pytest.raises(obs_ws.ObsWsError, match="Boom failed"):
        ws.request("Boom")


def test_probe_is_injected_into_html_only():
    out = relay.inject_probe(b"<html><HEAD><title>x</title></head></html>")
    assert out.index(b"/__aw/probe.js") < out.index(b"<title>")
    assert relay.inject_probe(b"<p>no head</p>").startswith(b"<script")


def test_stats_summarise_reports_and_upstream():
    st = relay.Stats()
    st.record_report(30, "Apple M5 Pro", 0)
    st.record_report(28, "Apple M5 Pro", 1)
    st.record_upstream(200)
    st.record_upstream(403)
    snap = st.snapshot()
    assert snap["page_fps"] == 29.0 and snap["page_fps_min"] == 28.0
    assert snap["renderer"] == "Apple M5 Pro" and snap["page_errors"] == 1
    assert snap["upstream_ok"] == 1 and snap["upstream_bad"] == 1
    assert snap["last_error"] == "upstream 403"


def _upstream():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    seen = {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen["key"] = self.headers.get("X-Api-Key")
            body = b"<html><head></head><body>office</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def test_relay_adds_key_injects_probe_and_binds_loopback():
    up, seen = _upstream()
    st = relay.Stats()
    srv = relay.make_relay(st, f"http://127.0.0.1:{up.server_address[1]}", lambda: "K-123", 0)
    assert srv.server_address[0] == "127.0.0.1"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    body = urllib.request.urlopen(base + "/x").read()
    assert seen["key"] == "K-123" and b"/__aw/probe.js" in body
    assert b"WEBGL_debug_renderer_info" in urllib.request.urlopen(base + "/__aw/probe.js").read()
    urllib.request.urlopen(urllib.request.Request(
        base + "/__aw/report", data=json.dumps({"fps": 31, "renderer": "Apple GPU", "errors": 0}).encode(),
        method="POST"))
    assert st.snapshot()["renderer"] == "Apple GPU"


def test_relay_without_key_is_503_not_a_blank_page():
    st = relay.Stats()
    srv = relay.make_relay(st, "http://127.0.0.1:9", lambda: "", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/")
    assert exc.value.code == 503 and "no office key" in st.snapshot()["last_error"]


def test_shell_covers_until_the_page_reports():
    st = relay.Stats()
    srv = relay.make_shell(st, "http://127.0.0.1:1/p", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/__aw/health"
    assert json.loads(urllib.request.urlopen(url).read())["cover"] is True
    st.record_report(30, "gpu", 0)
    assert json.loads(urllib.request.urlopen(url).read())["cover"] is False
    html = urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/").read().decode()
    assert 'src="http://127.0.0.1:1/p"' in html and "__PAGE__" not in html


@pytest.mark.parametrize("text,secs", [("0:05.50", 5.5), ("1:02:03.00", 3723.0), ("12.25", 12.25)])
def test_ps_cpu_time_parses(text, secs):
    assert agent._cpu_seconds(text) == secs


def test_process_tree_sums_descendants(monkeypatch):
    import subprocess

    class R:
        stdout = "10 1 0:10.00\n11 10 0:05.00\n12 11 0:01.00\n13 1 9:00.00\n"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R)
    assert agent.process_tree_cpu(10) == (16.0, 3)


def test_obs_config_is_dialog_free_and_loopback_auth(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(agent, "OBS_SUPPORT", str(tmp_path / "support"))
    agent.write_obs_config()
    for name in ("global.ini", "user.ini"):
        text = (tmp_path / "support" / name).read_text()
        assert "MacOSPermissionsDialogLastShown=99" in text and "FirstRun=true" in text
    cfg = json.loads((tmp_path / "support" / "plugin_config" / "obs-websocket" / "config.json").read_text())
    assert cfg["auth_required"] is True and cfg["server_port"] == 4455 and cfg["server_password"]
    basic = (tmp_path / "support" / "basic" / "profiles" / "aw" / "basic.ini").read_text()
    assert "com.apple.videotoolbox.videoencoder.ave.avc" in basic and "FPSCommon=30" in basic
    enc = json.loads((tmp_path / "support" / "basic" / "profiles" / "aw" / "streamEncoder.json").read_text())
    assert enc["bitrate"] == 6000 and enc["rate_control"] == "CBR"


def test_secret_files_are_private(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ROOT", str(tmp_path))
    agent.write_private(str(tmp_path / "secrets" / "k"), "v")
    assert oct((tmp_path / "secrets" / "k").stat().st_mode & 0o777) == "0o600"
    assert oct((tmp_path / "secrets").stat().st_mode & 0o777) == "0o700"


def test_crash_sentinel_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "OBS_SUPPORT", str(tmp_path))
    (tmp_path / ".sentinel").mkdir()
    (tmp_path / ".sentinel" / "f").write_text("x")
    agent.clear_crash_sentinel()
    assert not (tmp_path / ".sentinel").exists()


def test_bench_slot_is_reserved_atomically(monkeypatch):
    monkeypatch.setitem(agent.RUN, "bench", None)
    first = agent.reserve_bench(10)
    assert first and first["state"] == "running"
    assert agent.reserve_bench(10) is None
    first["state"] = "done"
    assert agent.reserve_bench(10) is not None


def test_stats_reset_drops_old_telemetry():
    st = relay.Stats()
    st.record_report(30, "old-gpu", 0)
    st.record_upstream(403, "upstream 403")
    st.reset()
    snap = st.snapshot()
    assert snap["page_reports"] == 0 and snap["renderer"] == "" and snap["last_error"] == ""


def test_user_obs_config_is_backed_up_once(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(agent, "OBS_SUPPORT", str(tmp_path / "support"))
    os.makedirs(agent.ROOT)
    os.makedirs(agent.OBS_SUPPORT)
    (tmp_path / "support" / "global.ini").write_text("[General]\nMine=1\n")
    agent.write_obs_config()
    agent.write_obs_config()
    saved = tmp_path / "root" / "backup-user-obs" / "global.ini"
    assert "Mine=1" in saved.read_text()
    assert "Mine=1" not in (tmp_path / "support" / "global.ini").read_text()


def test_relay_streams_event_responses_incrementally():
    import http.server
    import socket

    gate = threading.Event()

    class Up(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"data: one\n\n")
            self.wfile.flush()
            gate.wait(5)
            self.wfile.write(b"data: two\n\n")

    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    srv = relay.make_relay(relay.Stats(), f"http://127.0.0.1:{up.server_address[1]}", lambda: "k", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=3)
    c.sendall(b"GET /events HTTP/1.1\r\nHost: x\r\n\r\n")
    got = b""
    while b"data: one" not in got:  # first event must arrive while upstream is still open
        got += c.recv(4096)
    gate.set()
    c.close()
