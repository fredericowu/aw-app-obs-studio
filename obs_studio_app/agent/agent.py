#!/usr/bin/env python3
"""aw-obs-studio host agent. Stdlib only, Python 3.9 (the Mac's /usr/bin/python3).

One launchd LaunchAgent in the logged-in GUI session supervises one OBS
instance per stream (see streams.py), each with its own config root, ports
and secrets. It also serves the control API the app talks to over remote-host
exec (127.0.0.1 only) and writes the state file the app reads. Nothing here
listens on a non-loopback address.
"""
import json
import os
import hashlib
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
import ledger
import streams as streams_mod  # noqa: E402
import watchdog  # noqa: E402

AGENT_VERSION = 7
ROOT = os.path.expanduser("~/.aw-obs-studio")
OBS_APP = os.path.join(ROOT, "OBS.app")
OBS_BIN = os.path.join(OBS_APP, "Contents", "MacOS", "OBS")
CONTROL_PORT = 47810
STATE_EVERY_S = 10
DEFAULT_MAX_STREAMS = 2
PAGE_WAIT_S = 45

LOCK = threading.RLock()
BRINGUP = threading.Lock()   # one OBS bring-up at a time, host-wide
STREAMS = {}
HOST = {"bench": None}


def p(*parts):
    return os.path.join(ROOT, *parts)


def log(msg):
    os.makedirs(p("logs"), exist_ok=True)
    with open(p("logs", "agent.log"), "a") as f:
        f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg))


read_text = streams_mod._read_text
write_private = streams_mod._write_private
atomic_json = streams_mod._atomic_json


def settings():
    # no default for auto_restart: a policy never delivered is unknown, and unknown vetoes
    cfg = {"max_streams": DEFAULT_MAX_STREAMS, "auto_restart": None,
           "restart_cap_per_hour": ledger.DEFAULT_CAP}
    try:
        with open(p("agent.json")) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


MONITOR_OFF = ledger.MONITOR_OFF
FLAGS = ("monitor", "auto_restart")      # per-stream policy flags: change live, never part of the spec


def veto_reason(s):
    return ledger.veto(settings(), s.cfg)


def note_block(s, why):
    if why and s.block_reason != why:
        log("stream %s: automatic action refused: %s" % (s.id, why))
    if why in ledger.VETO_REASONS:
        show_veto(s, why)
    else:
        s.block_reason = why


def auto_restart_gate(s, now):
    """May ONE more automatic restart of ``s`` happen now? One answer for the
    watchdog's RESTART_OBS, the supervisor's relaunch of a dead OBS and the
    monitor's /recover. Two layers: the VETO (global switch, the stream's own
    flags, a policy never delivered) and the CAP (rolling hour over the persisted
    ledger). The reason is kept on the stream so the snapshot (and so the monitor)
    can say why nothing was restarted."""
    why = veto_reason(s)
    if why:
        note_block(s, why)
        return False, why
    cfg = settings()
    ok, why = ledger.allowed(s.restart_stamps(), now, True,
                             int(cfg.get("restart_cap_per_hour", ledger.DEFAULT_CAP)))
    note_block(s, "" if ok else why)
    return ok, why


def show_veto(s, why):
    """Display a veto reason, but never over the reason of a cap/recover hold: the
    cause of that hold stays what it was (``policy.veto`` carries the veto)."""
    if not s.hold or s.veto_hold:
        s.block_reason = why


def place_veto_hold(s, why):
    """Hold ``s`` because a veto applies. Only a hold placed here is marked as a veto's:
    a stream already held by the cap (or a recover) keeps that cause, whatever the
    displayed ``block_reason`` says, so lifting the veto cannot release it."""
    if not s.hold:
        s.hold, s.veto_hold = True, True
    show_veto(s, why)


def clear_hold(s):
    s.hold, s.veto_hold, s.block_reason = False, False, ""


def apply_policy_change(s):
    """A flag or the global switch changed: hold what a veto now forbids, and lift
    ONLY the hold a veto placed (never a cap hold, never during a recover)."""
    why = veto_reason(s)
    if why:
        if not s.alive():          # cancel a relaunch already authorised (restart backoff)
            place_veto_hold(s, why)
        else:
            show_veto(s, why)
    elif s.veto_hold and not s.recovering:
        # A relaunch after this lift is a deferred revive/relaunch the veto postponed. It is
        # deliberately not a recovery, so it writes no ledger entry.
        clear_hold(s)
    elif s.block_reason in ledger.VETO_REASONS and not s.hold:
        s.block_reason = ""


def stream_policy(s):
    cfg, why = settings(), veto_reason(s)
    return {"veto": why, "auto_restart_enforced": not why,
            "stream_auto_restart": s.cfg.get("auto_restart", True) is not False,
            "monitor": s.cfg.get("monitor", True) is not False,
            "global_auto_restart": cfg.get("auto_restart"),
            "restart_cap_per_hour": int(cfg.get("restart_cap_per_hour", ledger.DEFAULT_CAP))}


def control_token():
    tok = read_text(p("secrets", "control.token"))
    if not tok:
        tok = secrets.token_urlsafe(24)
        write_private(p("secrets", "control.token"), tok)
    return tok


# ----------------------------------------------------------------- registry
def new_stream(cfg):
    s = streams_mod.Stream(ROOT, OBS_BIN, cfg, log)
    s.policy_fn = lambda: stream_policy(s)
    return s


