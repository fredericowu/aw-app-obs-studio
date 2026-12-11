"""Per-stream watchdog rules (design v1 section 4), as a pure decision step.

``Watchdog.step(obs, now)`` takes what was observed this tick and returns the
actions to take; it touches no socket, process or clock, so every rule is
exercised in tests with a fake clock and then again for real on the Mac. It
acts only on the one stream it belongs to. Stdlib only, Python 3.9.

Rules, in the order they are evaluated:

* websocket silent for ``WS_SILENT_S`` with the process alive -> restart OBS
* streaming wanted and the output is inactive and not reconnecting -> start it
* bytes flat for ``BYTES_FLAT_S`` -> stop/start the output, then restart OBS
* no shell ping for ``SHELL_SILENT_S`` -> refresh the Browser Source, then
  restart OBS
* audio=page and the input meter silent for ``AUDIO_SILENT_S`` -> ``silent``
* no page heartbeat -> nothing to do: the shell shows its own cover
"""
WS_SILENT_S = 30.0
BYTES_FLAT_S = 20.0
SHELL_SILENT_S = 30.0
AUDIO_SILENT_S = 60.0
RESTART_BACKOFF_MIN_S = 2.0
RESTART_BACKOFF_MAX_S = 60.0
HEALTHY_RESET_S = 120.0    # this long healthy forgets earlier restarts

START_OUTPUT = "start_output"
RESTART_OUTPUT = "restart_output"
REFRESH_SOURCE = "refresh_source"
RESTART_OBS = "restart_obs"


def backoff_s(consecutive):
    """2 s, 4 s, ... capped at 60 s, for the nth consecutive OBS relaunch."""
    return min(RESTART_BACKOFF_MAX_S, RESTART_BACKOFF_MIN_S * (2 ** max(0, consecutive)))


class Watchdog:
    def __init__(self, now):
        self.reset(now)
        self.restarts = 0            # lifetime, for status
        self.consecutive = 0         # since last healthy period, drives backoff
        self.next_restart_at = 0.0
        self.last_action = ""
        self.last_action_at = 0.0
        self.healthy_since = 0.0

    def reset(self, now):
        """Forget observations after OBS (re)starts or the stream is stopped."""
        self.last_ws_ok = now
        self.last_bytes = None
        self.bytes_changed_at = now
        self.bytes_escalated_at = 0.0
        self.source_refreshed_at = 0.0
        self.silent = False
        self.audio_since = now

    # -------------------------------------------------------------- restart
    def note_restart(self, now):
        """OBS was relaunched (by us or after it died): count it, set backoff."""
        self.restarts += 1
        self.consecutive += 1
        self.next_restart_at = now + backoff_s(self.consecutive - 1)
        self.healthy_since = 0.0
        self.reset(now)

    def may_restart(self, now):
        return now >= self.next_restart_at

    def _act(self, name, now):
        self.last_action, self.last_action_at = name, now
        return name

    # ----------------------------------------------------------------- step
    def step(self, o, now):
        """``o`` keys: alive, ws_ok (a request answered this tick), want_stream,
        active, reconnecting, bytes, shell_age_s (None = never pinged since the
        reset), audio (bool), audio_active_age_s (None = never heard).
        Returns a list of actions (possibly empty)."""
        acts = []
        if not o.get("alive"):
            return acts           # a dead OBS is the supervisor's job, with backoff
        if o.get("ws_ok"):
            self.last_ws_ok = now
        elif now - self.last_ws_ok >= WS_SILENT_S:
            return [self._act(RESTART_OBS, now)]
        else:
            return acts           # cannot judge anything else without a websocket

        if o.get("want_stream"):
            if not o.get("active") and not o.get("reconnecting"):
                acts.append(self._act(START_OUTPUT, now))
                self.bytes_changed_at = now
            elif o.get("active") and not o.get("reconnecting"):
                b = o.get("bytes")
                if b is not None and b != self.last_bytes:
                    self.last_bytes, self.bytes_changed_at, self.bytes_escalated_at = b, now, 0.0
                elif now - self.bytes_changed_at >= BYTES_FLAT_S:
                    if not self.bytes_escalated_at:
                        self.bytes_escalated_at = now
                        acts.append(self._act(RESTART_OUTPUT, now))
                    elif now - self.bytes_escalated_at >= BYTES_FLAT_S:
                        acts.append(self._act(RESTART_OBS, now))
            else:
                self.bytes_changed_at = now   # reconnecting: OBS is already retrying

        age = o.get("shell_age_s")
        if age is None or age >= SHELL_SILENT_S:
            if o.get("since_start_s", 0) >= SHELL_SILENT_S:
                if not self.source_refreshed_at:
                    self.source_refreshed_at = now
                    acts.append(self._act(REFRESH_SOURCE, now))
                elif now - self.source_refreshed_at >= SHELL_SILENT_S:
                    acts.append(self._act(RESTART_OBS, now))
        else:
            self.source_refreshed_at = 0.0

        if o.get("audio") and o.get("want_stream") and o.get("active"):
            a = o.get("audio_active_age_s")
            self.silent = (a is None and now - self.audio_since >= AUDIO_SILENT_S) or \
                          (a is not None and a >= AUDIO_SILENT_S)
        else:
            self.silent = False
            self.audio_since = now

        if RESTART_OBS in acts:
            acts = [RESTART_OBS]
        return acts

    def note_healthy(self, now):
        if not self.healthy_since:
            self.healthy_since = now
        elif now - self.healthy_since >= HEALTHY_RESET_S:
            self.consecutive = 0
