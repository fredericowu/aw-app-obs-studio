# aw-app-obs-studio

Run a smooth, GPU-rendered 1080p YouTube live stream from a linked Mac. The app
installs and supervises OBS Studio on the Mac (through aw-remote-host), checks
that the stream is really sending, and says what is wrong when it is not.

Status: **v0.5.0 plus docs (PR 4 of 4)**. Multi-stream, per-stream key delivery,
start/stop/verify and a per-stream watchdog are built and were verified on the
Mac against a local RTMP sink with dummy keys. **No stream has been cut over to
OBS and nothing has been sent to the real YouTube ingest.** The cutover is a
separate step that needs the owner's explicit go. Designs:
`arch-4325bf3b-8167-v1` and the multi-stream addendum `arch-4325bf3b-8167-v2`.

Docs: [measurements](docs/measurements.md), [add a stream](docs/runbooks/add-a-stream.md),
[cutover and rollback](docs/runbooks/cutover-and-rollback.md), agent skill
`skills/aw-obs-studio/SKILL.md`.

## How streams are isolated

Each stream (`office`, later `radio`, ...) gets its own OBS: a private home
(`CFFIXED_USER_HOME=~/.aw-obs-studio/streams/<id>/home`, so its profile, scene,
browser cache, crash sentinel and websocket config are its own), its own
shell/relay/websocket ports (slot k: shell `47811+10k`, relay `47812+10k`,
obs-websocket `4455+k`; control `47810` is shared) and its own `secrets/`. One
LaunchAgent and one control port serve all of them. The agent adopts a running
OBS by pid after its own restart, and starts OBS instances **one at a time,
each held until its page has rendered** (a second OBS started within seconds of
the first comes up with a Browser Source that never loads).

The registry (`streams.json` in the app data dir) holds page URLs, video
settings and vault secret **names** only. `stream` is a required parameter on
every tool and CLI verb that acts on one stream: there is no default stream.
`max_streams` (default 2) is raised only with a passing concurrent bench.

## Configuration

`remote_host_id` and `max_streams` are app config. The backend URL, workspace
slug and host token are read from the workspace process environment
(`AW_BACKEND_URL`, `AW_WORKSPACE`, `AW_WORKSPACE_HOST_TOKEN`), so this app
stores no second copy of a token that can run commands on the Mac.

## Settings panel

The gear opens a panel (`/api/apps/obs-studio/panel`, one iframe, no `ui:code`):
host selector, Install / Update OBS, stream table (add, edit while stopped, remove),
per-row Start / Stop / Restart / Verify / Screenshot, and a Needs action box.
Every control calls the same tool agents use. The stream key is typed into the
panel but goes straight to the Secrets app; no OBS route accepts a key value.
The monitor controls (interval, auto-restart, cap) are live.

## Tools

| Tool | What |
|---|---|
| `obs_status` | Host state (`host_offline`, `host_not_found`, `setup_error`, `not_installed`, `installing`, `stale`, `unreachable`, `stopped`, `starting`, `running`) plus one entry per stream, including streams known to only the registry (`missing_on_host`) or only the Mac (`not_in_registry`). Never healthy by default. |
| `obs_install` | Install or upgrade the agent and the pinned OBS build. Detached. |
| `obs_stream_list` / `obs_stream_add` / `obs_stream_remove` | Manage the registry and the stream's directory on the Mac. Removal refuses while the stream's OBS runs. |
| `obs_stream_update` | Edit a stopped stream's spec (id and slot are fixed; names only, never a key value). Rolled back if the Mac refuses. |
| `obs_restart` | Stop then start one stream, with the same refusals as `obs_start` checked first. |
| `obs_stream_reconcile` | Re-create a `missing_on_host` stream from its stored spec and slot. |
| `obs_stream_sync_secrets` | Deliver a stream's page key from the vault to a 0600 file on the Mac (upload only, never an exec string). |
| `obs_start` / `obs_stop` | Deliver the stream key and start streaming / stop that stream's output and OBS. A real ingest needs `takeover=true`; the app never stops another streamer. Two streams sharing a key are refused. |
| `obs_verify` | Four layers (OBS process, websocket, page, YouTube watch page) plus `key_matches_vault` (HMAC challenge: no key or hash leaves the Mac). Never ok by default. |
| `obs_bench` | Concurrent local-recording bench: per-stream fps, skipped frames, CPU, RSS plus system CPU, GPU, swapouts. |
| `obs_screenshot` | Program frame of one stream. |

