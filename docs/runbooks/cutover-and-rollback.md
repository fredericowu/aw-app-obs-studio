# Runbook: cutover to OBS, and rollback

Moves one stream (Office first) from the container streamer (aw-app-browser-streamer,
software render, 13 to 14 fps) to OBS on the Mac GPU. **One key, one encoder:** both
must never send the same key at once. This is a go-live action on a public broadcast.
It happens only on the owner's explicit go, one stream at a time. Radio is a later,
separate go.

No agent runs this runbook on its own initiative. Nothing in PR 4 or any test run
performs it.

## Preconditions (all must be true)

- App at the released version that has `obs_start/stop/verify` (v0.5.0 or later),
  and those tools callable through the gateway (the gateway tool list can lag after an
  app update: check before relying on it).
- Mac agent redeployed from that release (`obs_install`).
- Stream registered (`docs/runbooks/add-a-stream.md`), key secret readable unattended,
  `obs_status <stream>` clean (`stopped`, no `setup_error`, not `missing_on_host`).
- A passing local bench on this Mac for the stream (`docs/measurements.md`).
- Rehearsed start/verify/stop against a loopback sink with a dummy key.
- Rollback path known (below) and the owner reachable.

## Cutover (Office first, alone)

1. **Ask first.** `ask_human` to the owner: stream id, broadcast, planned time, that
   the container streamer will be stopped and the broadcast will gap for tens of
   seconds. Proceed only on an explicit yes. Do not start, and do not stop anything,
   while the question is pending.
2. Record the current state (read-only): container streamer status
   (`aw-workspace-cli browser-streamer status`), `obs_status office`.
3. **Stop the container streamer, leave it installed.**
   `aw-workspace-cli browser-streamer stop`. Do not uninstall it, do not stop the
   podman machine, do not touch the personal channel or other streams.
   **Do not trust the command's "stopped".** It can report `stopped` with no error
   while the encoder is still sending (the session delete and the container stop can
   both fail silently). Confirm independently that the old encoder has exited before
   step 4 (for example the streamer container/ffmpeg process is gone on its host, and
   `browser-streamer status` is not `sending`). If you cannot confirm it, do not start OBS.
   Also check the browser-streamer's `stream_autostart` setting and turn it off for
   the duration: on a workspace restart its controller can bring the streamer back up
   on the same key while OBS is sending.
4. **Start OBS with takeover.** `obs_start stream=office takeover=true`
   (CLI: `start office --takeover`). It returns at once; the key goes
   vault -> plugin memory -> upload -> `session.json` 0600 -> OBS over loopback.
5. **Verify.** Poll `obs_status office` until `sending` (about 25 s), then
   `obs_verify office`. Require: process, websocket and page layers ok,
   `key_matches_vault: true`, bytes advancing, fps about 30, skipped frames about 0.
   Layer 4 (YouTube) is best effort: confirm on the YouTube side that the broadcast
   shows live, ideally by the owner or a screenshot of the watch page. `obs_screenshot office`
   should show the LIVE pill.
6. Report to the owner, with the `obs_verify` output (it contains no key).
7. Leave `autostart` off. Do not enable it as part of cutover.

## Rollback (any step fails, or the owner says so)

1. `obs_stop stream=office` (stops the output and that stream's OBS only).
2. Restart the container streamer: `aw-workspace-cli browser-streamer start`, then
   `... status` until it is `sending`.
3. Tell the owner what failed, with `obs_verify` / `obs_status` output.

Stopping OBS before starting the container streamer is required: never run both.
Rollback never needs a reinstall; the container streamer stays installed throughout.
If `obs_stop` times out, do not start the container streamer yet. First verify on the
Mac that the agent accepted the stop, cleared the stream's restart intent and stopped
its OBS process (`obs_status <stream>` is `stopped`, no OBS process for that stream).
If the stop never reached the agent, restore control (agent link) or disable
supervision for that stream **before** terminating its OBS by pid: a pid kill while
the stream still wants to stream makes the watchdog relaunch OBS, and restarting the
container streamer then puts both encoders on one key.

## Updating the Mac agent (v6, audio upstream): does it restart running streams?

Read from the code, NOT exercised on the Mac (nothing was installed for this change):

- `obs_install` re-uploads the agent files and runs `launchctl bootout` then `bootstrap` for the agent.
  SIGTERM makes the agent exit without touching OBS (`agent.py` `_term`: "an agent restart must not drop a
  stream"), OBS runs in its own session, and the new agent adopts it by pid file and resumes the output
  from `desired.json` (`adopt`, `resume_if_streaming`). `install.sh` skips the OBS copy when the pinned
  version is already installed. So the YouTube output is expected to keep sending.
- The shell and relay listeners live inside the agent process, so they are down for the seconds between
  bootout and bootstrap and come back with fresh stats. The page loaded in OBS loses its relay requests
  for that gap (the shell cover can show), and the new relay only applies on a stream stop and start
  (a stream's `audio_upstream` is bound when the stream starts).
- Before updating the agent on a live broadcast, do it in a quiet moment and run `obs_verify` after.

## Known limits to say out loud

- `sending` means bytes are going out, not that YouTube shows it live.
- Expect a visible gap while the encoders swap. The reconnect after a drop is fast
  (about 15 s) but is still a gap.
- OBS keeps a copy of the stream key in its own config (`service.json`, inside the
  stream's 0700 directory). Rotation order: vault, then `obs_start` re-delivers it.
- obs-websocket exposure and the stale `last_error`: README, "Known limits".
