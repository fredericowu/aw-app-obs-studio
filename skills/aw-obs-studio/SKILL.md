---
name: aw-obs-studio
description: Run, check and troubleshoot GPU-rendered YouTube live streams from OBS Studio on the linked Mac (obs_* tools, one isolated OBS per stream). Use for "is the stream up", start/stop/verify a stream, add a stream, bench the Mac, or the Office/Radio cutover. Read BEFORE calling obs_start: it can take over a live broadcast.
---

# aw-obs-studio: OBS streams on the linked Mac

The app installs a pinned OBS Studio on the Mac (through aw-remote-host), runs
**one isolated OBS per stream**, delivers each stream's key, starts and stops
it, and verifies it is really sending. Gateway prefix: `aw__obs_studio__*`.
CLI: `aw-workspace-cli obs-studio ...`.

## Rules that are not negotiable

1. **`stream` is a required parameter on every tool that acts on one stream.**
   There is no default stream. A typo must never quietly mean `office`.
2. **Never print, log or ask for a key.** Keys live in aw-secrets and reach the
   Mac as a 0600 file via upload. The tools take secret **names**, never values.
   `obs_verify` only says `key_matches_vault: true|false`.
3. **`obs_start` against a real ingest needs `takeover=true`, and the app never
   stops another streamer for you.** Starting a stream is a go-live action:
   do not do it without the owner's explicit go (use `ask_human`), and see
   `docs/runbooks/cutover-and-rollback.md`. For tests use
   `rtmp_server=rtmp://127.0.0.1:<port>/...` with a dummy key (`tools/rtmp_sink.py`).
4. One key, one encoder: two streams naming the same key secret are refused.
5. Bench and test with local recording or a loopback sink only. Never point a
   test at the real YouTube ingest.

## Tools

| Tool | Use |
|---|---|
| `obs_status` | Host state plus one entry per stream. `stream` optional. Never healthy by default. |
| `obs_install` | Install/upgrade the host agent and pinned OBS (detached; poll `obs_status`). |
| `obs_stream_list` / `obs_stream_add` / `obs_stream_remove` | Registry + the stream's directory on the Mac. Remove refuses while its OBS runs. |
| `obs_stream_reconcile` | Re-create a stream reported `missing_on_host` from its stored spec and slot. |
| `obs_stream_sync_secrets` | Re-deliver the page key from the vault. |
| `obs_start` | Deliver the key, bring up OBS, start the output. Returns at once. |
| `obs_stop` | Stop the output and that stream's OBS. Other streams untouched. |
| `obs_verify` | Four layers + `key_matches_vault`. About 5 s. |
| `obs_bench` | Local-recording bench, optionally concurrent (`with_streams`). `action=result` reads the last one. |
| `obs_screenshot` | Program frame of one stream into `.tmp/obs-studio/`. |

## States

Host: `host_offline`, `host_not_found`, `setup_error`, `not_installed`,
`installing`, `stale`, `unreachable`, `stopped`, `starting`, `running`.
Per stream: `stopped`, `starting`, `running` (OBS up, not streaming),
`sending`, `covered`, `retrying`, `silent`, `setup_error`, plus
`missing_on_host` (registry only) and `not_in_registry` (Mac only).

**Only `sending` plus `obs_verify ok` means the stream is up.** `running`,
`installed` and `starting` do not. `sending` means bytes advance on the output;
the app cannot see whether YouTube shows the broadcast as live. Layer 4
(YouTube watch page) is best effort and says `unknown` rather than ok.

## Diagnose

- `obs_status` first, then `obs_verify <stream>`. Read the layers separately:
  process, websocket, page (heartbeat, WebGL renderer, page fps), YouTube.
- `covered`: the page stopped reporting; the shell shows its own cover.
- `retrying`: OBS is reconnecting or the watchdog is restarting something.
- `silent` (audio=page only): no input level for 60 s.
- `setup_error` names the cause (port bind, not installed, same key, no key).
- `missing_on_host`: `obs_stream_reconcile`. `not_in_registry`: add it with `obs_stream_add`.
- `last_error` can stay set after a recovery (known wart, see README): trust
  `state` and `obs_verify`, not a stale message.
- A secret that needs a human approval cannot be read unattended: the secret
  must have its gate off or `agent:obs-studio` in `auto_approve_for`.

## Watchdog (runs on the Mac, per stream, no link needed)

OBS dead: relaunch, backoff 2 to 60 s. Websocket silent 30 s: restart OBS.
Output wanted but inactive: start it. Bytes flat 20 s: restart the output, then
OBS. No page ping for 30 s: refresh the Browser Source, then restart OBS.
Audio silent 60 s: report `silent`. It acts only on its own stream's pid.

## Where to look

`README.md`, `docs/measurements.md`, `docs/runbooks/add-a-stream.md`,
`docs/runbooks/cutover-and-rollback.md`. Designs: `arch-4325bf3b-8167-v1`, `-v2`.
