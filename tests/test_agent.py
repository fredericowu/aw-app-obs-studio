"""Host-agent pieces that run on the Mac, tested here on the stdlib alone."""
import base64
import hashlib
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import pathlib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "obs_studio_app" / "agent"))
import agent  # noqa: E402
import streams  # noqa: E402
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
            seen["leid"] = self.headers.get("Last-Event-ID")
            seen["cookie"] = self.headers.get("Cookie")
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


def test_relay_forwards_last_event_id_but_still_drops_cookies():
    up, seen = _upstream()
    srv = relay.make_relay(relay.Stats(), f"http://127.0.0.1:{up.server_address[1]}", lambda: "K-123", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    urllib.request.urlopen(urllib.request.Request(
        f"http://127.0.0.1:{srv.server_address[1]}/x",
        headers={"Last-Event-ID": "42", "Cookie": "aw_id=secret"}))
    assert seen["leid"] == "42" and seen["cookie"] is None and seen["key"] == "K-123"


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












def test_stats_reset_drops_old_telemetry():
    st = relay.Stats()
    st.record_report(30, "old-gpu", 0)
    st.record_upstream(403, "upstream 403")
    st.reset()
    snap = st.snapshot()
    assert snap["page_reports"] == 0 and snap["renderer"] == "" and snap["last_error"] == ""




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


def _stream(tmp_path, sid="office", slot=0, **extra):
    cfg = {"id": sid, "slot": slot, "page_url": "https://aw.example.test/api/apps/office/?source=live"}
    cfg.update(extra)
    return streams.Stream(str(tmp_path), "/x/OBS", cfg, lambda *_: None)


def test_process_tree_sums_descendants():
    table = ({10: (10.0, 2048), 11: (5.0, 1024), 12: (1.0, 1024), 13: (540.0, 1)},
             {1: [10, 13], 10: [11], 11: [12]})
    assert agent.tree_stats(table, 10) == (16.0, 4.0, 3)


def test_slot_ports_keep_slot_zero_layout():
    assert streams.slot_ports(0) == {"shell": 47811, "relay": 47812, "ws": 4455}
    assert streams.slot_ports(1) == {"shell": 47821, "relay": 47822, "ws": 4456}


@pytest.mark.parametrize("sid,ok", [("office", True), ("radio-2", True), ("a", False), ("Office", False),
                                    ("1office", False), ("../x", False), ("a" * 25, False), ("", False), (None, False)])
def test_stream_id_validation(sid, ok):
    assert streams.valid_id(sid) is ok


def test_each_stream_gets_its_own_private_obs_home(tmp_path):
    a, b = _stream(tmp_path, "office", 0), _stream(tmp_path, "radio", 1, audio="page", bitrate_kbps=3000)
    a.write_obs_config()
    b.write_obs_config()
    assert a.home != b.home and a.support.startswith(a.home) and b.support.startswith(b.home)
    for st, port in ((a, 4455), (b, 4456)):
        for name in ("global.ini", "user.ini"):
            text = open(os.path.join(st.support, name)).read()
            assert "MacOSPermissionsDialogLastShown=99" in text and "FirstRun=true" in text
        cfg = json.load(open(os.path.join(st.support, "plugin_config", "obs-websocket", "config.json")))
        assert cfg["auth_required"] is True and cfg["server_port"] == port and cfg["server_password"]
    assert json.load(open(os.path.join(b.support, "basic", "profiles", "aw", "streamEncoder.json")))["bitrate"] == 3000
    assert json.load(open(os.path.join(a.support, "basic", "profiles", "aw", "streamEncoder.json")))["bitrate"] == 6000
    pa = json.load(open(os.path.join(a.support, "plugin_config", "obs-websocket", "config.json")))["server_password"]
    pb = json.load(open(os.path.join(b.support, "plugin_config", "obs-websocket", "config.json")))["server_password"]
    assert pa != pb  # no shared websocket password between streams
    basic = open(os.path.join(a.support, "basic", "profiles", "aw", "basic.ini")).read()
    assert "com.apple.videotoolbox.videoencoder.ave.avc" in basic and "FPSCommon=30" in basic


def test_secret_files_are_private(tmp_path):
    st = _stream(tmp_path)
    st.ws_password()
    assert oct(os.stat(st.p("secrets", "ws.pass")).st_mode & 0o777) == "0o600"
    assert oct(os.stat(st.p("secrets")).st_mode & 0o777) == "0o700"


def test_crash_sentinel_is_removed_per_stream(tmp_path):
    a, b = _stream(tmp_path, "office", 0), _stream(tmp_path, "radio", 1)
    for st in (a, b):
        os.makedirs(os.path.join(st.support, ".sentinel"))
    a.clear_crash_sentinel()
    assert not os.path.exists(os.path.join(a.support, ".sentinel"))
    assert os.path.exists(os.path.join(b.support, ".sentinel"))  # another stream's crash state is not ours


def test_obs_is_launched_with_its_own_home_port_and_no_secret_on_argv(tmp_path, monkeypatch):
    st = _stream(tmp_path, "radio", 1)
    st.bound = True
    monkeypatch.setattr(os, "access", lambda *a, **k: True)
    seen = {}

    class P:
        pid = 4242

        def poll(self):
            return None
    monkeypatch.setattr(streams.subprocess, "Popen", lambda argv, **kw: seen.update(argv=argv, env=kw["env"]) or P())
    st.start_obs()
    assert seen["env"]["CFFIXED_USER_HOME"] == st.home
    assert "--multi" in seen["argv"] and seen["argv"][seen["argv"].index("--websocket_port") + 1] == "4456"
    assert not any(st.ws_password() in a for a in seen["argv"])
    assert open(st.p("obs.pid")).read() == "4242"


def test_agent_adopts_a_running_obs_by_pid_and_port(tmp_path, monkeypatch):
    st = _stream(tmp_path, "office", 0)
    os.makedirs(st.dir)
    open(st.p("obs.pid"), "w").write("777")
    monkeypatch.setattr(streams, "pid_is_obs", lambda pid, port, obs: pid == 777 and port == 4455)
    assert st.adopt() is True and st.alive() and st.pid == 777 and st.desired == "running"
    other = _stream(tmp_path, "radio", 1)
    os.makedirs(other.dir)
    open(other.p("obs.pid"), "w").write("777")
    assert other.adopt() is False  # same pid but another stream's port is not ours


def test_pid_is_obs_matches_the_command_line_not_the_name(monkeypatch):
    class R:
        stdout = "/h/OBS.app/Contents/MacOS/OBS --multi --websocket_port 4456 --scene Page\n"
    monkeypatch.setattr(streams.subprocess, "run", lambda *a, **k: R)
    assert streams.pid_is_obs(5, 4456, "/h/OBS.app/Contents/MacOS/OBS") is True
    assert streams.pid_is_obs(5, 4455, "/h/OBS.app/Contents/MacOS/OBS") is False
    assert streams.pid_is_obs(0, 4456, "/h/OBS.app/Contents/MacOS/OBS") is False


def test_shell_and_relay_bind_loopback_only_and_a_taken_port_is_a_setup_error(tmp_path):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    st = _stream(tmp_path)
    st.ports = {"shell": 0, "relay": blocker.getsockname()[1], "ws": 4455}
    assert st.start_servers() is False and st.state() == "setup_error"
    assert str(blocker.getsockname()[1]) in st.last_error and "slot 0" in st.last_error and "relay" in st.last_error
    ok = _stream(tmp_path, "radio", 1)
    ok.ports = {"shell": 0, "relay": 0, "ws": 4456}
    assert ok.start_servers() is True
    assert all(s.server_address[0] == "127.0.0.1" for s in ok.servers)
    ok.stop_servers()
    blocker.close()


def test_page_url_splits_into_upstream_and_path():
    assert streams.split_page_url("https://h.test/a/b?x=1") == ("https://h.test", "/a/b?x=1")
    with pytest.raises(ValueError):
        streams.split_page_url("file:///etc/passwd")


@pytest.fixture
def host_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ROOT", str(tmp_path))
    monkeypatch.setattr(streams, "MAX_SLOTS", 8)
    monkeypatch.setattr(agent, "STREAMS", {})
    return agent


def test_registry_rejects_slot_clash_and_bad_input(host_agent):
    base = {"id": "office", "page_url": "https://h.test/p", "slot": 0}
    assert host_agent.validate_cfg(base)["slot"] == 0
    for bad in ({**base, "id": "../x"}, {**base, "page_url": "ftp://h"}, {**base, "slot": 9},
                {**base, "slot": True}, {**base, "fps": -1}):
        with pytest.raises(ValueError):
            host_agent.validate_cfg(bad)
    host_agent.STREAMS["office"] = types_ns(id="office", slot=0)
    with pytest.raises(ValueError, match="slot 0 is already used"):
        host_agent.validate_cfg({**base, "id": "radio"})


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


def test_add_load_and_remove_a_stream_on_disk(host_agent, tmp_path):
    cfg = {"id": "office", "page_url": "https://h.test/p", "slot": 0}
    cfg = host_agent.validate_cfg(cfg)
    host_agent.save_stream(cfg)
    assert oct(os.stat(tmp_path / "streams" / "office").st_mode & 0o777) == "0o700"
    s = host_agent.new_stream(cfg)
    s.ports = {"shell": 0, "relay": 0, "ws": 4455}
    host_agent.STREAMS["office"] = s
    s.start_servers()
    host_agent.remove_stream("office")
    assert not (tmp_path / "streams" / "office").exists() and "office" not in host_agent.STREAMS
    with pytest.raises(KeyError):
        host_agent.remove_stream("office")


def test_a_running_stream_cannot_be_removed(host_agent, tmp_path):
    s = _stream(tmp_path)
    s.proc = types_ns(poll=lambda: None)
    host_agent.STREAMS["office"] = s
    with pytest.raises(ValueError, match="running"):
        host_agent.remove_stream("office")


def test_bench_slot_is_reserved_atomically_host_wide(monkeypatch):
    monkeypatch.setitem(agent.HOST, "bench", None)
    first = agent.reserve_bench(["office", "radio"], 10)
    assert first and first["state"] == "running" and first["streams"] == ["office", "radio"]
    assert agent.reserve_bench(["office"], 10) is None
    first["state"] = "done"
    assert agent.reserve_bench(["office"], 10) is not None


def test_bench_refuses_more_streams_than_max_streams(host_agent, tmp_path, monkeypatch):
    for i, sid in enumerate(("a1", "b2", "c3")):
        st = _stream(tmp_path, sid, i)
        open(os.makedirs(st.p("secrets"), exist_ok=True) or st.p("secrets", "page.key"), "w").write("k")
        host_agent.STREAMS[sid] = st
    monkeypatch.setattr(host_agent, "settings", lambda: {"max_streams": 2})
    bench = {"state": "running", "samples": []}
    host_agent.run_bench(["a1", "b2", "c3"], 10, bench)
    assert bench["state"] == "failed" and "max_streams" in bench["error"]


def test_bench_without_a_page_key_fails_plainly(host_agent, tmp_path):
    host_agent.STREAMS["office"] = _stream(tmp_path)
    bench = {"state": "running", "samples": []}
    host_agent.run_bench(["office"], 10, bench)
    assert bench["state"] == "failed" and "no page key" in bench["error"]


def test_path_split_and_state_aggregation(host_agent, tmp_path, monkeypatch):
    assert agent.split_path("/streams/office/obs/start") == ("office", "/obs/start")
    assert agent.split_path("/streams/office") == ("office", "/")
    assert agent.split_path("/state") == (None, "/state")
    monkeypatch.setattr(agent, "OBS_BIN", "/nonexistent/OBS")
    assert agent.current_state()["state"] == "not_installed"
    monkeypatch.setattr(agent, "OBS_BIN", sys.executable)
    st = _stream(tmp_path)
    st.bound = True
    host_agent.STREAMS["office"] = st
    snap = agent.current_state()
    assert snap["state"] == "stopped" and snap["streams"]["office"]["slot"] == 0 and snap["agent_version"] == agent.AGENT_VERSION
    st.proc = types_ns(poll=lambda: None)
    assert agent.current_state()["state"] == "running"


def test_control_api_round_trip(host_agent, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "control_token", lambda: "tok")
    srv = agent.ThreadingHTTPServer(("127.0.0.1", 0), agent.Control)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(method, path, body=None, token="tok"):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body or {}).encode(),
                                     headers={"X-Aw-Token": token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    assert call("GET", "/state", token="bad")[0] == 401
    assert call("PUT", "/streams/Bad", {"page_url": "https://h.test/p", "slot": 0})[0] == 400
    assert call("PUT", "/streams/office", {"page_url": "nope", "slot": 0})[0] == 400
    assert call("GET", "/streams/ghost/state")[0] == 404
    assert call("POST", "/settings", {"max_streams": 99})[0] == 400
    monkeypatch.setattr(streams, "slot_ports", lambda k: {"shell": 0, "relay": 0, "ws": 4455 + k})
    code, out = call("PUT", "/streams/office", {"page_url": "https://h.test/p", "slot": 0})
    assert code == 200 and out["stream"]["state"] == "stopped"
    assert call("PUT", "/streams/radio", {"page_url": "https://h.test/q", "slot": 0})[0] == 400  # slot clash
    code, listing = call("GET", "/streams")
    assert list(listing["streams"]) == ["office"]
    assert call("POST", "/streams/office/bench/start", {"seconds": 10, "with": ["ghost"]})[0] == 404
    assert call("DELETE", "/streams/office")[0] == 200 and call("GET", "/streams")[1]["streams"] == {}
    host_agent.STREAMS.clear()


def test_a_second_obs_waits_until_the_first_page_has_rendered(host_agent, monkeypatch):
    """The Mac showed a second OBS started 2 s after the first never loaded its
    page; bring-ups are therefore serialised until the first page reports."""
    order = []

    class Fake:
        def __init__(self, sid):
            self.id, self.ws, self.last_error = sid, object(), ""
            self.bring_lock = threading.Lock()
            self.stats = relay.Stats()
            self.up = False
            self.auto_launch = False

        def alive(self):
            return self.up

        def start_obs(self):
            order.append("start " + self.id)
            self.up = True

        def connect_ws(self):
            return self.ws

        def ensure_scene(self, ws):
            order.append("scene " + self.id)
    a, b = Fake("a"), Fake("b")
    monkeypatch.setattr(host_agent, "settings", lambda: {"max_streams": 2})
    monkeypatch.setattr(host_agent, "PAGE_WAIT_S", 5)
    ta = threading.Thread(target=host_agent.bring_up, args=(a,))
    tb = threading.Thread(target=host_agent.bring_up, args=(b,))
    ta.start()
    deadline = time.time() + 3
    while "scene a" not in order and time.time() < deadline:
        time.sleep(0.05)
    tb.start()
    time.sleep(0.6)
    assert order == ["start a", "scene a"]  # b is held back while a's page has not reported
    a.stats.record_report(30, "gpu", 0)
    ta.join(5)
    tb.join(5)
    assert order[2:] == ["start b", "scene b"]


def test_page_that_never_reports_is_named_not_swallowed(host_agent):
    class Fake:
        stats = relay.Stats()
    assert host_agent.wait_for_page(Fake, timeout=0.2) is False


def test_listener_parser_and_exposure_report(host_agent, tmp_path, monkeypatch):
    out = "p1\nn127.0.0.1:47810\nn*:4455\nn127.0.0.1:47811\nn127.0.0.1:47812\nn[::1]:9\nn*:4456\n"
    assert agent.parse_listeners(out)[4455] == {"*"}
    st = _stream(tmp_path, "office", 0)
    host_agent.STREAMS["office"] = st
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: types_ns(stdout=out, returncode=0))
    monkeypatch.setitem(agent.LISTEN_CACHE, "value", None)
    res = agent.listener_check()
    assert res["agent_ports_loopback_only"] is True and res["obs_websocket_exposed_ports"] == [4455]
    assert "cannot bind loopback" in res["obs_websocket_note"]
    wide = "n*:47810\nn127.0.0.1:47811\nn127.0.0.1:47812\n"
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: types_ns(stdout=wide, returncode=0))
    monkeypatch.setitem(agent.LISTEN_CACHE, "value", None)
    res = agent.listener_check()
    assert res["agent_ports_loopback_only"] is False and res["agent_ports_exposed"] == ["control"]
    monkeypatch.setitem(agent.LISTEN_CACHE, "value", None)