def validate_cfg(body, existing=None):
    """Return a normalised stream config or raise ValueError. The id lands in
    paths, so it is validated here as well as in the app."""
    sid = body.get("id")
    if not streams_mod.valid_id(sid):
        raise ValueError("stream id must match ^[a-z][a-z0-9-]{1,23}$")
    streams_mod.split_page_url(str(body.get("page_url") or ""))
    cfg = {"id": sid, "page_url": body["page_url"],
           "audio": body.get("audio") if body.get("audio") in ("off", "page") else "off",
           "autostart": bool(body.get("autostart", False))}
    for flag in FLAGS:
        # an omitted flag keeps the stored value: a push that drops the key must not
        # silently turn recovery back on
        v = body.get(flag, (existing or {}).get(flag, True))
        if not isinstance(v, bool):
            raise ValueError("%s must be true or false" % flag)
        cfg[flag] = v
    up = body.get("audio_upstream")
    if up:
        if not streams_mod.valid_audio_upstream(up):
            raise ValueError("audio_upstream must be an https base URL with no path, query or credentials")
        cfg["audio_upstream"] = str(up).rstrip("/")
    for k in ("width", "height", "fps", "bitrate_kbps"):
        v = body.get(k)
        if v is not None:
            if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise ValueError("%s must be a positive integer" % k)
            cfg[k] = v
    slot = body.get("slot")
    if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < streams_mod.MAX_SLOTS:
        raise ValueError("slot must be an integer 0-%d" % (streams_mod.MAX_SLOTS - 1))
    taken = {s.slot: s.id for s in STREAMS.values() if s.id != sid}
    if slot in taken:
        raise ValueError("slot %d is already used by stream %s" % (slot, taken[slot]))
    cfg["slot"] = slot
    return cfg


def save_stream(cfg):
    os.makedirs(p("streams", cfg["id"], "secrets"), mode=0o700, exist_ok=True)
    os.chmod(p("streams", cfg["id"]), 0o700)
    atomic_json(p("streams", cfg["id"], "stream.json"), cfg)


def load_streams():
    base = p("streams")
    for sid in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        try:
            with open(os.path.join(base, sid, "stream.json")) as f:
                cfg = json.load(f)
            if cfg.get("id") != sid or not streams_mod.valid_id(sid):
                raise ValueError("id does not match its directory")
            s = new_stream(cfg)
        except (OSError, ValueError, KeyError) as e:
            log("stream dir %s skipped: %s" % (sid, e))
            continue
        s.start_servers()
        s.adopt()
        s.resume_if_streaming()    # also with no OBS to adopt (reboot): an autostart stream regains its intent
        why = veto_reason(s)
        if s.streaming and not s.alive() and why:
            place_veto_hold(s, why)   # keep the intent, but do not revive OBS under a veto
            log("stream %s: not revived at load: %s" % (sid, why))
        STREAMS[sid] = s


def add_stream(body):
    with LOCK:
        old = STREAMS.get(body.get("id"))
        cfg = validate_cfg(body, old.cfg if old is not None else None)
        if old is not None and old.bound:
            # the flags only gate the restart policy, so they change live (also while it
            # runs, and an older stream.json without a key counts as true)
            rest = lambda c: {k: v for k, v in c.items() if k not in FLAGS}  # noqa: E731
            if rest(cfg) == rest(old.cfg):
                changed = {k: cfg[k] for k in FLAGS if cfg[k] != old.cfg.get(k, True)}
                if changed:
                    save_stream({**old.cfg, **changed})   # persist first: a failed save changes nothing live
                    old.cfg.update(changed)
                    apply_policy_change(old)
                    log("stream %s: policy %s" % (old.id, changed))
                return old  # re-asserting the registry's spec is a no-op, also while it runs
        if old is not None:
            if old.alive():
                raise ValueError("stream %s is running; stop it before changing it" % cfg["id"])
            old.stop_servers()
        save_stream(cfg)
        s = new_stream(cfg)
        s.start_servers()
        STREAMS[cfg["id"]] = s
        return s


def remove_stream(sid):
    with LOCK:
        s = STREAMS.get(sid)
        if s is None:
            raise KeyError(sid)
        if s.alive():
            raise ValueError("stream %s is running; stop it first" % sid)
        b = HOST["bench"] or {}
        if b.get("state") == "running" and sid in b.get("streams", []):
            raise ValueError("stream %s is part of a running bench" % sid)
        s.stop_servers()
        del STREAMS[sid]
        shutil.rmtree(p("streams", sid), ignore_errors=True)


def get_stream(sid):
    s = STREAMS.get(sid)
    if s is None:
        raise KeyError(sid)
    return s


def running_count():
    return sum(1 for s in STREAMS.values() if s.alive())


# ------------------------------------------------------------------ OBS life
def wait_for_page(s, timeout=None):
    end = time.time() + (PAGE_WAIT_S if timeout is None else timeout)
    while time.time() < end:
        if s.stats.snapshot(window=PAGE_WAIT_S)["page_reports"] > 0:
            return True
        time.sleep(1)
    return False


def bring_up(s, automatic=False):
    """Start this stream's OBS (one bring-up at a time host-wide), wait for its
    websocket and make sure the scene exists. Idempotent and blocking: a second
    caller waits for the first and then finds OBS already up."""
    with s.bring_lock:
        try:
            with BRINGUP:
                # ``automatic`` is the launch's origin, fixed when its worker was created (a policy toggle must not
                # turn a queued automatic launch into an explicit one). It may have waited here behind another stream's bring-up:
                # recheck the veto now that it is this one's turn (an explicit Start is exempt).
                if automatic and veto_reason(s):
                    note_block(s, veto_reason(s))
                    log("stream %s: automatic launch aborted by a veto" % s.id)
                    return
                if not s.alive() and running_count() >= settings()["max_streams"]:
                    raise RuntimeError("max_streams (%d) reached" % settings()["max_streams"])
                s.start_obs()
                s.ensure_scene(s.ws if (s.ws is not None and s.alive()) else s.connect_ws())
                # Hold the host-wide lock until this page has actually rendered:
                # a second OBS started while the first one's browser is still
                # initialising comes up with a Browser Source that never loads
                # (measured on the Mac mini; started 30 s apart both work).
                if not wait_for_page(s):
                    s.last_error = "the page did not report within %ds of OBS starting" % PAGE_WAIT_S
                else:
                    s.last_error = ""
        except Exception as e:  # noqa: BLE001
            s.last_error = str(e)[:300]
            log("stream %s: bring_up failed: %s" % (s.id, e))


