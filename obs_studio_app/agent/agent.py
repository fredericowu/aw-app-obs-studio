#!/usr/bin/env python3
"""aw-obs-studio host agent. Stdlib only, Python 3.9 (the Mac's /usr/bin/python3).

Runs as one launchd LaunchAgent in the logged-in GUI session. It owns OBS (so
OBS inherits the GUI session), the loopback shell + relay for the Office page,
the control API the app talks to over remote-host exec (127.0.0.1 only), and
the state file the app reads. Nothing here listens on a non-loopback address.
"""
import base64
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import obs_ws  # noqa: E402
import relay  # noqa: E402

ROOT = os.path.expanduser("~/.aw-obs-studio")
OBS_APP = os.path.join(ROOT, "OBS.app")
OBS_BIN = os.path.join(OBS_APP, "Contents", "MacOS", "OBS")
OBS_SUPPORT = os.path.expanduser("~/Library/Application Support/obs-studio")
CONTROL_PORT, SHELL_PORT, RELAY_PORT, WS_PORT = 47810, 47811, 47812, 4455
OFFICE_PATH = "/api/apps/the-aw-office/?source=live"
DEFAULTS = {"office_base": "https://api.aw.workspace.aw.tekflox.com",
            "width": 1920, "height": 1080, "fps": 30, "bitrate": 6000}
SCENE, SOURCE = "Office", "OfficePage"
STATE_EVERY_S = 10

STATS = relay.Stats()
LOCK = threading.RLock()
RUN = {"desired": "stopped", "proc": None, "ws": None, "started_at": 0.0,
       "restarts": 0, "last_error": "", "bench": None}


def p(*parts):
    return os.path.join(ROOT, *parts)


def log(msg):
    os.makedirs(p("logs"), exist_ok=True)
    line = "%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg)
    with open(p("logs", "agent.log"), "a") as f:
        f.write(line)


def read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def atomic_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def settings():
    cfg = dict(DEFAULTS)
    try:
        with open(p("agent.json")) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


def ws_password():
    pw = read_text(p("secrets", "ws.pass"))
    if not pw:
        pw = secrets.token_urlsafe(24)
        write_private(p("secrets", "ws.pass"), pw)
    return pw


def control_token():
    tok = read_text(p("secrets", "control.token"))
    if not tok:
        tok = secrets.token_urlsafe(24)
        write_private(p("secrets", "control.token"), tok)
    return tok


# ---------------------------------------------------------------- OBS config
def backup_user_obs_config():
    """Keep a copy of any pre-existing OBS settings before the first overwrite,
    so a Mac that already runs OBS for someone loses nothing."""
    dest = p("backup-user-obs")
    if os.path.exists(dest):
        return
    os.makedirs(dest, mode=0o700)
    for rel in ("global.ini", "user.ini", os.path.join("plugin_config", "obs-websocket", "config.json")):
        src = os.path.join(OBS_SUPPORT, rel)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(dest, rel.replace(os.sep, "__")))
    log("backed up pre-existing OBS settings to %s" % dest)


