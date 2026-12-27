"""The per-stream health monitor.

``decide`` is pure (state in, state and actions out, a clock argument and no I/O),
so every row of the policy is tested with a fake clock, in the style of
``agent/watchdog.py``. ``run_once`` gathers the facts, calls ``decide``, then carries
out its actions. Rules that are not negotiable:

* The Mac agent is the one authority for restarts. This module only asks it to
  ``/recover`` a stream; it never calls obs_stop or obs_start and never reads the
  vault. "Intended to run" is what the Mac says (desired.json, written by an explicit
  Start and deleted by Stop or remove), so a deliberate Stop or a removal is never
  undone.
* Ladder for a confirmed restartable failure: recover, wait one interval, recover
  once more, then latch ``failed`` and alert. Nothing else runs until the stream is
  healthy again (which clears the latch silently: no recovery message).
* Not restartable, reported once, never restarted: scope 401/403, setup_error, an
  agent older than this app, host offline or not installed, missing_on_host.
* Alerts (Telegram through the runners app) are for restart and failure events only.
  A healthy check says nothing.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import time
import urllib.error
import urllib.request

from . import host, registry, remote_host, settings, status, youtube_api

log = logging.getLogger("aw_apps.obs-studio.monitor")

START_GRACE_S = 90.0          # a freshly (re)started OBS is not judged before this uptime
STALE_FETCH_S = 300.0         # a page that polls but has not fetched OK for this long is stale
CONFIRM_DELAY_S = 10.0
HOST_BAD = ("host_offline", "host_not_found", "unreachable", "setup_error", "not_installed", "stale")
HOST_SKIP = HOST_BAD + ("installing",)
ALERT_TITLE = "OBS Studio"


def state_path() -> str:
    return os.path.join(registry.data_dir(), "monitor.json")


# --------------------------------------------------------------------- findings
def _page(verify: dict) -> dict:
    return verify.get("page") or {}


def assess(verify: dict | None, sstate: dict, interval: float) -> dict:
    """Judge one verify result. ``kind``: healthy | starting | restartable | unrestartable,
    plus a ``code`` (stable, used to report a failure once) and a human ``reason``.
    Mutates ``sstate`` only for the page-polling memory."""
    if not isinstance(verify, dict):
        return {"kind": "unknown", "code": "no_verify", "reason": "verify did not run"}
    proc = verify.get("process") or {}
    page = _page(verify)
    audio = verify.get("audio") or {}
    # what the page has shown about itself: a page that never polls is never "stale"
    total = page.get("upstream_ok_total")
    if isinstance(total, int):
        if isinstance(sstate.get("last_ok_total"), int) and total > sstate["last_ok_total"]:
            sstate["polls_seen"] = True
        sstate["last_ok_total"] = total
    if proc.get("ok") and proc.get("uptime_s", 0) < START_GRACE_S:
        return {"kind": "starting", "code": "starting", "reason": "OBS started less than %d s ago" % START_GRACE_S}
    # current evidence only: the agent lists the paths refused in its last 120 s. The relay's
    # ``last_error`` text is NOT used: it stays set after traffic recovers and is overwritten
    # by an unrelated later error, so it would mask (or miss) the real failure.
    scope = [p for key in ("rejected_paths", "blocked_paths") for src in (audio, page) for p in (src.get(key) or [])]
    if scope:
        return {"kind": "unrestartable", "code": "scope",
                "reason": "the page or audio key is refused (401/403) on " + ", ".join(list(dict.fromkeys(scope))[:4])
                          + ": a restart cannot fix it; use Ensure scope or Re-sync secrets in Settings"}
    if not proc.get("ok"):
        return {"kind": "restartable", "code": "process", "reason": "OBS is not running"}
    if not (verify.get("websocket") or {}).get("ok"):
        return {"kind": "restartable", "code": "websocket",
                "reason": "OBS is not sending: " + str((verify.get("websocket") or {}).get("error") or "output inactive or stalled")[:120]}
    if page.get("covered"):
        return {"kind": "restartable", "code": "cover", "reason": "the page cover screen is showing past the start grace"}
    conn = str(page.get("conn_state") or "")
    if conn == "no-access":
        return {"kind": "unrestartable", "code": "no_access",
                "reason": "the page key has no role in The AW Office: a restart cannot fix it; "
                          "grant it a role in Settings, The AW Office, access"}
    if conn in ("connecting", "reconnecting", "unreachable", "unconfigured"):
        return {"kind": "restartable", "code": "conn_state", "reason": "the page pill is %s, not live" % conn.upper()}
    if not page.get("upstream_ok_total"):
        return {"kind": "restartable", "code": "no_upstream",
                "reason": "the page has made no successful upstream request (empty scene while OBS is sending)"}
    age = page.get("last_ok_age_s")
    if sstate.get("polls_seen") and isinstance(age, (int, float)) and age > max(STALE_FETCH_S, 3 * interval):
        return {"kind": "restartable", "code": "stale_fetch",
                "reason": "the page has not fetched successfully for %d s" % age}
    if not page.get("ok"):
        return {"kind": "restartable", "code": "page", "reason": str(page.get("error") or "page layer failing")[:140]}
    if not audio.get("ok", True):
        return {"kind": "restartable", "code": "audio", "reason": str(audio.get("error") or "audio silent")[:140]}
    if verify.get("ok") is False:
        return {"kind": "restartable", "code": "verify", "reason": "verify failed"}
    return {"kind": "healthy", "code": "ok", "reason": ""}


# ----------------------------------------------------------------------- decide
def _alert(state: dict, key: str, text: str) -> list:
    """Report ``key`` once per episode: a repeated identical failure stays quiet."""
    rep = state.setdefault("reported", [])
    if key in rep:
        return []
    rep.append(key)
    return [{"type": "alert", "text": text}]


def decide(facts: dict, state: dict, now: float, cfg: dict) -> tuple[dict, list]:
    """``facts``: host_state, agent_version, shipped_agent_version, streams{sid: {registered,
    autostart, state, intended, restarts_last_hour, auto_restart_blocked, verify, verify2,
    error}}. Returns ``(state, actions)``; actions are ``recover`` and ``alert`` dicts."""
    state = json.loads(json.dumps(state or {}))
    streams = state.setdefault("streams", {})
    actions: list = []
    interval = float(cfg.get("monitor_interval_s", 120))
    cap = int(cfg.get("restart_cap_per_hour", 3))
    hs = facts.get("host_state")
    if hs in HOST_BAD:
        actions += _alert(state, "host:" + str(hs), "OBS host is %s (%s). Nothing can be restarted until it is back."
                          % (str(hs).replace("_", " "), str(facts.get("host_error") or "")[:120]))
        return state, actions
    if hs == "installing":
        return state, actions
    state["reported"] = [k for k in state.get("reported", []) if not k.startswith("host:")]   # back: forget silently
    old_agent = (isinstance(facts.get("agent_version"), int) and facts.get("shipped_agent_version")
                 and facts["agent_version"] < facts["shipped_agent_version"])
    for sid in list(streams):
        if sid not in (facts.get("streams") or {}):
            del streams[sid]                     # removed: forget it, never touch it
    for sid, f in sorted((facts.get("streams") or {}).items()):
        ss = streams.setdefault(sid, {})
        if not f.get("registered"):
            continue
        pol = state.setdefault("policy_reported", [])
        if f.get("in_sync") is False:             # saved flags and what the Mac enforces disagree: say so once
            if sid not in pol:
                pol.append(sid)
                actions.append({"type": "alert", "text": "OBS stream '%s': the Mac enforces a different recovery policy than the one "
                                "saved (%s). Reconcile it in Settings." % (sid, str(f.get("policy_note") or "see Needs action")[:160])})
        elif sid in pol:
            pol.remove(sid)
        if f.get("monitor") is False:            # opted out per stream: never verified, alerted or restarted
            streams[sid] = {"last_checked": now, "monitor": False}
            continue
        if f.get("state") == "missing_on_host":
            if f.get("autostart"):
                actions += _alert(ss, "missing", "OBS stream '%s' is registered but missing on the Mac: Reconcile it in Settings." % sid)
            continue
        if not f.get("intended"):                # stopped on purpose (or never started): leave it alone
            streams[sid] = {"last_checked": now, "intent": False}
            continue
        ss["intent"] = True
        ss["last_checked"] = now
        if ss.get("excluded") and not f.get("excluded"):
            # the exclusion was lifted: forget only what it caused, so the next failure is judged afresh
            ss["episode"] = None
            ss["reported"] = [k for k in ss.get("reported", []) if k != "excluded_failed"]
        ss["excluded"] = bool(f.get("excluded"))
        if old_agent:
            actions += _alert(ss, "old_agent", "OBS stream '%s': agent out of date, so it cannot be recovered "
                              "automatically. Install / Update OBS in Settings." % sid)
            continue
        if f.get("state") == "setup_error":
            actions += _alert(ss, "setup_error", "OBS stream '%s' has a setup error: %s" % (sid, str(f.get("error"))[:160]))
            continue
        v, v2 = f.get("verify"), f.get("verify2")
        found = assess(v, ss, interval)
        if found["kind"] == "unknown":
            continue
        if found["kind"] in ("starting", "healthy"):
            if found["kind"] == "healthy":
                ss["episode"], ss["reported"] = None, []     # healthy again: silently reset
            continue
        if found["kind"] == "unrestartable":
            actions += _alert(ss, "unrestartable:" + found["code"], "OBS stream '%s' is failing and a restart will not fix it: %s" % (sid, found["reason"]))
            continue
        # restartable: confirm with a second verify before acting
        if v2 is None or assess(v2, ss, interval)["kind"] != "restartable":
            ss["suspect"] = found["code"]
            continue
        if f.get("excluded"):                    # verified and alerted, never restarted
            actions += _alert(ss, "excluded_failed", "OBS stream '%s' is unhealthy (%s). Auto-restart is off for it, "
                              "so nothing was restarted: it needs a person." % (sid, found["reason"]))
            continue
        ep = ss.get("episode") or {"attempts": 0, "last_attempt_at": 0.0, "failed": False, "reason": found["reason"]}
        ss["episode"] = ep
        ep["reason"] = found["reason"]
        if ep["failed"]:
            continue
        blocked = f.get("veto") or f.get("auto_restart_blocked") or ""
        if not cfg.get("auto_restart", True):
            blocked = "auto-restart is off"
        elif not blocked and int(f.get("restarts_last_hour") or 0) >= cap:
            blocked = "restart cap reached (%d in the last hour, watchdog relaunches included)" % cap
        if blocked:
            ep["failed"] = True
            actions += _alert(ss, "failed", "OBS stream '%s' is unhealthy (%s) and was NOT restarted: %s." % (sid, found["reason"], blocked))
        elif ep["attempts"] == 0 or (ep["attempts"] == 1 and now - ep["last_attempt_at"] >= interval):
            ep["attempts"] += 1
            ep["last_attempt_at"] = now
            actions.append({"type": "recover", "stream": sid})
            # sent by run_once only once the agent accepted the recover (``for_recover``)
            actions.append({"type": "alert", "for_recover": sid,
                            "text": "OBS stream '%s' is unhealthy (%s): restarting it (attempt %d of 2)."
                            % (sid, found["reason"], ep["attempts"])})
        elif ep["attempts"] >= 2 and now - ep["last_attempt_at"] >= interval:
            ep["failed"] = True
            actions += _alert(ss, "failed", "OBS stream '%s' is still unhealthy after 2 restarts (%s). Not retrying: it needs a person." % (sid, found["reason"]))
    state["checked_at"] = now
    return state, actions


def after_recover(state: dict, sid: str, error: str | None) -> tuple[dict, list]:
    """The agent refused or could not do the recover that ``decide`` asked for."""
    state = json.loads(json.dumps(state))
    ss = state.setdefault("streams", {}).setdefault(sid, {})
    if not error:
        return state, []
    ep = ss.get("episode")
    if ep:
        ep["failed"] = True
    if "not intended to run" in error:
        ss["episode"] = None                      # stopped meanwhile: the Stop wins, say nothing
        return state, []
    return state, _alert(ss, "recover_failed", "OBS stream '%s': the restart was refused or failed: %s" % (sid, error[:200]))


# ------------------------------------------------------------------- the runner
def load_state() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(state_path()), exist_ok=True)
    tmp = state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, state_path())


def send_telegram(text: str) -> bool:
    """Loopback POST to the runners app's relay. Never raises: a missed alert must not
    stop the monitor, and the failure is in the log and in monitor.json."""
    base = (os.environ.get("AW_LOCAL_API_URL") or os.environ.get("AW_WORKSPACE_API_URL")
            or f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if os.environ.get("AW_WORKSPACE_API_KEY"):
        headers["X-Api-Key"] = os.environ["AW_WORKSPACE_API_KEY"]
    req = urllib.request.Request(base + "/api/apps/agents-platform-runners/telegram-report", method="POST", headers=headers,
                                 data=json.dumps({"title": ALERT_TITLE, "text": text}).encode())
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
            if not 200 <= resp.status < 300:
                return False
            try:
                body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
            except ValueError:
                return True
            if isinstance(body, dict) and (int(body.get("failed") or 0) > 0 or body.get("ok") is False):
                log.warning("obs monitor: telegram alert only partly delivered: %s", str(body)[:200])
                return False
            return True
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.warning("obs monitor: telegram alert not sent: %s", exc)
        return False


def gather(cfg: dict, config: dict, sleep=time.sleep, state: dict | None = None) -> dict:
    """Facts for ``decide``: one host status, plus verify (twice when it fails) for each
    stream the Mac says is intended to run."""
    reg = registry.Registry().list()
    st = status.with_streams(status.obs_status(config), reg)
    facts = {"agent_policy": st.get("agent_policy"), "host_state": st.get("state"), "host_error": st.get("error"), "agent_version": st.get("agent_version"),
             "shipped_agent_version": host.shipped_agent_version(), "streams": {}}
    for sid, entry in (st.get("streams") or {}).items():
        f = {"registered": bool(entry.get("registered")), "autostart": bool((reg.get(sid) or {}).get("autostart")),
             "monitor": (reg.get(sid) or {}).get("monitor", True) is not False,
             "state": entry.get("state"),
             "excluded": (reg.get(sid) or {}).get("auto_restart", True) is False,
             "veto": ((entry.get("recovery") or {}).get("veto")) or "",
             "in_sync": (entry.get("recovery") or {}).get("in_sync"),
             "policy_note": "saved %s, Mac %s" % ((entry.get("recovery") or {}).get("saved"), (entry.get("recovery") or {}).get("enforced")),
             "intended": (entry["intended"] if entry.get("intended") is not None else entry.get("streaming")) is True,
             "restarts_last_hour": entry.get("restarts_last_hour") or 0,
             "auto_restart_blocked": entry.get("auto_restart_blocked") or "", "error": entry.get("error")}
        if facts["host_state"] not in HOST_SKIP and f["registered"] and f["monitor"] and f["intended"] \
                and f["state"] != "missing_on_host":
            try:
                f["verify"] = host.stream_verify(sid)
                prior = copy.deepcopy(((state or {}).get("streams") or {}).get(sid) or {})
                if assess(f["verify"], prior, cfg["monitor_interval_s"])["kind"] == "restartable":
                    sleep(CONFIRM_DELAY_S)
                    f["verify2"] = host.stream_verify(sid)
            except (host.AgentError, remote_host.HostOffline, remote_host.HostCommandFailed, remote_host.NotConfigured) as exc:
                f["verify"], f["error"] = None, str(exc)[:160]
        facts["streams"][sid] = f
    return facts


def _ensure_broadcast(sid: str) -> None:
    """After a restart: re-ensure the YouTube broadcast in a background thread, so the
    tick never waits on YouTube (idempotent; never raises, a missing OAuth credential is
    reported by verify, not by failing the recover)."""
    try:
        if youtube_api.credentials_configured(entry=registry.Registry().get(sid)):
            youtube_api.ensure_in_background(sid)
    except Exception as exc:  # noqa: BLE001
        log.warning("obs monitor: youtube ensure for %s failed (%s)", sid, type(exc).__name__)


def run_once(config: dict, now: float | None = None, sleep=time.sleep) -> dict:
    now = time.time() if now is None else now
    cfg = settings.resolve(config)
    state = load_state()
    facts = gather(cfg, config, sleep, state)
    want = {"auto_restart": cfg["auto_restart"], "restart_cap_per_hour": cfg["restart_cap_per_hour"]}
    mac = facts.get("agent_policy")
    state["policy"] = {"saved": want, "enforced": mac, "in_sync": (mac == want) if isinstance(mac, dict) else None}
    # compare with what the MAC reports, not with a cache of what was pushed: a Mac that lost
    # agent.json, was reinstalled or never took the push is caught on the next check
    if mac == want:
        state["policy_push_alerted"] = False     # delivered by whatever means: a later failure alerts afresh
    if facts["host_state"] not in HOST_SKIP and facts.get("agent_version") and mac != want:
        try:
            echo = host.agent_settings(cfg["auto_restart"], cfg["restart_cap_per_hour"]) or {}
            applied = {"auto_restart": echo.get("auto_restart"), "restart_cap_per_hour": echo.get("restart_cap_per_hour")}
            state["policy"]["enforced"] = applied      # what the Mac answered, not what was asked
            state["policy"]["in_sync"] = applied == want
            state["policy_push_alerted"] = False
        except (host.AgentError, remote_host.HostOffline, remote_host.HostCommandFailed,
                remote_host.HostNotFound, remote_host.NotConfigured) as exc:
            log.warning("obs monitor: could not push the restart policy: %s", exc)
            if not cfg["auto_restart"] and not state.get("policy_push_alerted"):
                # a RESTRICTIVE policy that cannot be delivered is a risk (the Mac may restart): say so once
                state["policy_push_alerted"] = True
                facts.setdefault("_alerts", []).append(
                    "OBS: auto-restart is off here but the Mac could not be told (%s). It may still restart streams." % str(exc)[:140])
    state, actions = decide(facts, state, now, cfg)
    refused = set()
    for act in list(actions):
        if act["type"] == "recover":
            try:
                host.stream_recover(act["stream"])
                _ensure_broadcast(act["stream"])
            except (host.AgentError, remote_host.HostOffline, remote_host.HostCommandFailed) as exc:
                refused.add(act["stream"])
                state, more = after_recover(state, act["stream"], str(exc))
                actions += [{"type": "alert", "text": m["text"]} for m in more]
    # a recover the Mac refused was never started: its "restarting it" notice is not sent
    actions = [a for a in actions if not (a["type"] == "alert" and a.get("for_recover") in refused)]
    actions += [{"type": "alert", "text": t} for t in facts.get("_alerts", [])]
    sent = [send_telegram(a["text"]) for a in actions if a["type"] == "alert"]
    state["last_run"] = {"at": now, "actions": [dict(a) for a in actions], "alerts_sent": sent}
    save_state(state)
    return state