# ------------------------------------------------------------- stream session
def key_fingerprint(key):
    return hashlib.sha256(key.encode()).hexdigest()


def same_key_elsewhere(s):
    """Another stream whose delivered key equals this one's, or None. The keys
    are compared on the Mac and never leave it: one key, one encoder."""
    mine = s.key()
    if not mine:
        return None
    fp = key_fingerprint(mine)
    for o in STREAMS.values():
        if o.id != s.id and o.has_key() and key_fingerprint(o.key()) == fp:
            return o.id
    return None


def start_stream(s, body):
    """Validate and begin streaming ``s``. Refusals are the stream's
    setup_error and come back as ValueError (HTTP 400), never silently."""
    with LOCK:
        sess = s.read_session()
        if sess is None:
            s.refusal = "no stream key has been delivered to this stream (run obs_start so the app delivers it)"
            raise ValueError(s.refusal)
        server = body.get("server") or sess.get("server") or streams_mod.DEFAULT_SERVER
        if not streams_mod.valid_server(server):
            s.refusal = "ingest server must be an rtmp:// or rtmps:// URL without credentials"
            raise ValueError(s.refusal)
        takeover = bool(body.get("takeover"))
        if not streams_mod.is_local_server(server) and not takeover:
            s.refusal = ("refusing to send to a real ingest without takeover=true: another streamer may "
                         "own this key and this app never stops it for you")
            raise ValueError(s.refusal)
        b = HOST["bench"] or {}
        if b.get("state") == "running" and s.id in b.get("streams", []):
            raise ValueError("stream %s is part of a running bench: wait for it to finish" % s.id)
        clash = same_key_elsewhere(s)
        if clash:
            s.drop_session()
            s.refusal = "this stream's key is the same as stream '%s': one key, one encoder" % clash
            raise ValueError(s.refusal)
        if not s.alive() and running_count() >= settings()["max_streams"]:
            s.refusal = "max_streams (%d) reached" % settings()["max_streams"]
            raise ValueError(s.refusal)
        s.refusal, s.last_error = "", ""
        clear_hold(s)
        s.reapply = True      # an explicit start re-applies the session to a running output
        s.streaming, s.takeover, s.server = True, takeover, server
        s.desired = "streaming"
        s.wd.reset(time.time())
        s.persist_desired()
    threading.Thread(target=bring_up_and_stream, args=(s,), daemon=True).start()


def stop_stream(s):
    with LOCK:
        s.streaming, s.takeover, s.refusal = False, False, ""
        clear_hold(s)
        s.desired = "stopped"
        s.persist_desired()
    try:
        s.stop_output()
        time.sleep(1)
    finally:      # a hung websocket must never leave OBS (and the broadcast) running
        s.stop_obs()
        s.live = None


def recover_stream(s):
    """Restart ONE stream's OBS because the monitor judged it unhealthy. Acts only on
    a stream that is intended to run (an explicit Start wrote desired.json), counts
    against the same ledger and cap as the watchdog, and changes none of
    streaming/takeover/session/desired.json: a Stop during the recover wins, because
    it clears ``streaming`` and the bring-up below then shuts OBS down again.
    Raises ValueError (HTTP 400) with the refusal."""
    with LOCK:
        if not s.streaming:
            raise ValueError("stream %s is not intended to run: not recovering it" % s.id)
        if s.recovering:
            raise ValueError("stream %s is already being recovered" % s.id)
        ok, why = auto_restart_gate(s, time.time())
        if not ok:
            raise ValueError("not restarting stream %s: %s" % (s.id, why))
        s.hold = True              # the supervisor must not race the relaunch
        s.recovering = True        # reserved under LOCK, before the worker exists
        s.note_auto_restart(time.time())
    threading.Thread(target=_recover_run, args=(s,), daemon=True).start()


def _recover_run(s):
    try:
        if veto_reason(s):          # a veto arrived between the request and this worker
            return
        s.stop_obs()
        s.live = None
        s.wd.note_restart(time.time())
        s.wd.next_restart_at = 0.0
        s.reapply = True
        bring_up(s, True)
        if not s.streaming:        # stopped while we were bringing it up: the Stop wins
            s.stop_obs()
        elif veto_reason(s):       # a veto arrived during the bring-up (e.g. while the page loaded)
            pass
        elif s.alive() and s.ws is not None:
            s.start_output()
    except Exception as e:  # noqa: BLE001
        s.set_error("recover failed: %s" % e)
    finally:
        s.hold = False
        s.recovering = False
        why = veto_reason(s)
        if why and not s.alive():   # do not leave a dead, vetoed stream for the pid-0 launch path
            place_veto_hold(s, why)


def bring_up_and_stream(s, automatic=False):
    bring_up(s, automatic)
    if automatic and veto_reason(s):
        if not s.alive():
            place_veto_hold(s, veto_reason(s))
        return
    if s.streaming and s.alive() and s.ws is not None:
        s.start_output()


def key_check(s, nonce):
    return {"present": s.has_key(), "mac": s.key_mac(nonce)}


NO_ACCESS_ERROR = ("the page key has no role in The AW Office, so the scene is empty: give the key a "
                   "role in Settings, The AW Office, access (runbook add-a-stream)")
AUDIO_PATH_MARKS = ("/apps/dj/", "/dj.js", "/api/dj", "/vendor/hls")


def _is_audio_path(path):
    return any(m in path for m in AUDIO_PATH_MARKS)