def test_a_failed_lsof_is_unknown_not_all_clear_and_not_cached(host_agent, tmp_path, monkeypatch):
    host_agent.STREAMS["office"] = _stream(tmp_path)
    monkeypatch.setitem(agent.LISTEN_CACHE, "value", None)
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: types_ns(stdout="", returncode=1))
    res = agent.listener_check()
    assert res["agent_ports_loopback_only"] is None and "failed" in res["error"]
    assert agent.LISTEN_CACHE["value"] is None


def test_bench_with_a_vanished_stream_ends_failed_and_frees_the_slot(host_agent, monkeypatch):
    monkeypatch.setitem(agent.HOST, "bench", None)
    bench = agent.reserve_bench(["ghost"], 10)
    agent.run_bench(["ghost"], 10, bench)
    assert bench["state"] == "failed"
    assert agent.reserve_bench(["office"], 10) is not None  # no stuck reservation


def test_a_stream_in_a_running_bench_cannot_be_removed(host_agent, tmp_path, monkeypatch):
    host_agent.STREAMS["office"] = _stream(tmp_path)
    monkeypatch.setitem(agent.HOST, "bench", {"state": "running", "streams": ["office"]})
    with pytest.raises(ValueError, match="running bench"):
        host_agent.remove_stream("office")


def test_obs_ws_requests_are_serialised_per_connection():
    port = _serve("pw")
    ws = obs_ws.ObsWs(port=port, password="pw").connect()
    inside, overlap = [], []
    real = ws._request

    def slow(*a, **k):
        inside.append(1)
        overlap.append(len(inside))
        time.sleep(0.2)
        try:
            return real(*a, **k)
        finally:
            inside.pop()
    ws._request = slow
    ts = [threading.Thread(target=lambda: ws.request("GetStats")) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(5) for t in ts]
    assert max(overlap) == 1  # never two requests in flight on one socket
