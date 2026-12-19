"""One OBS stream on the Mac: its own config root, ports, secrets and OBS
process, supervised by the single host agent.

Isolation is by ``CFFIXED_USER_HOME`` (an Apple mechanism, not an OBS feature):
OBS resolves ``~/Library/Application Support/obs-studio`` through the home it
is given, so each instance gets a private profile, scene, websocket config,
browser cache, crash sentinel and (in 3b) stream key. Stdlib only, Python 3.9.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit

import obs_ws
import relay
import ledger
import watchdog

STREAM_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
MAX_SLOTS = 8
ENCODER = "com.apple.videotoolbox.videoencoder.ave.avc"
DEFAULT_VIDEO = {"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 6000}
SCENE, SOURCE = "Page", "PageSource"
DEFAULT_SERVER = "rtmps://a.rtmps.youtube.com:443/live2"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")
STATE_RECENT_S = 30.0       # how long after a watchdog action a stream reads "retrying"
OBS_OBSERVATION_STALE_S = 20.0
COVER_AFTER_S = 45.0
OUTPUT_SETTLE_S = 15.0      # a StartStream this recent is still connecting: do not issue another


def valid_id(stream_id):
    return isinstance(stream_id, str) and bool(STREAM_ID_RE.match(stream_id))


def slot_ports(slot):
    """Slot 0 is the original Office layout; control (47810) is shared."""
    return {"shell": 47811 + 10 * slot, "relay": 47812 + 10 * slot, "ws": 4455 + slot}


def valid_server(server):
    """An rtmp(s) ingest URL, no credentials in it."""
    try:
        parts = urlsplit(server)
    except ValueError:
        return False
    return parts.scheme in ("rtmp", "rtmps") and bool(parts.hostname) and not parts.username \
        and not parts.query


def is_local_server(server):
    """True when the ingest is this Mac itself (a test sink), never YouTube."""
    try:
        return (urlsplit(server).hostname or "") in LOCAL_HOSTS
    except ValueError:
        return False


def split_page_url(page_url):
    """(upstream_base, path_with_query). Only http(s) pages are accepted."""
    parts = urlsplit(page_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("page_url must be an http(s) URL")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return "%s://%s" % (parts.scheme, parts.netloc), path


AUDIO_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def valid_audio_upstream(value):
    """https base URL, no path/query/fragment/credentials; plain http for loopback only."""
    try:
        parts = urlsplit(str(value))
        host = parts.hostname
    except ValueError:
        return False
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        return False
    if parts.path not in ("", "/"):
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in AUDIO_LOCAL_HOSTS)


def _write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def _atomic_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def pid_is_obs(pid, ws_port, obs_bin):
    """True when pid is a live OBS launched for this websocket port. By pid and
    command line only: never match OBS by name alone."""
    if not pid:
        return False
    try:
        out = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return obs_bin in out and "--websocket_port %d" % ws_port in out


class Stream:
    def __init__(self, root, obs_bin, cfg, log):
        self.root, self.obs_bin, self.log = root, obs_bin, log
        self.id = cfg["id"]
        self.slot = int(cfg["slot"])
        self.cfg = cfg
        self.ports = slot_ports(self.slot)
        self.dir = os.path.join(root, "streams", self.id)
        self.home = os.path.join(self.dir, "home")
        self.support = os.path.join(self.home, "Library", "Application Support", "obs-studio")
        self.stats = relay.Stats()
        self.lock = threading.RLock()
        self.proc = None            # Popen when we spawned it
        self.pid = 0                # also set when adopted
        self.ws = None
        self.desired = "stopped"
        self.started_at = 0.0
        self.last_error = ""
        self.bring_lock = threading.Lock()
        self.servers = []
        self.bound = False
        self.wd = watchdog.Watchdog(time.time())
        self.streaming = False      # the stream (not just OBS) is wanted
        self.takeover = False
        self.server = ""
        self.refusal = ""           # why the last start was refused: the stream's setup_error
        self.recovering = False     # a recover worker is queued or running
        self.hold = False           # supervisor must not relaunch (cap reached, or a recover in flight)
        self.auto_launch = False    # the launch in flight is AUTOMATIC (supervisor, /recover): a veto aborts it
        self.veto_hold = False      # the hold above was placed by a veto (only that one a lifted veto may clear)
        self.block_reason = ""      # why the last automatic restart was refused
        self.policy_fn = None       # set by the agent: the policy it enforces on this stream
        self.live = None            # last watchdog observation of the output
        self.watch_busy = threading.Lock()
        self.baseline = None        # GetStats at output start, for skipped-frame deltas
        self.applied = None         # fingerprint of the server+key OBS's output was started with
        self.output_lock = threading.Lock()   # one start_output at a time (relaunch path vs watchdog)
        self.output_started_at = 0.0
        self.reapply = False        # an explicit start asked for the session to be re-applied

    # ----------------------------------------------------------- paths/secrets
    def p(self, *parts):
        return os.path.join(self.dir, *parts)

    def ws_password(self):
        pw = _read_text(self.p("secrets", "ws.pass"))
        if not pw:
            pw = secrets.token_urlsafe(24)
            _write_private(self.p("secrets", "ws.pass"), pw)
        return pw

    def page_key(self):
        return _read_text(self.p("secrets", "page.key"))

    def has_page_key(self):
        return bool(self.page_key())

    def audio_base(self):
        """The second upstream for /api/apps/dj/*, "" when not configured."""
        up = self.cfg.get("audio_upstream")
        return str(up).rstrip("/") if up and valid_audio_upstream(up) else ""

    def audio_key(self):
        return _read_text(self.p("secrets", "audio.key"))

    def has_audio_key(self):
        return bool(self.audio_key())

    # ------------------------------------------------------- stream session
    # session.json = {"server": ..., "key": ...}, 0600 inside the 0700 dir. The
    # key reaches OBS only over the loopback websocket; it is never in argv, a
    # log line, status or an error (every stored error goes through redact()).
    def read_session(self):
        path = self.p("secrets", "session.json")
        try:
            os.chmod(path, 0o600)   # fs/upload does not promise a file mode
            with open(path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(d, dict) or not isinstance(d.get("key"), str) or not d["key"]:
            return None
        return d

    def key(self):
        d = self.read_session()
        return d["key"] if d else ""

    def has_key(self):
        return bool(self.key())

    def drop_session(self):
        try:
            os.unlink(self.p("secrets", "session.json"))
        except OSError:
            pass

    def key_mac(self, nonce):
        """HMAC of a caller-chosen nonce under the key: lets the app prove the
        Mac holds the vault's key without the key or a stable hash leaving."""
        k = self.key()
        if not k:
            return ""
        return hmac.new(k.encode(), str(nonce).encode(), hashlib.sha256).hexdigest()

    def redact(self, text):
        text = str(text)
        for k in (self.key(), self.page_key(), self.audio_key()):
            if k:
                text = text.replace(k, "[redacted]")
        return text

    def set_error(self, text):
        self.last_error = self.redact(text)[:300]

    def video(self):
        v = dict(DEFAULT_VIDEO)
        for k in v:
            if isinstance(self.cfg.get(k), int) and self.cfg[k] > 0:
                v[k] = self.cfg[k]
        return v

    # ------------------------------------------------------------- listeners
    def start_servers(self):
        """Bind the shell and relay on 127.0.0.1. A bind failure is this
        stream's setup_error, naming the port, not a crash of the agent."""
        base, path = split_page_url(self.cfg["page_url"])
        made = []
        for what, build in (("relay", lambda: relay.make_relay(
            self.stats, base, self.page_key, self.ports["relay"], self.audio_base(), self.audio_key)),
                            ("shell", lambda: relay.make_shell(
                                self.stats, "http://127.0.0.1:%d%s" % (self.ports["relay"], path), self.ports["shell"]))):
            try:
                made.append(build())
            except OSError as e:
                for srv in made:
                    srv.server_close()
                self.last_error = "cannot bind %s port %s on 127.0.0.1 for slot %d: %s" % (
                    what, self.ports[what], self.slot, e)
                self.log("stream %s: %s" % (self.id, self.last_error))
                return False
        relay_srv, shell_srv = made
        self.servers = [relay_srv, shell_srv]
        for srv in self.servers:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.bound = True
        return True

    def stop_servers(self):
        for srv in self.servers:
            try:
                srv.shutdown()
                srv.server_close()
            except OSError:
                pass
        self.servers, self.bound = [], False

    # ------------------------------------------------------------ OBS config
    def write_obs_config(self):
        """Pre-seed this stream's private OBS home: no wizard, no update
        prompt, websocket on this slot's port. Files OBS 33.0.3 reads."""
        v = self.video()
        sup = self.support
        os.makedirs(os.path.join(sup, "plugin_config", "obs-websocket"), exist_ok=True)
        _atomic_json(os.path.join(sup, "plugin_config", "obs-websocket", "config.json"),
                     {"alerts_enabled": False, "auth_required": True, "first_load": False,
                      "server_enabled": True, "server_password": self.ws_password(),
                      "server_port": self.ports["ws"]})
        prof = os.path.join(sup, "basic", "profiles", "aw")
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
                    "w": v["width"], "h": v["height"], "fps": v["fps"], "enc": ENCODER})
        _atomic_json(os.path.join(prof, "streamEncoder.json"),
                     {"bitrate": v["bitrate_kbps"], "rate_control": "CBR", "keyint_sec": 2,
                      "profile": "high", "bframes": False})
        os.makedirs(os.path.join(sup, "basic", "scenes"), exist_ok=True)
        body = (
            "[General]\nFirstRun=true\nMacOSPermissionsDialogLastShown=99\nConfirmOnExit=false\n"
            "EnableAutoUpdates=false\nPre19Defaults=false\nPre21Defaults=false\nPre23Defaults=false\nPre24.1Defaults=false\n\n"
            "[Basic]\nProfile=aw\nProfileDir=aw\nSceneCollection=aw\nSceneCollectionFile=aw\n\n"
            "[BasicWindow]\nWarnBeforeStartingStream=false\nWarnBeforeStoppingStream=false\n"
            "WarnBeforeStoppingRecord=false\nSysTrayEnabled=false\n")
        for name in ("global.ini", "user.ini"):
            with open(os.path.join(sup, name), "w") as f:
                f.write(body)

    def clear_crash_sentinel(self):
        shutil.rmtree(os.path.join(self.support, ".sentinel"), ignore_errors=True)

    # --------------------------------------------------------------- OBS life
    def alive(self):
        if self.proc is not None:
            return self.proc.poll() is None
        return pid_is_obs(self.pid, self.ports["ws"], self.obs_bin)

    def adopt(self):
        """After an agent restart, pick OBS back up by pid file + command line
        so an agent upgrade does not drop the stream."""
        try:
            pid = int(_read_text(self.p("obs.pid")) or 0)
        except ValueError:
            pid = 0
        if pid and pid_is_obs(pid, self.ports["ws"], self.obs_bin):
            self.pid, self.proc = pid, None
            self.started_at = time.time()
            self.desired = "running"
            self.log("stream %s: adopted OBS pid=%d" % (self.id, pid))
            return True
        return False

    def start_obs(self):
        with self.lock:
            if self.alive():
                return
            if not os.access(self.obs_bin, os.X_OK):
                self.last_error = "OBS is not installed"
                return
            if not self.bound:
                return
            self.write_obs_config()
            self.clear_crash_sentinel()
            os.makedirs(self.p("logs"), mode=0o700, exist_ok=True)
            out = open(self.p("logs", "obs-stdout.log"), "a")
            env = dict(os.environ, CFFIXED_USER_HOME=self.home)
            # The password never goes on argv (it would show in ps): it is only
            # in the seeded websocket config inside the private home.
            self.proc = subprocess.Popen(
                [self.obs_bin, "--multi", "--disable-updater", "--disable-missing-files-check",
                 "--collection", "aw", "--profile", "aw", "--scene", SCENE,
                 "--websocket_port", str(self.ports["ws"])],
                env=env, stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
            self.pid = self.proc.pid
            _write_private(self.p("obs.pid"), str(self.pid))
            self.started_at = time.time()
            self.ws = None
            self.wd.reset(self.started_at)
            self.live = None
            self.applied = None
            self.log("stream %s: OBS started pid=%d" % (self.id, self.pid))

    def stop_obs(self, timeout=15):
        """Stop this stream's OBS by pid; never by name."""
        with self.lock:
            if self.ws:
                self.ws.close()
                self.ws = None
            pid = self.pid
            if self.alive() and pid:
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
                end = time.time() + timeout
                while self.alive() and time.time() < end:
                    time.sleep(0.3)
                if self.alive():
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass
            if self.proc is not None:
                try:
                    self.proc.wait(timeout=5)
                except subprocess.SubprocessError:
                    pass
            self.proc, self.pid = None, 0
            try:
                os.unlink(self.p("obs.pid"))
            except OSError:
                pass
            self.log("stream %s: OBS stopped" % self.id)

    def connect_ws(self, wait=45):
        end = time.time() + wait
        last = None
        while time.time() < end:
            if not self.alive():
                raise RuntimeError("OBS exited while starting")
            try:
                events = obs_ws.EVENT_INPUT_VOLUME_METERS if self.cfg.get("audio") == "page" else 0
                ws = obs_ws.ObsWs(port=self.ports["ws"], password=self.ws_password(), events=events).connect()
                self.ws = ws
                return ws
            except (OSError, obs_ws.ObsWsError, ValueError) as e:
                last = e
                time.sleep(1.5)
        raise RuntimeError("obs-websocket not reachable on %d: %s" % (self.ports["ws"], last))

    def ensure_scene(self, ws):
        v = self.video()
        scenes = [s["sceneName"] for s in ws.request("GetSceneList").get("scenes", [])]
        if SCENE not in scenes:
            ws.request("CreateScene", {"sceneName": SCENE})
        inputs = [i["inputName"] for i in ws.request("GetInputList").get("inputs", [])]
        isettings = {"url": "http://127.0.0.1:%d/" % self.ports["shell"],
                     "width": v["width"], "height": v["height"], "fps_custom": True,
                     "fps": v["fps"], "reroute_audio": self.cfg.get("audio") == "page",
                     "shutdown": False, "restart_when_active": False}
        if SOURCE not in inputs:
            ws.request("CreateInput", {"sceneName": SCENE, "inputName": SOURCE,
                                       "inputKind": "browser_source",
                                       "inputSettings": isettings, "sceneItemEnabled": True})
        else:
            ws.request("SetInputSettings", {"inputName": SOURCE, "inputSettings": isettings,
                                            "overlay": True})
        ws.request("SetCurrentProgramScene", {"sceneName": SCENE})

    def ws_or_none(self):
        if self.ws is None and self.alive():
            try:
                return self.connect_ws(wait=3)
            except RuntimeError:
                return None
        return self.ws

    def screenshot(self):
        ws = self.ws_or_none()
        if ws is None:
            raise RuntimeError("OBS is not running for stream %s" % self.id)
        v = self.video()
        data = ws.request("GetSourceScreenshot", {
            "sourceName": SCENE, "imageFormat": "png",
            "imageWidth": v["width"], "imageHeight": v["height"]})
        import base64
        raw = data["imageData"].split(",", 1)[1]
        os.makedirs(self.p("shots"), exist_ok=True)
        path = self.p("shots", "shot-%d.png" % int(time.time()))
        with open(path, "wb") as f:
            f.write(base64.b64decode(raw))
        return path

    # --------------------------------------------------------- stream output
    def apply_service(self, ws, server):
        """Hand the ingest URL and key to OBS over the loopback websocket."""
        ws.request("SetStreamServiceSettings", {
            "streamServiceType": "rtmp_custom",
            "streamServiceSettings": {"server": server, "key": self.key(), "use_auth": False}})

    def start_output(self):
        """Point OBS at the session's ingest and start the output. Idempotent.
        OBS refuses new service settings while the output runs, so a changed
        session (a rotated key) stops the output first and only then applies
        it: the output never claims settings it was not started with."""
        with self.output_lock:
            return self._start_output()

    def _start_output(self):
        ws = self.ws_or_none()
        sess = self.read_session()
        if ws is None or sess is None:
            return False
        server = self.server or sess.get("server") or DEFAULT_SERVER
        fp = hashlib.sha256(("%s\n%s" % (server, sess["key"])).encode()).hexdigest()
        force, self.reapply = self.reapply, False
        try:
            status = ws.request("GetStreamStatus")
            if (not status.get("outputActive") and self.applied == fp
                    and time.time() - self.output_started_at < OUTPUT_SETTLE_S):
                return True         # another caller just issued StartStream: it is still connecting
            if status.get("outputActive"):
                if self.applied == fp or (self.applied is None and not force):
                    self.applied = fp       # an adopted OBS: trust what it was started with
                    return True
                ws.request("StopStream")
                end = time.time() + 10
                while ws.request("GetStreamStatus").get("outputActive"):
                    if time.time() > end:
                        raise obs_ws.ObsWsError("output did not stop to take the new session")
                    time.sleep(0.5)
            self.apply_service(ws, server)
            ws.request("StartStream")
            self.output_started_at = time.time()
            self.applied = fp
            self.baseline = ws.request("GetStats")
            return True
        except obs_ws.ObsWsError as e:
            self.set_error("StartStream failed: %s" % e)
            return False

    def stop_output(self):
        ws = self.ws_or_none()
        if ws is not None:
            try:
                if ws.request("GetStreamStatus").get("outputActive"):
                    ws.request("StopStream")
            except obs_ws.ObsWsError as e:
                self.set_error("StopStream failed: %s" % e)

    def refresh_source(self):
        ws = self.ws_or_none()
        if ws is not None:
            ws.request("PressInputPropertiesButton", {"inputName": SOURCE, "propertyName": "refreshnocache"})

    def restart_stamps(self):
        return ledger.load(self.p("restarts.json"))

    def note_auto_restart(self, now):
        """Record one AUTOMATIC restart of this stream's OBS in the persisted ledger."""
        ledger.save(self.p("restarts.json"), ledger.add(self.restart_stamps(), now))

    def persist_desired(self):
        if self.streaming:
            _atomic_json(self.p("desired.json"), {"streaming": True, "takeover": self.takeover,
                                                  "server": self.server})
        else:
            try:
                os.unlink(self.p("desired.json"))
            except OSError:
                pass

    def resume_if_streaming(self):
        """After an agent restart that adopted a live OBS: keep streaming."""
        try:
            with open(self.p("desired.json")) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return False
        if d.get("streaming") and self.has_key() and (self.alive() or self.cfg.get("autostart")):
            self.streaming, self.takeover, self.server = True, bool(d.get("takeover")), d.get("server") or ""
            self.desired = "streaming"
            return True
        return False

    # ------------------------------------------------------------------ state
    def page_covered(self):
        return self.stats.snapshot(window=COVER_AFTER_S)["page_reports"] == 0

    def stream_state(self, now=None):
        now = time.time() if now is None else now
        if not self.bound or self.refusal:
            return "setup_error"
        if not self.streaming:
            if not self.alive():
                return "starting" if self.desired not in ("stopped",) else "stopped"
            return "running"
        if not self.alive():
            return "retrying" if self.wd.restarts else "starting"
        o = self.live
        if o is None or now - o["at"] > OBS_OBSERVATION_STALE_S:
            return "retrying" if self.wd.restarts or o else "starting"
        if o["reconnecting"] or now - self.wd.last_action_at < STATE_RECENT_S and self.wd.last_action:
            return "retrying"
        if not o["active"]:
            return "starting"
        if self.page_covered():
            return "covered"
        if now - self.wd.bytes_changed_at >= watchdog.BYTES_FLAT_S:
            return "retrying"
        if self.wd.silent:
            return "silent"
        return "sending"

    def state(self):
        return self.stream_state()

    def snapshot(self):
        now = time.time()
        return {"state": self.state(), "slot": self.slot, "ports": self.ports,
                "obs": {"running": self.alive(), "pid": self.pid, "restarts": self.wd.restarts,
                        "uptime_s": int(now - self.started_at) if self.alive() else 0},
                "page": self.stats.snapshot(), "page_key": self.has_page_key(),
                "audio_upstream": self.audio_base(), "audio_key": self.has_audio_key() if self.audio_base() else None,
                "key_delivered": self.has_key(), "streaming": self.streaming,
                "takeover": self.takeover, "watchdog": {
                    "last_action": self.wd.last_action,
                    "last_action_age_s": int(now - self.wd.last_action_at) if self.wd.last_action else None,
                    "next_restart_in_s": max(0, int(self.wd.next_restart_at - now))},
                "audio": {"mode": self.cfg.get("audio", "off"), "silent": self.wd.silent},
                "intended": bool(self.streaming), "monitor": self.cfg.get("monitor", True),
                "restarts_last_hour": ledger.count(self.restart_stamps(), now),
                "auto_restart_blocked": self.block_reason,
                "policy": self.policy_fn() if self.policy_fn else None,
                "error": self.last_error}