def verify(s, sample_s=3.0):
    """Layers 1-3 of the four verification layers, each reported on its own.
    Layer 4 (the YouTube watch page) is the app's job: the agent has no view of
    it. Nothing is reported ok by default."""
    now = time.time()
    v = s.video()
    out = {"stream": s.id, "state": s.state(),
           "process": {"ok": s.alive(), "pid": s.pid, "restarts": s.wd.restarts,
                       "uptime_s": int(now - s.started_at) if s.alive() else 0}}
    ws_layer = {"ok": False, "error": ""}
    try:
        ws = s.ws_or_none()
        if ws is None:
            raise RuntimeError("obs-websocket is not reachable")
        t0 = process_table()
        a = ws.request("GetStreamStatus")
        time.sleep(sample_s)
        b = ws.request("GetStreamStatus")
        stats = ws.request("GetStats")
        t1 = process_table()
        cpu0, _, _ = tree_stats(t0, s.pid)
        cpu1, rss, nproc = tree_stats(t1, s.pid)
        base = s.baseline or {}

        def delta(k):
            return stats.get(k, 0) - base.get(k, 0)
        rt, ot = delta("renderTotalFrames"), delta("outputTotalFrames")
        advancing = (b.get("outputBytes") or 0) > (a.get("outputBytes") or 0)
        ws_layer.update({
            "stream_active": bool(b.get("outputActive")), "reconnecting": bool(b.get("outputReconnecting")),
            "bytes_advancing": advancing, "active_fps": stats.get("activeFps"),
            "render_skipped_pct": _pct(delta("renderSkippedFrames"), rt),
            "encoder_skipped_pct": _pct(delta("outputSkippedFrames"), ot),
            "cpu_tree_pct": round((cpu1 - cpu0) / max(sample_s, 0.1) * 100, 1), "rss_mb": rss, "procs": nproc})
        ws_layer["ok"] = bool(
            ws_layer["stream_active"] and not ws_layer["reconnecting"] and advancing
            and (stats.get("activeFps") or 0) >= v["fps"] - 0.5
            and (ws_layer["render_skipped_pct"] or 0) < 1.0 and (ws_layer["encoder_skipped_pct"] or 0) < 0.5)
    except Exception as e:  # noqa: BLE001 - reported, not swallowed
        ws_layer["error"] = s.redact(e)[:200]
    out["websocket"] = ws_layer
    page = s.stats.snapshot(window=30)
    renderer = page["renderer"] or ""
    # fps alone is not proof of a working page: a page that 403s its own assets or sits on
    # CONNECTING still renders ~30 fps of an empty scene. Needs real upstream traffic.
    conn = page["conn_state"]
    stuck = conn in ("connecting", "reconnecting", "unreachable", "unconfigured")
    # the Office draws an empty scene (30 fps, HTTP 200) when the page key has no role there
    no_access = conn == "no-access"
    # since this page load, not a sliding window: a page may load once and then only animate
    upstream_ok = page["upstream_ok_total"] > 0
    out["page"] = {"ok": bool(page["page_reports"] and "swiftshader" not in renderer.lower()
                              and (page["page_fps"] or 0) >= v["fps"] - 1
                              and upstream_ok and not stuck and not no_access),
                   "heartbeat_age_s": page["last_report_age_s"], "renderer": renderer,
                   "page_fps": page["page_fps"], "shell_ping_age_s": page["shell_ping_age_s"],
                   "upstream_ok": page["upstream_ok"], "upstream_ok_total": page["upstream_ok_total"],
                   "upstream_bad": page["upstream_bad"],
                   "last_error": page["last_error"], "conn_state": conn,
                   "last_ok_age_s": page.get("last_ok_age_s"),
                   "covered": s.page_covered(),
                   "blocked_paths": [x for x in (page.get("denied_paths") or []) if not _is_audio_path(x)],
                   "rejected_paths": [x for x in (page.get("rejected_paths") or []) if not _is_audio_path(x)]}
    if no_access:
        out["page"]["error"] = NO_ACCESS_ERROR
    elif not upstream_ok:
        out["page"]["error"] = "page has no successful upstream request (%s)" % (page["last_error"] or "none seen")
    elif stuck:
        out["page"]["error"] = "page pill is %s, not live" % conn.upper()
    if out["page"]["blocked_paths"]:
        # a 403 on a page asset is a scope gap, not a broken page: name the paths and the fix
        out["page"]["warning"] = ("upstream returned 403 for %s. Check the scope attached to this "
                                  "stream's page key and compare the denied paths with the Office "
                                  "paths managed by `aw-workspace-cli obs-studio ensure-scope` "
                                  "(runbook add-a-stream)" % ", ".join(out["page"]["blocked_paths"][:4]))
        if out["page"]["ok"] is False and "error" in out["page"]:
            out["page"]["error"] += "; " + out["page"]["warning"]
    # A scope that 403s the page's audio paths (the DJ HLS playlist) leaves it mute with every
    # other layer green: name it as its own failing layer instead of silent audio.
    audio_on = s.cfg.get("audio", "off") == "page"
    # only the audio paths: other 403s (e.g. /reload.js) show in page.upstream_bad, not here
    blocked = [x for x in (page.get("denied_paths") or []) if _is_audio_path(x)] if audio_on else []
    rejected = list(page.get("rejected_paths") or []) if audio_on else []  # any 401: the key itself
    # the second upstream (DJ audio) has its own key: its refusals are named as the audio key's
    a_base = s.audio_base()
    a_blocked = list(page.get("audio_denied_paths") or []) if audio_on and a_base else []
    a_rejected = list(page.get("audio_rejected_paths") or []) if audio_on and a_base else []
    a_missing = bool(audio_on and a_base and not s.has_audio_key())
    out["audio"] = {"mode": s.cfg.get("audio", "off"), "silent": s.wd.silent,
                    "blocked_paths": blocked + a_blocked, "rejected_paths": rejected + a_rejected,
                    "audio_upstream": a_base, "audio_key_present": s.has_audio_key() if a_base else None,
                    "audio_key_blocked_paths": a_blocked, "audio_key_rejected_paths": a_rejected,
                    "ok": bool(not s.wd.silent and not blocked and not rejected
                               and not a_blocked and not a_rejected and not a_missing)}
    if a_missing:
        out["audio"]["error"] = ("the audio key is not on the Mac: re-sync it (obs_stream_sync_secrets) "
                                 "after setting audio_key_secret")
    elif a_rejected:
        out["audio"]["error"] = ("the audio key was rejected (401) on %s: the key is invalid or revoked, "
                                 "re-sync it (obs_stream_sync_secrets)" % ", ".join(a_rejected[:4]))
    elif a_blocked:
        out["audio"]["error"] = ("the audio key's scope blocks %s: add them to that key's scope "
                                 "(runbook add-a-stream, 'ensure-scope')" % ", ".join(a_blocked[:4]))
    elif rejected:
        out["audio"]["error"] = ("the page key was rejected (401) on %s: the key is invalid or revoked, "
                                 "re-sync it (obs_stream_sync_secrets)" % ", ".join(rejected[:4]))
    elif blocked:
        out["audio"]["error"] = ("the page key's scope blocks %s: add them to the key's scope "
                                 "(runbook add-a-stream, 'ensure-scope')" % ", ".join(blocked[:4]))
    out["ok"] = bool(out["process"]["ok"] and ws_layer["ok"] and out["page"]["ok"]
                     and out["audio"]["ok"])
    return out