def write_obs_config():
    """Pre-seed OBS so it starts with no wizard, no update prompt and the
    websocket enabled on loopback-auth. Files are the ones OBS 33.0.3 reads."""
    pw = ws_password()
    backup_user_obs_config()
    os.makedirs(os.path.join(OBS_SUPPORT, "plugin_config", "obs-websocket"), exist_ok=True)
    atomic_json(os.path.join(OBS_SUPPORT, "plugin_config", "obs-websocket", "config.json"),
                {"alerts_enabled": False, "auth_required": True, "first_load": False,
                 "server_enabled": True, "server_password": pw, "server_port": WS_PORT})
    cfg = settings()
    prof = os.path.join(OBS_SUPPORT, "basic", "profiles", "aw")
    os.makedirs(prof, exist_ok=True)
    with open(os.path.join(prof, "basic.ini"), "w") as f:
        f.write(
            "[General]\nName=aw\n\n"
            "[Video]\nBaseCX=%(w)d\nBaseCY=%(h)d\nOutputCX=%(w)d\nOutputCY=%(h)d\n"
            "FPSType=0\nFPSCommon=%(fps)d\nScaleType=bicubic\nColorFormat=NV12\n"
            "ColorSpace=709\nColorRange=Partial\n\n"
            "[Output]\nMode=Advanced\n\n"
            "[AdvOut]\nEncoder=%(enc)s\nRecEncoder=none\nRecType=Standard\n"
            "RecFormat2=mkv\nApplyServiceSettings=false\nUseRescale=false\nTrackIndex=1\n"
            "RecTracks=1\nRecRB=false\nFFOutputToFile=true\n" % {
                "w": cfg["width"], "h": cfg["height"], "fps": cfg["fps"],
                "enc": cfg.get("encoder_id", "com.apple.videotoolbox.videoencoder.ave.avc")})
    atomic_json(os.path.join(prof, "streamEncoder.json"),
                {"bitrate": cfg["bitrate"], "rate_control": "CBR", "keyint_sec": 2,
                 "profile": "high", "bframes": False})
    os.makedirs(os.path.join(OBS_SUPPORT, "basic", "scenes"), exist_ok=True)
    body = (
            "[General]\nFirstRun=true\nMacOSPermissionsDialogLastShown=99\nConfirmOnExit=false\n"
            "EnableAutoUpdates=false\nPre19Defaults=false\nPre21Defaults=false\nPre23Defaults=false\nPre24.1Defaults=false\n\n"
            "[Basic]\nProfile=aw\nProfileDir=aw\nSceneCollection=aw\nSceneCollectionFile=aw\n\n"
            "[BasicWindow]\nWarnBeforeStartingStream=false\nWarnBeforeStoppingStream=false\n"
            "WarnBeforeStoppingRecord=false\nSysTrayEnabled=false\n")
    for name in ("global.ini", "user.ini"):
        with open(os.path.join(OBS_SUPPORT, name), "w") as f:
            f.write(body)


def clear_crash_sentinel():
    """After kill -9 OBS offers safe mode on next start. It keys that on a
    sentinel file; removing it is what makes a start-after-kill dialog-free."""
    shutil.rmtree(os.path.join(OBS_SUPPORT, ".sentinel"), ignore_errors=True)


# ------------------------------------------------------------------ OBS life
def obs_running():
    proc = RUN["proc"]
    return proc is not None and proc.poll() is None