CLI: `aw-workspace-cli obs-studio status [<stream>]`, `install`, `streams list|add|rm|sync-secrets`,
`bench <stream> [--with a,b] [--seconds N]`, `screenshot <stream>`,
`start <stream> [--takeover] [--rtmp-server URL]`, `stop <stream>`, `verify <stream>`.
Per-stream states: `stopped`, `starting`, `running`, `sending`, `covered`, `retrying`,
`silent`, `setup_error`. Only `sending` plus a passing `obs_verify` means it is up.

## Health monitor

`obs_studio_app/monitor.py`: a pure `decide()` (fake-clock tests) and a runner registered
through `ctx.watchdog` in `plugin.activate` (interval from config). State lives in
`.aw-workspace/data/obs-studio/monitor.json`. The Mac agent (v5) owns restarts: a
persisted restart ledger, `POST /streams/<id>/recover`, and the `auto_restart` /
`restart_cap_per_hour` policy it applies to its own watchdog and supervisor too.
A stream with `monitor=false` is silent (skipped by the monitor and the agent's restart gate). A stream with `auto_restart=false` (agent 7) is still verified and alerted but never restarted by anything automatic; the per-row Recovery select in Settings offers all three modes and shows what the Mac enforces. See `docs/runbooks/recovery-isolation.md`.
`obs_monitor_status` is the read-only view. See the skill for the full rules.

## Watchdog

Runs on the Mac, once per stream, with its own backoff, and acts only on that
stream's pid: OBS dead, relaunch (2 to 60 s backoff); websocket silent 30 s,
restart OBS; output wanted but inactive, start it; bytes flat 20 s, restart the
output then OBS; no page ping 30 s, refresh the Browser Source then restart OBS;
`audio=page` and silent 60 s, report `silent`.

## Keys

A key goes vault -> plugin memory -> upload body -> `session.json` (0600, in the
stream's 0700 dir) -> OBS over loopback. It is never in an exec string, argv,
stdout, a log, state or a card; status exposes only `key_matches_vault`. The
registry holds secret **names**. Reading a secret unattended needs its gate off
or `agent:obs-studio` in its `auto_approve_for`. OBS itself keeps a copy of the key
in its per-stream config on the Mac.

## Known limits

- **obs-websocket binds all interfaces.** OBS 33 has no loopback option, so ports
  `4455+slot` (4455, 4456 for two streams) listen on `*`, protected only by a
  per-stream random password; the agent's own ports (47810 and the slot ports) are
  127.0.0.1 only. `obs_status` reports the exposed ports (`obs_websocket_exposed_ports`).
  Closing it is a host decision, not done by this app: enable the macOS
  application firewall for OBS, or add a `pf` rule on the Mac in its own anchor, with the loopback pass **first**
  (`pass in quick on lo0 proto tcp to any port 4455:4462`, then
  `block in quick proto tcp to any port 4455:4462`), since the agent reaches OBS on
  loopback. Test from another machine that
  the port is closed, and that the agent still reaches it on loopback, before
  relying on it.
- **Stale `last_error` after a recovered re-apply.** Re-applying a changed key or
  server stops the output first; if OBS takes longer than 10 s to stop, the apply
  reports "output did not stop to take the new session", the watchdog then starts
  the output, and the stream goes back to `sending`, but `last_error` is not cleared
  on success. Trust `state` and `obs_verify`, not the old message.
- `sending` is not "YouTube shows it live": the app cannot see that; the YouTube
  layer is best effort.
- `autostart` is stored but not acted on. The bytes-flat rung and audio `silent`
  are unit-tested only. Three or more streams are unmeasured.
- macOS only; one OBS install shared by all streams, so an OBS or agent upgrade
  touches every stream. Per-stream isolation uses `CFFIXED_USER_HOME` (an Apple
  mechanism, not an OBS feature): the concurrent bench is its regression test.

## Development

    pip install -r requirements-dev.txt pytest-asyncio fastapi httpx
    pytest tests -q