# ------------------------------------------------------------------- watchdog
def observe(s, now):
    """One look at a stream's OBS for the watchdog: a single websocket request
    answers 'is the websocket alive' and the output state at once."""
    o = {"alive": s.alive(), "ws_ok": False, "want_stream": s.streaming,
         "since_start_s": now - s.started_at, "audio": s.cfg.get("audio") == "page"}
    if not o["alive"]:
        return o
    ws = s.ws_or_none()
    if ws is not None:
        try:
            st = ws.request("GetStreamStatus")
            o.update(ws_ok=True, active=bool(st.get("outputActive")),
                     reconnecting=bool(st.get("outputReconnecting")), bytes=st.get("outputBytes"))
        except (obs_ws.ObsWsError, OSError, ValueError):
            s.ws = None   # reconnect on the next tick
    snap = s.stats.snapshot()
    o["shell_age_s"] = snap["shell_ping_age_s"]
    if o["audio"] and ws is not None:
        o["audio_active_age_s"] = (now - ws.audio_active_at) if ws.audio_active_at else None
    return o


def act(s, actions, now):
    why = veto_reason(s)
    if why:                    # a veto stops all four actions, not only RESTART_OBS
        note_block(s, why)
        return
    for a in actions:
        log("stream %s: watchdog %s" % (s.id, a))
        try:
            if a == watchdog.START_OUTPUT:
                s.start_output()
            elif a == watchdog.RESTART_OUTPUT:
                s.stop_output()
                time.sleep(2)
                s.start_output()
            elif a == watchdog.REFRESH_SOURCE:
                s.refresh_source()
            elif a == watchdog.RESTART_OBS:
                ok, _why = auto_restart_gate(s, now)
                if not ok:
                    continue      # off or over the cap: leave OBS alone; the monitor reports it
                s.note_auto_restart(now)
                s.stop_obs()          # by pid; the supervisor relaunches after the backoff
                s.wd.note_restart(now)
                s.live = None
        except (obs_ws.ObsWsError, OSError, RuntimeError) as e:
            s.set_error("watchdog %s failed: %s" % (a, e))


def watch_stream(s):
    """One watchdog tick for one stream, off the supervisor thread: a stuck
    websocket must not hold up the other streams."""
    if not s.watch_busy.acquire(blocking=False):
        return
    try:
        now = time.time()
        o = observe(s, now)
        if o.get("ws_ok"):
            s.live = {"at": now, "active": o["active"], "reconnecting": o["reconnecting"],
                      "bytes": o["bytes"]}
        if veto_reason(s):
            # Do not step: Watchdog._act records last_action (which reads as "retrying") and
            # advances its escalation. Forget the observations so a lifted veto starts clean.
            note_block(s, veto_reason(s))
            s.wd.reset(now)
            return
        act(s, s.wd.step(o, now), now)
        if s.streaming and o.get("ws_ok") and o.get("active"):
            s.wd.note_healthy(now)
    except Exception as e:  # noqa: BLE001
        log("stream %s: watch failed: %s" % (s.id, s.redact(e)))
    finally:
        s.watch_busy.release()


# ---------------------------------------------------------------- process stats
def _cpu_seconds(text):
    total = 0.0
    for part in text.strip().split(":"):
        total = total * 60 + float(part)
    return total


def process_table():
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss=,time="], capture_output=True,
                         text=True, timeout=10).stdout
    rows, kids = {}, {}
    for line in out.splitlines():
        try:
            pid, ppid, rss, t = line.split(None, 3)
            rows[int(pid)] = (_cpu_seconds(t), int(rss))
            kids.setdefault(int(ppid), []).append(int(pid))
        except ValueError:
            continue
    return rows, kids


def tree_stats(table, root_pid):
    """(cumulative cpu seconds, rss MB, process count) of root_pid + descendants."""
    rows, kids = table
    cpu, rss, stack, seen = 0.0, 0, [root_pid], set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        c, r = rows.get(pid, (0.0, 0))
        cpu, rss = cpu + c, rss + r
        stack.extend(kids.get(pid, []))
    return cpu, round(rss / 1024.0, 1), len(seen)


def system_cpu_pct():
    """Whole-machine CPU use as percent of one core (sum over all processes)."""
    out = subprocess.run(["ps", "-A", "-o", "%cpu="], capture_output=True, text=True, timeout=10).stdout
    return round(sum(float(x) for x in out.split() if x.replace(".", "", 1).isdigit()), 1)


def gpu_util_pct():
    out = subprocess.run("ioreg -c IOAccelerator | grep -o '\"Device Utilization %\"=[0-9]*' | head -1",
                         shell=True, capture_output=True, text=True, timeout=10).stdout
    return int(out.split("=")[1]) if "=" in out else None