def start_obs():
    with LOCK:
        if obs_running():
            return
        if not os.access(OBS_BIN, os.X_OK):
            RUN["last_error"] = "OBS is not installed"
            return
        write_obs_config()
        clear_crash_sentinel()
        out = open(p("logs", "obs-stdout.log"), "a")
        RUN["proc"] = subprocess.Popen(
            [OBS_BIN, "--disable-updater", "--disable-missing-files-check",
             "--collection", "aw", "--profile", "aw", "--scene", SCENE],
            stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
        RUN["started_at"] = time.time()
        RUN["ws"] = None
        log("OBS started pid=%d" % RUN["proc"].pid)


def stop_obs(timeout=15):
    with LOCK:
        proc = RUN["proc"]
        if proc is None:
            return
        if RUN["ws"]:
            RUN["ws"].close()
            RUN["ws"] = None
        if proc.poll() is None:
            proc.terminate()
            end = time.time() + timeout
            while proc.poll() is None and time.time() < end:
                time.sleep(0.3)
            if proc.poll() is None:
                proc.kill()
        RUN["proc"] = None
        log("OBS stopped")


def connect_ws(wait=45):
    end = time.time() + wait
    last = None
    while time.time() < end:
        if not obs_running():
            raise RuntimeError("OBS exited while starting")
        try:
            ws = obs_ws.ObsWs(port=WS_PORT, password=ws_password()).connect()
            RUN["ws"] = ws
            return ws
        except (OSError, obs_ws.ObsWsError, ValueError) as e:
            last = e
            time.sleep(1.5)
    raise RuntimeError("obs-websocket not reachable: %s" % last)


def ensure_scene(ws):
    cfg = settings()
    scenes = [s["sceneName"] for s in ws.request("GetSceneList").get("scenes", [])]
    if SCENE not in scenes:
        ws.request("CreateScene", {"sceneName": SCENE})
    inputs = [i["inputName"] for i in ws.request("GetInputList").get("inputs", [])]
    page = "http://127.0.0.1:%d/" % SHELL_PORT
    isettings = {"url": page, "width": cfg["width"], "height": cfg["height"],
                 "fps_custom": True, "fps": cfg["fps"], "reroute_audio": False,
                 "shutdown": False, "restart_when_active": False}
    if SOURCE not in inputs:
        ws.request("CreateInput", {"sceneName": SCENE, "inputName": SOURCE,
                                   "inputKind": "browser_source",
                                   "inputSettings": isettings, "sceneItemEnabled": True})
    else:
        ws.request("SetInputSettings", {"inputName": SOURCE, "inputSettings": isettings,
                                        "overlay": True})
    ws.request("SetCurrentProgramScene", {"sceneName": SCENE})


def bring_up():
    """Start OBS if needed, wait for the websocket, make sure the scene exists."""
    if RUN.get("bringing_up"):
        return
    RUN["bringing_up"] = True
    try:
        start_obs()
        ensure_scene(connect_ws())
        RUN["last_error"] = ""
    except Exception as e:  # noqa: BLE001
        RUN["last_error"] = str(e)[:300]
        log("bring_up failed: %s" % e)
    finally:
        RUN["bringing_up"] = False


def ws_or_none():
    ws = RUN["ws"]
    if ws is None and obs_running():
        try:
            ws = connect_ws(wait=3)
        except RuntimeError:
            return None
    return ws


# ---------------------------------------------------------------- process CPU
def _cpu_seconds(text):
    # ps TIME: [[H:]M:]S.cc
    parts = text.strip().split(":")
    total = 0.0
    for part in parts:
        total = total * 60 + float(part)
    return total


def process_tree_cpu(root_pid):
    """Cumulative CPU seconds of root_pid plus all descendants."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,time="], capture_output=True,
                         text=True, timeout=10).stdout
    rows, kids = {}, {}
    for line in out.splitlines():
        try:
            pid, ppid, t = line.split(None, 2)
            rows[int(pid)] = _cpu_seconds(t)
            kids.setdefault(int(ppid), []).append(int(pid))
        except ValueError:
            continue
    total, stack, seen = 0.0, [root_pid], set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        total += rows.get(pid, 0.0)
        stack.extend(kids.get(pid, []))
    return total, len(seen)


# ---------------------------------------------------------------------- bench
def reserve_bench(seconds):
    """Atomically claim the single bench slot; None when one is already running."""
    with LOCK:
        if (RUN["bench"] or {}).get("state") == "running":
            return None
        RUN["bench"] = {"state": "running", "seconds": seconds, "started_at": time.time(),
                        "samples": []}
        return RUN["bench"]


def run_bench(seconds, bench=None):
    bench = bench or reserve_bench(seconds)
    if bench is None:
        return
    STATS.reset()
    try:
        if not read_text(p("secrets", "office.key")):
            raise RuntimeError("office key is not on the host")
        start_obs()
        ws = connect_ws()
        ensure_scene(ws)
        RUN["last_error"] = ""
        os.makedirs(p("bench"), exist_ok=True)
        ws.request("SetRecordDirectory", {"recordDirectory": p("bench")})
        time.sleep(8)  # let the browser source load and the page settle
        ws.request("StartRecord")
        time.sleep(1)
        if not ws.request("GetRecordStatus").get("outputActive"):
            raise RuntimeError("recording did not start (see obs-stdout.log)")
        t0 = time.time()
        pid = RUN["proc"].pid
        cpu0, _ = process_tree_cpu(pid)
        prev_cpu, prev_t = cpu0, t0
        first = ws.request("GetStats")
        while time.time() - t0 < seconds:
            time.sleep(5)
            st = ws.request("GetStats")
            cpu, nproc = process_tree_cpu(pid)
            now = time.time()
            bench["samples"].append({
                "t": round(now - t0, 1), "active_fps": st.get("activeFps"),
                "cpu_tree_pct": round((cpu - prev_cpu) / max(now - prev_t, 0.1) * 100, 1),
                "procs": nproc, "page": STATS.snapshot(window=10)})
            prev_cpu, prev_t = cpu, now
        last = ws.request("GetStats")
        cpu_end, _ = process_tree_cpu(pid)
        rec = ws.request("StopRecord")
        elapsed = time.time() - t0
        rendered = last.get("renderTotalFrames", 0) - first.get("renderTotalFrames", 0)
        skipped = last.get("renderSkippedFrames", 0) - first.get("renderSkippedFrames", 0)
        out_total = last.get("outputTotalFrames", 0) - first.get("outputTotalFrames", 0)
        out_skip = last.get("outputSkippedFrames", 0) - first.get("outputSkippedFrames", 0)
        fps = [s["active_fps"] for s in bench["samples"] if s["active_fps"] is not None]
        cpus = [s["cpu_tree_pct"] for s in bench["samples"]]
        page = STATS.snapshot(window=seconds)
        if not page["page_reports"]:
            raise RuntimeError("no page telemetry during the recording (%s)" % (
                page["last_error"] or "the Office page never reported"))
        bench.update({
            "state": "done", "elapsed_s": round(elapsed, 1),
            "renderer": page["renderer"], "page_fps_avg": page["page_fps"],
            "page_fps_min": page["page_fps_min"], "page_reports": page["page_reports"],
            "obs_fps_avg": round(sum(fps) / len(fps), 2) if fps else None,
            "obs_fps_min": min(fps) if fps else None,
            "render_skipped_pct": round(100.0 * skipped / rendered, 3) if rendered else None,
            "encoder_skipped_pct": round(100.0 * out_skip / out_total, 3) if out_total else None,
            "render_frames": rendered, "output_frames": out_total,
            "cpu_tree_avg_pct": round((cpu_end - cpu0) / max(elapsed, 0.1) * 100, 1),
            "cpu_tree_peak_pct": max(cpus) if cpus else None,
            "record_path": rec.get("outputPath"), "finished_at": time.time()})
    except Exception as e:  # noqa: BLE001 - reported verbatim in the result
        bench.update({"state": "failed", "error": str(e)[:400], "finished_at": time.time()})
        log("bench failed: %s" % e)
    atomic_json(p("bench.json"), bench)
    RUN["desired"] = "stopped"
    stop_obs()


def screenshot():
    ws = ws_or_none()
    if ws is None:
        raise RuntimeError("OBS is not running")
    cfg = settings()
    data = ws.request("GetSourceScreenshot", {
        "sourceName": SCENE, "imageFormat": "png",
        "imageWidth": cfg["width"], "imageHeight": cfg["height"]})
    raw = data["imageData"].split(",", 1)[1]
    os.makedirs(p("shots"), exist_ok=True)
    path = p("shots", "shot-%d.png" % int(time.time()))
    with open(path, "wb") as f:
        f.write(base64.b64decode(raw))
    return path


# ------------------------------------------------------------------ state file
def current_state():
    inst = {}
    try:
        with open(p("install.json")) as f:
            inst = json.load(f)
    except (OSError, ValueError):
        pass
    if not os.access(OBS_BIN, os.X_OK):
        state = "installing" if inst.get("phase") not in (None, "installed", "failed") else "not_installed"
        if inst.get("phase") == "failed":
            state = "setup_error"
    elif RUN["desired"] == "stopped" and not obs_running():
        state = "stopped"
    elif not obs_running():
        state = "starting"
    else:
        state = "running"
    bench = RUN["bench"] or {}
    return {"state": state, "updated_at": int(time.time()), "pid": os.getpid(),
            "obs": {"running": obs_running(), "restarts": RUN["restarts"],
                    "uptime_s": int(time.time() - RUN["started_at"]) if obs_running() else 0},
            "page": STATS.snapshot(), "install": inst,
            "bench": {"state": bench.get("state")} if bench else None,
            "error": RUN["last_error"] or inst.get("error") or ""}


def supervisor():
    last_state = 0.0
    while True:
        try:
            with LOCK:
                if RUN["desired"] in ("running", "bench") and not obs_running() and \
                        os.access(OBS_BIN, os.X_OK):
                    if RUN["proc"] is not None:
                        RUN["restarts"] += 1
                        log("OBS died (rc=%s), restarting" % RUN["proc"].poll())
                    threading.Thread(target=bring_up, daemon=True).start()
            if time.time() - last_state >= STATE_EVERY_S:
                atomic_json(p("state.json"), current_state())
                last_state = time.time()
        except Exception as e:  # noqa: BLE001
            log("supervisor: %s" % e)
        time.sleep(2)


# ---------------------------------------------------------------- control API
class Control(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):
        pass

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        if secrets.compare_digest(self.headers.get("X-Aw-Token", ""), control_token()):
            return True
        self._reply(401, {"error": "bad token"})
        return False

    def do_GET(self):
        if not self._auth():
            return
        if self.path == "/state":
            return self._reply(200, current_state())
        if self.path == "/bench":
            return self._reply(200, RUN["bench"] or {"state": "none"})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        if not self._auth():
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._reply(400, {"error": "bad json"})
        try:
            if self.path == "/obs/start":
                RUN["desired"] = "running"
                threading.Thread(target=bring_up, daemon=True).start()
                return self._reply(202, {"ok": True})
            if self.path == "/obs/stop":
                RUN["desired"] = "stopped"
                stop_obs()
                return self._reply(200, {"ok": True})
            if self.path == "/bench/start":
                seconds = max(10, min(int(body.get("seconds", 120)), 600))
                bench = reserve_bench(seconds)
                if bench is None:
                    return self._reply(409, {"error": "bench already running"})
                RUN["desired"] = "bench"
                threading.Thread(target=run_bench, args=(seconds, bench), daemon=True).start()
                return self._reply(202, {"ok": True, "seconds": seconds})
            if self.path == "/screenshot":
                return self._reply(200, {"path": screenshot()})
        except Exception as e:  # noqa: BLE001
            return self._reply(500, {"error": str(e)[:300]})
        self._reply(404, {"error": "not found"})


def main():
    os.makedirs(p("logs"), mode=0o700, exist_ok=True)
    os.makedirs(p("secrets"), mode=0o700, exist_ok=True)
    os.chmod(ROOT, 0o700)
    control_token()
    cfg = settings()

    def key():
        return read_text(p("secrets", "office.key"))

    relay_srv = relay.make_relay(STATS, cfg["office_base"], key, RELAY_PORT)
    page = "http://127.0.0.1:%d%s" % (RELAY_PORT, OFFICE_PATH)
    shell_srv = relay.make_shell(STATS, page, SHELL_PORT)
    ctl = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), Control)
    for srv in (relay_srv, shell_srv, ctl):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=supervisor, daemon=True).start()
    log("agent up pid=%d ports control=%d shell=%d relay=%d" % (
        os.getpid(), CONTROL_PORT, SHELL_PORT, RELAY_PORT))
    signal.signal(signal.SIGTERM, lambda *_: (stop_obs(), os._exit(0)))
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