def swapouts():
    out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10).stdout
    for line in out.splitlines():
        if line.startswith("Swapouts"):
            return int(line.split(":")[1].strip(" ."))
    return None


# ---------------------------------------------------------------------- bench
def reserve_bench(ids, seconds):
    """Atomically claim the single host-wide bench slot; None when one runs.
    Raises ValueError when a named stream is streaming: ownership of a stream's
    OBS is decided under LOCK here and in start_stream, never in two places."""
    with LOCK:
        if (HOST["bench"] or {}).get("state") == "running":
            return None
        for i in ids:
            if getattr(STREAMS.get(i), "streaming", False):
                raise ValueError("stream %s is streaming: a bench would take its OBS" % i)
        HOST["bench"] = {"state": "running", "streams": list(ids), "seconds": seconds,
                         "started_at": time.time(), "samples": []}
        return HOST["bench"]


def _pct(part, whole):
    return round(100.0 * part / whole, 3) if whole else None


def run_bench(ids, seconds, bench):
    """Concurrent local-recording bench of the named streams: no stream key, no
    RTMP. Reports each stream's numbers plus system-wide CPU, GPU, RSS and
    swapout delta."""
    ss = []
    try:
        ss = [get_stream(i) for i in ids]
        for s in ss:
            s.stats.reset()
        for s in ss:
            if not s.has_page_key():
                raise RuntimeError("stream %s has no page key on the host" % s.id)
            s.desired = "bench"
        if len(ss) > settings()["max_streams"]:
            raise RuntimeError("bench of %d streams exceeds max_streams %d" % (
                len(ss), settings()["max_streams"]))
        for s in ss:
            bring_up(s)
            if not s.alive() or s.ws is None:
                raise RuntimeError("stream %s did not come up: %s" % (s.id, s.last_error))
            os.makedirs(s.p("bench"), exist_ok=True)
            s.ws.request("SetRecordDirectory", {"recordDirectory": s.p("bench")})
        time.sleep(8)  # let the browser sources load and the pages settle
        for s in ss:
            s.stats.reset()
        swap0, gpu_idle = swapouts(), gpu_util_pct()
        first = {s.id: s.ws.request("GetStats") for s in ss}
        for s in ss:
            s.ws.request("StartRecord")
        time.sleep(1)
        for s in ss:
            if not s.ws.request("GetRecordStatus").get("outputActive"):
                raise RuntimeError("recording did not start for %s (see its obs-stdout.log)" % s.id)
        t0 = time.time()
        table = process_table()
        cpu0 = {s.id: tree_stats(table, s.pid)[0] for s in ss}
        prev, prev_t = dict(cpu0), t0
        while time.time() - t0 < seconds:
            time.sleep(5)
            now, table = time.time(), process_table()
            row = {"t": round(now - t0, 1), "gpu_pct": gpu_util_pct(), "system_cpu_pct": system_cpu_pct()}
            for s in ss:
                cpu, rss, nproc = tree_stats(table, s.pid)
                row[s.id] = {"active_fps": s.ws.request("GetStats").get("activeFps"),
                             "cpu_tree_pct": round((cpu - prev[s.id]) / max(now - prev_t, 0.1) * 100, 1),
                             "rss_mb": rss, "procs": nproc, "page": s.stats.snapshot(window=10)}
                prev[s.id] = cpu
            prev_t = now
            bench["samples"].append(row)
        elapsed, table = time.time() - t0, process_table()
        per = {}
        for s in ss:
            last = s.ws.request("GetStats")
            cpu_end, rss_end, _ = tree_stats(table, s.pid)
            rec = s.ws.request("StopRecord")
            f = first[s.id]
            d = {k: last.get(k, 0) - f.get(k, 0) for k in (
                "renderTotalFrames", "renderSkippedFrames", "outputTotalFrames", "outputSkippedFrames")}
            fps = [r[s.id]["active_fps"] for r in bench["samples"] if r[s.id]["active_fps"] is not None]
            cpus = [r[s.id]["cpu_tree_pct"] for r in bench["samples"]]
            page = s.stats.snapshot(window=seconds)
            if not page["page_reports"]:
                raise RuntimeError("no page telemetry for %s during the recording (%s)" % (
                    s.id, page["last_error"] or "the page never reported"))
            per[s.id] = {
                "renderer": page["renderer"], "page_fps_avg": page["page_fps"],
                "page_fps_min": page["page_fps_min"], "page_reports": page["page_reports"],
                "obs_fps_avg": round(sum(fps) / len(fps), 2) if fps else None,
                "obs_fps_min": min(fps) if fps else None,
                "render_skipped_pct": _pct(d["renderSkippedFrames"], d["renderTotalFrames"]),
                "encoder_skipped_pct": _pct(d["outputSkippedFrames"], d["outputTotalFrames"]),
                "render_frames": d["renderTotalFrames"], "output_frames": d["outputTotalFrames"],
                "cpu_tree_avg_pct": round((cpu_end - cpu0[s.id]) / max(elapsed, 0.1) * 100, 1),
                "cpu_tree_peak_pct": max(cpus) if cpus else None,
                "rss_mb_peak": max(r[s.id]["rss_mb"] for r in bench["samples"]) if bench["samples"] else rss_end,
                "record_path": rec.get("outputPath")}
        gpus = [r["gpu_pct"] for r in bench["samples"] if r["gpu_pct"] is not None]
        sysc = [r["system_cpu_pct"] for r in bench["samples"]]
        swap1 = swapouts()
        bench.update({
            "state": "done", "elapsed_s": round(elapsed, 1), "per_stream": per,
            "system": {"cpu_pct_avg": round(sum(sysc) / len(sysc), 1) if sysc else None,
                       "cpu_pct_peak": max(sysc) if sysc else None, "gpu_idle_pct": gpu_idle,
                       "gpu_pct_avg": round(sum(gpus) / len(gpus), 1) if gpus else None,
                       "gpu_pct_peak": max(gpus) if gpus else None,
                       "rss_mb_total_peak": max((sum(r[s.id]["rss_mb"] for s in ss)
                                                 for r in bench["samples"]), default=None),
                       "swapouts_delta": (swap1 - swap0) if None not in (swap0, swap1) else None},
            "finished_at": time.time()})
    except Exception as e:  # noqa: BLE001 - reported verbatim in the result
        bench.update({"state": "failed", "error": str(e)[:400], "finished_at": time.time()})
        log("bench failed: %s" % e)
    atomic_json(p("bench.json"), bench)
    for s in ss:
        s.desired = "stopped"
        s.stop_obs()


# --------------------------------------------------------------- listener check
def parse_listeners(lsof_out):
    """{port: address} from ``lsof -nP -iTCP -sTCP:LISTEN -Fn`` (lines like n127.0.0.1:47810, n*:4455)."""
    found = {}
    for line in lsof_out.splitlines():
        if line.startswith("n") and ":" in line:
            addr, _, port = line[1:].rpartition(":")
            if port.isdigit():
                found.setdefault(int(port), set()).add(addr)
    return found


LISTEN_CACHE = {"at": 0.0, "value": None}


def listener_check():
    """Where do our ports listen? Agent ports (control, shell, relay) must be
    127.0.0.1 only. obs-websocket has no loopback-bind option in OBS 33, so a
    wide bind is reported as ``exposed`` (password-protected only), never hidden."""
    if LISTEN_CACHE["value"] is not None and time.time() - LISTEN_CACHE["at"] < 60:
        return LISTEN_CACHE["value"]
    try:
        res = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn"], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        res = None
    if res is None or res.returncode != 0 or not res.stdout.strip():
        # Unknown is not "all clear": say so and do not cache it.
        return {"agent_ports_loopback_only": None, "agent_ports_exposed": [],
                "obs_websocket_exposed_ports": [], "error": "listener inspection failed (lsof)"}
    found = parse_listeners(res.stdout)
    ours = [("control", CONTROL_PORT)]
    for s in STREAMS.values():
        ours += [("%s shell" % s.id, s.ports["shell"]), ("%s relay" % s.id, s.ports["relay"])]
    wide = [name for name, port in ours if found.get(port, set()) - {"127.0.0.1"}]
    ws_wide = sorted(s.ports["ws"] for s in STREAMS.values()
                     if found.get(s.ports["ws"], set()) - {"127.0.0.1", "[::1]"})
    value = {"agent_ports_loopback_only": not wide, "agent_ports_exposed": wide,
             "obs_websocket_exposed_ports": ws_wide,
             "obs_websocket_note": "obs-websocket 33 cannot bind loopback only; protected by a per-stream "
                                   "random password, not by the network" if ws_wide else ""}
    LISTEN_CACHE.update(at=time.time(), value=value)
    return value


# ------------------------------------------------------------------ state file
def current_state():
    inst = {}
    try:
        with open(p("install.json")) as f:
            inst = json.load(f)
    except (OSError, ValueError):
        pass
    snaps = {sid: s.snapshot() for sid, s in sorted(STREAMS.items())}
    if not os.access(OBS_BIN, os.X_OK):
        state = "installing" if inst.get("phase") not in (None, "installed", "failed") else "not_installed"
        if inst.get("phase") == "failed":
            state = "setup_error"
    elif any(v["state"] == "sending" for v in snaps.values()):
        state = "sending"
    elif any(v["state"] in ("running", "covered", "retrying", "silent") for v in snaps.values()):
        state = "running"
    elif any(v["state"] == "starting" for v in snaps.values()):
        state = "starting"
    else:
        state = "stopped"
    bench = HOST["bench"] or {}
    errors = [("%s: %s" % (sid, v["error"])) for sid, v in snaps.items() if v["error"]]
    return {"state": state, "agent_version": AGENT_VERSION, "updated_at": int(time.time()),
            "pid": os.getpid(), "streams": snaps,
            "policy": {"auto_restart": settings().get("auto_restart"),
                       "restart_cap_per_hour": settings().get("restart_cap_per_hour")}, "install": inst, "listeners": listener_check(),
            "bench": {"state": bench.get("state"), "streams": bench.get("streams")} if bench else None,
            "error": "; ".join(errors)[:300] or inst.get("error") or ""}


def supervise_once(now):
    """One supervisor pass over every stream (the loop below calls it every 2 s)."""
    for s in list(STREAMS.values()):
        want = s.desired in ("running", "bench", "streaming")
        with s.lock:
            if want and not s.alive() and s.bound and not s.bring_lock.locked() \
                    and os.access(OBS_BIN, os.X_OK):
                if s.pid:     # it died on its own: count it, back off
                    log("stream %s: OBS died" % s.id)
                    s.proc, s.pid, s.live = None, 0, None
                    ok, why = auto_restart_gate(s, now)
                    if ok:
                        s.wd.note_restart(now)
                        s.note_auto_restart(now)
                    else:
                        if why in ledger.VETO_REASONS:
                            place_veto_hold(s, why)
                        else:
                            s.wd.note_restart(now)
                            s.hold = True     # cap: not relaunched until an explicit Start/recover
                if s.wd.may_restart(now) and not s.hold:
                    threading.Thread(target=bring_up_and_stream, args=(s, True), daemon=True).start()
        if want and s.alive() and s.bound and not s.bring_lock.locked():
            threading.Thread(target=watch_stream, args=(s,), daemon=True).start()


def supervisor():
    last_state = 0.0
    while True:
        try:
            now = time.time()
            supervise_once(now)
            if now - last_state >= STATE_EVERY_S:
                atomic_json(p("state.json"), current_state())
                last_state = now
        except Exception as e:  # noqa: BLE001
            log("supervisor: %s" % e)
        time.sleep(2)


# ---------------------------------------------------------------- control API
def split_path(path):
    """('/streams/<id>/obs/start' -> ('<id>', '/obs/start')), else (None, path)."""
    parts = path.split("?")[0].strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "streams":
        return parts[1], "/" + "/".join(parts[2:])
    return None, "/" + "/".join(parts)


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

    def _dispatch(self, method, body):
        sid, sub = split_path(self.path)
        if sid is None:
            return self._host(method, sub, body)
        if not streams_mod.valid_id(sid):
            return self._reply(400, {"error": "bad stream id"})
        if sub == "/" and method == "PUT":
            body = dict(body, id=sid)
            s = add_stream(body)
            return self._reply(200, {"ok": True, "stream": s.snapshot()})
        if sub == "/" and method == "DELETE":
            remove_stream(sid)
            return self._reply(200, {"ok": True})
        s = get_stream(sid)
        if sub == "/" and method == "GET":
            return self._reply(200, dict(s.snapshot(), config=s.cfg))
        if method == "GET" and sub == "/state":
            return self._reply(200, s.snapshot())
        if method == "POST" and sub == "/stream/start":
            start_stream(s, body)
            return self._reply(202, {"ok": True, "state": s.state()})
        if method == "POST" and sub == "/stream/stop":
            stop_stream(s)
            return self._reply(200, {"ok": True})
        if method == "GET" and sub == "/verify":
            return self._reply(200, verify(s))
        if method == "POST" and sub == "/recover":
            recover_stream(s)
            return self._reply(202, {"ok": True, "state": s.state()})
        if method == "POST" and sub == "/key/check":
            return self._reply(200, key_check(s, str(body.get("nonce") or "")))
        if method == "POST" and sub == "/obs/start":
            s.desired = "streaming" if s.streaming else "running"
            threading.Thread(target=bring_up, args=(s,), daemon=True).start()
            return self._reply(202, {"ok": True})
        if method == "POST" and sub == "/obs/stop":
            stop_stream(s)
            return self._reply(200, {"ok": True})
        if method == "POST" and sub == "/screenshot":
            return self._reply(200, {"path": s.screenshot()})
        if method == "POST" and sub == "/bench/start":
            return self._bench([sid] + [i for i in body.get("with", []) if i != sid], body)
        self._reply(404, {"error": "not found"})

    def _bench(self, ids, body):
        for i in ids:
            get_stream(i)
        seconds = max(10, min(int(body.get("seconds", 120)), 600))
        try:
            bench = reserve_bench(ids, seconds)
        except ValueError as e:
            return self._reply(409, {"error": str(e)})
        if bench is None:
            return self._reply(409, {"error": "bench already running"})
        threading.Thread(target=run_bench, args=(ids, seconds, bench), daemon=True).start()
        self._reply(202, {"ok": True, "streams": ids, "seconds": seconds})

    def _host(self, method, path, body):
        if method == "GET" and path == "/state":
            return self._reply(200, current_state())
        if method == "GET" and path == "/streams":
            return self._reply(200, {"streams": {sid: dict(s.snapshot(), config=s.cfg)
                                                 for sid, s in sorted(STREAMS.items())}})
        if method == "POST" and path == "/settings":
            cfg = settings()
            if "max_streams" in body:
                ms = body.get("max_streams")
                if not isinstance(ms, int) or isinstance(ms, bool) or not 1 <= ms <= streams_mod.MAX_SLOTS:
                    raise ValueError("max_streams must be 1-%d" % streams_mod.MAX_SLOTS)
                cfg["max_streams"] = ms
            if "auto_restart" in body:
                if not isinstance(body["auto_restart"], bool):
                    raise ValueError("auto_restart must be true or false")
                cfg["auto_restart"] = body["auto_restart"]
            if "restart_cap_per_hour" in body:
                cap = body["restart_cap_per_hour"]
                if not isinstance(cap, int) or isinstance(cap, bool) or not 0 <= cap <= 20:
                    raise ValueError("restart_cap_per_hour must be 0-20")
                cfg["restart_cap_per_hour"] = cap
            if not any(k in body for k in ("max_streams", "auto_restart", "restart_cap_per_hour")):
                raise ValueError("nothing to change")
            atomic_json(p("agent.json"), {k: v for k, v in cfg.items() if v is not None})
            for st in STREAMS.values():   # lifting a veto clears only the hold that veto caused
                apply_policy_change(st)
            return self._reply(200, {"ok": True, "max_streams": cfg["max_streams"],
                                     "auto_restart": cfg["auto_restart"],
                                     "restart_cap_per_hour": cfg["restart_cap_per_hour"]})
        if method == "GET" and path == "/bench":
            return self._reply(200, HOST["bench"] or {"state": "none"})
        if method == "POST" and path == "/bench/start":
            return self._bench(list(body.get("streams") or []), body)
        self._reply(404, {"error": "not found"})

    def _handle(self, method):
        if not self._auth():
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}") if method != "GET" else {}
            self._dispatch(method, body)
        except ValueError as e:
            self._reply(400, {"error": str(e)[:300]})
        except KeyError as e:
            self._reply(404, {"error": "unknown stream %s" % e})
        except Exception as e:  # noqa: BLE001
            self._reply(500, {"error": str(e)[:300]})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")


def main():
    os.makedirs(p("logs"), mode=0o700, exist_ok=True)
    os.makedirs(p("secrets"), mode=0o700, exist_ok=True)
    os.chmod(ROOT, 0o700)
    control_token()
    load_streams()
    ctl = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=ctl.serve_forever, daemon=True).start()
    threading.Thread(target=supervisor, daemon=True).start()
    log("agent up pid=%d version=%d control=%d streams=%s" % (
        os.getpid(), AGENT_VERSION, CONTROL_PORT, sorted(STREAMS)))

    def _term(*_):
        # Leave OBS running: an agent restart must not drop a stream; the next
        # agent adopts the process by its pid file.
        os._exit(0)

    signal.signal(signal.SIGTERM, _term)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
