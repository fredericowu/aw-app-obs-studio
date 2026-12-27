---
name: aw-obs-studio
description: "Run, check and troubleshoot GPU-rendered YouTube live streams from OBS Studio on the linked Mac (obs_* tools, one isolated OBS per stream, currently office and radio). Use for \"is the stream up\", start/stop/verify a stream, add a stream, change a stream's page URL, fix silent or still video, scoped page keys (ensure-scope), or the cutover. Read BEFORE calling obs_start: it can take over a live broadcast."
---

# aw-obs-studio: OBS streams on the linked Mac

The app installs a pinned OBS Studio on the Mac (through aw-remote-host), runs
**one isolated OBS per stream**, delivers each stream's key, starts and stops
it, and verifies it is really sending. Gateway prefix: `aw__obs_studio__*`.
CLI: `aw-workspace-cli obs-studio ...` (status, streams list/add, start, stop,
verify, bench, screenshot, ensure-scope).

## Model

- One OBS per stream, each with a private home, its own ports and its own
  `secrets/` under `~/.aw-obs-studio/streams/<id>/` on the Mac. Slot `k`:
  shell `47811+10k`, relay `47812+10k`, obs-websocket `4455+k`; control `47810` is shared.
  Slots are assigned at creation and persisted.
- **Registry** = `.aw-workspace/data/obs-studio/streams.json`, the single source
  of truth. It holds page URL, audio mode, video settings and vault secret
  **names**, never values. It survives `obs_install`, app update
  (`marketplace install --update`) and workspace recreation. The Mac's
  `stream.json` is a copy that `obs_stream_reconcile` re-asserts.
- Current streams (examples): `office` (the Office live page, `sound=1`, audio `page`)
  and `radio`. `max_streams` (app config, default 2) caps the count; raise it only
  with a passing concurrent bench (`docs/measurements.md`).
- **Stream ids, not names.** Every tool takes the stream id (`office`, `radio`),
  matching `^[a-z][a-z0-9-]{1,23}$`. `obs_stream_add` calls the parameter `id`;
  every other tool calls it `stream`. Required: there is no default stream.

## Rules that are not negotiable

1. **Never print, log or ask for a key or token**, not in output, cards, commits or
   chat. Keys live in aw-secrets and reach the Mac as a 0600 file. Tools take
   secret **names**. `obs_verify` only says `key_matches_vault: true|false`.
2. **`obs_start` can take over a live broadcast.** A real ingest needs
   `takeover=true`, and the app never stops another streamer for you. Do not
   start without the owner's explicit go (`ask_human`); see
   `docs/runbooks/cutover-and-rollback.md`. Office and Radio are never cut over
   together. Tests use `rtmp_server=rtmp://127.0.0.1:<port>/...` with a dummy key.
3. **One key, one encoder:** two streams naming the same key secret are refused,
   and the container streamer must be confirmed gone before OBS starts.
4. **Roll back if unhealthy** (`obs_stop`, then restart the container streamer
   only after confirming OBS is stopped). **Never leave a still or silent
   stream on air.**
5. Bench and test with local recording or a loopback sink only, never the real ingest.

## Tools

| Tool | Use |
|---|---|
| `obs_status` | Host state plus one entry per stream. `stream` optional. Never healthy by default. |
| `obs_install` | Install/upgrade the host agent and pinned OBS (detached; poll `obs_status`). Never touches `streams/`. |
| `obs_stream_list` | Registered streams with slot, ports, state. |
| `obs_stream_add` | `id`, `page_url`, optional `page_key_secret`, `stream_key_secret`, `rtmp_server`, `youtube_broadcast_id`, `youtube_privacy` (`private` default/`unlisted`/`public`), `audio` (`off`/`page`), `audio_upstream` + `audio_key_secret` (together), `autostart`, `width/height/fps/bitrate_kbps`. Names only. |
| `obs_stream_remove` | `stream`. Refuses while its OBS runs. Deletes the stream dir on the Mac. |
| `obs_stream_update` | `stream` plus any of `page_url`, `audio`, `autostart`, `monitor`, `rtmp_server`, secret names, `youtube_broadcast_id`, video. `id` and `slot` never change. Refused while the stream runs (the Mac refuses; the registry rolls back), except `monitor`, which changes live. A key value is refused: names only. |
| `obs_stream_reconcile` | `stream`. Re-create from the stored spec after `missing_on_host`; no-op on a running stream when nothing changed. |
| `obs_stream_sync_secrets` | `stream`. Re-deliver the page key from the vault. |
| `obs_start` | `stream`, `takeover`, optional `rtmp_server`. Returns at once; poll `obs_status` until `sending` (about 25 s). |
| `obs_restart` | `stream`, `takeover`. Stop then start that stream only. Same refusals as `obs_start`, checked before the stop. |
| `obs_monitor_status` | Read-only. Monitor interval, auto-restart, cap, last run, and per stream its episode (attempts, `failed` latch, reason). |
| `obs_ensure_scope` | `scope` (default `office-live-read`), `dry_run`. Adds the sound=1 GET paths to the page key's scope; never edits or removes a rule. |
| `obs_stop` | `stream`. Output and that stream's OBS only. |
| `obs_verify` | `stream`. Layers below, about 5 s. |
| `obs_bench` | `stream`, `with_streams`, `seconds`, `action=result`. Local recording only. |
| `obs_screenshot` | `stream`. Program frame into `.tmp/obs-studio/`. |

## Settings panel (the gear on the OBS Studio app)

Setup and diagnosis without a CLI: pick the linked host, Install / Update OBS, add
or edit streams (page URL, audio, autostart, secret names), and per stream Start,
Stop, Restart, Verify (layered: process, websocket, page, audio, key, YouTube) and
Screenshot. Every button calls the same tool an agent would, addressed to that
row's stream id. Needs action lists the applicable one-click fixes (install/update,
reconcile, re-sync secrets) and plain text where there is no button.

- **Keys:** the panel never holds a key. A key typed there goes from the browser
  straight to the Secrets app under the secret name shown on the row; OBS routes
  only receive the name. The row shows whether that secret exists.
- **Real ingest:** Start and Restart ask for a second click that names the stream
  and sends `takeover=true`. A local sink needs no confirm.
- **Edit/remove need the stream stopped.** A failed operation shows the handler's message.
- **Ensure scope** appears in Needs action when a Verify shows the page key's scope
  blocks an audio path or the page got a 403. It runs `obs_ensure_scope` (same logic as
  `aw-workspace-cli obs-studio ensure-scope`, now in `obs_studio_app/scope.py`).
- **Health monitor** controls (interval, auto-restart, cap) are live; see below.

## Health monitor

**Per-stream recovery policy (agent 7+, three modes):**
`monitor=true, auto_restart=true` (default) is watched and restarted; `monitor=true, auto_restart=false` is
verified and alerted every check but NEVER restarted by anything automatic (monitor, watchdog's four actions,
a relaunch of a dead OBS, the autostart revive after an agent or Mac restart, `/recover`); `monitor=false` is
silent (not watched, not alerted). Set it with `obs_stream_update stream=<id> auto_restart=false`, which is
refused BEFORE the push on an agent older than 7 and rolled back. Omitting a flag keeps the stored value.
The Mac agent is the single authority: read `policy.veto` and `recovery.enforced` in `obs_status` (the veto
leads: a held dead stream still reads `starting` or `retrying`), and `recovery.in_sync`. An agent with no
policy delivered vetoes everything until the app pushes it. Runbook: `docs/runbooks/recovery-isolation.md`.

**Per-stream opt-out (older wording):** `monitor=false` on a stream (registry field, `obs_stream_update`, per-row checkbox in Settings; default true) means the monitor never verifies, alerts or recovers it AND the Mac agent (v5+) refuses every automatic OBS restart of it (watchdog, supervisor relaunch, `/recover`). An agent older than v5 cannot honor it: the update is refused with "agent out of date" and rolled back. Global `auto_restart=false` still stops all streams.

One recurring check (every `monitor_interval_s`, default 120; leader-leased in the app
process) over every registered stream; a stream added later is picked up on the next
tick. Settings: `monitor_interval_s` 120, `auto_restart` true, `restart_cap_per_hour` 3.

- **Intended to run** = `desired.json` on the Mac: written only by an explicit Start,
  deleted by Stop or remove. A deliberate Stop or a removal is never undone, and a Stop
  during a recover wins. After an agent or Mac restart, an `autostart` stream with a
  delivered key is revived.
- **Checks:** `obs_verify` layers plus content: the page cover screen past a 90 s start
  grace (the fresh-add stall), a stuck CONNECTING/RECONNECTING pill, no successful
  upstream request at all (empty scene while OBS sends), and a stale last fetch only for
  a page that has shown it polls. Confirmed by a second verify 10 s later. YouTube is
  advisory and never a restart trigger. The monitor does not read the vault, so a key
  mismatch is not checked here (it shows in Verify).
- **Ladder:** `POST /streams/<id>/recover` on the Mac (restarts that stream's OBS only,
  keeps streaming/takeover/session/desired.json), wait one interval, one more, then
  `failed` is latched, one Telegram alert, nothing further until it is healthy again
  (silent reset, no recovery message). It never calls obs_stop or obs_start.
- **One authority:** the Mac agent keeps a persisted per-stream ledger of AUTOMATIC
  restarts. The watchdog's RESTART_OBS, the supervisor's relaunch of a dead OBS and
  /recover all share it: `auto_restart` off or the rolling-hour cap spent stops all
  three, so a hand-killed OBS is not relaunched either until an explicit Start.
  The app pushes the policy to the agent at the next tick after a Settings save.
- **Reported once, never restarted:** scope 401/403, setup_error, missing_on_host (only for
  `autostart` streams), an agent older than this app (404 on recover: "agent out of date",
  no stop/start fallback), host offline or not installed.
- Telegram goes through the runners app's `telegram-report` for restart and failure
  events only; healthy checks are silent.

## States

Host: `host_offline`, `host_not_found`, `setup_error`, `not_installed`,
`installing`, `stale`, `unreachable`, `stopped`, `starting`, `running`.
Per stream: `stopped`, `starting`, `running` (OBS up, not streaming), `sending`,
`covered`, `retrying`, `silent`, `setup_error`, plus `missing_on_host` (registry
only) and `not_in_registry` (Mac only).

**Only `sending` plus `obs_verify ok` means the stream is up**, and even then
`obs_verify.youtube` is the check that YouTube shows it live (needs the OAuth setup below).

## YouTube broadcast lifecycle (OAuth)

OBS sending is not YouTube live: a broadcast bound to the key must be `live`.
`obs_start` (real ingest) and every monitor auto-restart now find or create that
broadcast through the YouTube Data API, bind it, wait for the ingest and go live,
then store its id in `youtube_broadcast_id`. Privacy is `youtube_privacy`
(default **private**; `public` only when explicitly set, and only on the owner's go).
Details: `docs/runbooks/youtube-broadcast-lifecycle.md`.

**One-time owner steps** (no agent can do them): Google Cloud project -> enable
YouTube Data API v3 -> OAuth consent screen **published to Production** (Testing-mode
refresh tokens expire in 7 days) -> OAuth client (Desktop) -> consent once as the
channel owner for scope `https://www.googleapis.com/auth/youtube` -> store aw-secrets
`youtube_oauth_client` (JSON `{"client_id","client_secret"}`) and
`youtube_oauth_refresh_token`, with `agent:obs-studio` in their `auto_approve_for`.
Until then `obs_start` says `youtube: needs_oauth` and `obs_verify` reports `needs_oauth`.

## obs_verify layers

`ok` is true only when `process`, `websocket`, `page` and `audio` all pass and
`key_matches_vault` is true.

- `process`: OBS pid alive. `websocket`: obs-websocket answers, output active, bytes advancing.
- `page`: heartbeat, WebGL renderer (must be Apple/Metal, not SwiftShader), page fps,
  `upstream_ok` (fails when 0), and the connection pill (fails on CONNECTING or
  RECONNECTING). Names `last_error`.
- `audio` (when mode is `page`): `silent`, `blocked_paths` (403 on a DJ audio path
  in the last 120 s), `rejected_paths` (401: the key itself is invalid or revoked).
- `key_matches_vault`: `true`, `false` (re-sync and restart) or `null` (named reason).
- `youtube`: with OAuth credentials, the Data API's `lifeCycleStatus` + ingest `streamStatus`
  (`source: api`; `not_live` makes `ok` false). Without them: the watch-page scraper flagged
  `oauth: needs_oauth`, or `status: needs_oauth`. Never ok by default.

**Fps alone proves nothing.** It only shows the canvas repaints. Always look at a
viewed `obs_screenshot` (live data, characters, LIVE pill, not a CONNECTING or
empty scene) before calling a stream healthy.

## Audio upstream (second relay upstream, agent v6+)

Optional stream fields `audio_upstream` (https base URL, no path/query/credentials) and `audio_key_secret`
(vault secret NAME), set together. The relay sends only `GET /api/apps/dj/*` to that host with the audio key
(`secrets/audio.key`, synced by `obs_stream_sync_secrets`); everything else goes to the `page_url` host with
the page key. The two keys never cross. Other methods under the prefix get 405. A missing audio key is a 503
on audio paths only. `obs_verify` `audio` names the audio key on a 401/403 (`audio_key_rejected_paths`,
`audio_key_blocked_paths`) or a missing key. See `docs/runbooks/add-a-stream.md`.

## Office feed (`office_feed`, default off)

Per-stream bool. When true, a 30 s leader-leased task in the app backend (`office_feed.py`) PUTs
`/api/hub-feed` (empty) and `/api/dj-feed` (DJ now-playing from loopback) to the `page_url` host with the
workspace identity token (read per send, never stored/logged/sent to the Mac) for each stream the Mac says
is intended to run. Failure backs off to 60 s; a dead feed fails `obs_verify` (`office_feed` section), shows
in needs-action and alerts once. Live proof against the real service belongs to the cutover.

## Scoped keys and ensure-scope

Streams read their page through a read-only scoped key (`office-live-read`,
GET only, exact paths). It is workspace state (DB `api_scopes`), not app code, so
a new Office file or the DJ audio paths must be added to it. With `sound=1` the
scope needs `/dj.js`, `/api/dj`, `/vendor/hls-1.7.5.min.js` (app `the-aw-office`),
`/live.m3u8` and `/segment` (app `dj`), plus `/reload.js` for remote reload. The world-spec Office also needs `/layout.js`, `/worldsync.js`,
`/worldrev.js`, `/world_and_rules.json`, `/catalogues/core.json`, `/models.js`, `/gate.js`, `/api/status`, `/api/world/structure` and `/api/world/assets/*` (GLB models); all are in `ensure-scope`. **The scope is gate 1 only.** The Office (v0.63.0+) adds gate 2: the page key needs a role in The AW Office (Settings, The AW Office, access). A key with no role sees an empty scene: the page pill becomes `no-access`, `obs_verify` fails the page layer with its own error, Needs action shows one item, and the monitor reports it once and never restarts OBS (a restart cannot fix it). The relay forwards `Last-Event-ID` so an SSE reconnect resumes; it still drops cookies.

    aw-workspace-cli obs-studio ensure-scope [name] [--dry-run]

Idempotent, keeps every other rule, never prints the key; `--dry-run` shows
whether it would change anything. Run it when `audio.blocked_paths` is non-empty
or after the scope was edited. The relay re-reads the scope per request: no restart needed.

What survives what (full table in `docs/runbooks/add-a-stream.md`):

| Piece | Survives |
|---|---|
| Registry (`page_url`, `audio`, names) | OBS/watchdog/agent restart, `obs_install`, app update, workspace recreation |
| `office-live-read` scope (DB) | app install/update/restart, core restart; lost only if the DB is recreated or the scope edited: `ensure-scope` |
| Page key (vault secret, `page.key` on the Mac) | `obs_stream_sync_secrets` re-delivers it |

## Change a stream's page URL

The URL lives in the registry, so there is no edit tool: swap it by remove/add.
1. Save the stream's complete entry from the workspace registry (`streams.json`;
   `obs_stream_list` omits most fields) and record its current state. Keep the old
   URL, secret names, audio and video settings, `rtmp_server`,
   `youtube_broadcast_id` and `autostart` where present.
2. If the stream is live, get the owner's approval before stopping it. `obs_stop stream=<id>`; confirm `stopped`.
3. `obs_stream_remove stream=<id>`, then `obs_stream_add id=<id> page_url=<new>` with
   all the saved settings `obs_stream_add` accepts. Check the slot with `obs_stream_list`.
4. `obs_stream_sync_secrets`. If the stream was sending before, resume it with
   `obs_start` using the previous ingest and the owner's explicit approval for any
   takeover. Leave a previously stopped stream stopped.
5. `obs_verify` and a viewed `obs_screenshot`.
6. **Rollback:** if anything fails, `obs_stop`, remove, and add again with the
   old URL, and restore the previous state. Keep the old spec written down until verified.

**Known fresh-add stall:** after `obs_stream_remove`/`obs_stream_add`, the first
`obs_start` can sit on the cover screen (page never renders; `covered`, still
frame). Plain `obs_stop` then `obs_start` fixes it. **The watchdog does not
recover this**, so check a screenshot after every first start.

## Diagnose

- `obs_status`, then `obs_verify <stream>`; read layers separately.
- `covered`: page stopped reporting. `retrying`: OBS reconnecting or watchdog acting.
  `silent`: no input level for 60 s. `setup_error` names the cause.
- Silent but everything else green: `audio.blocked_paths` -> `ensure-scope`.
- Page stuck on CONNECTING / empty scene with fps ~30: scope missing a path
  (`upstream_bad`, `last_error`, and since this fix `page.blocked_paths` + `page.warning`, which name the path); check the stream's actual scope, then run `ensure-scope` if the path is in its list. Each new Office release can add a file (layout.js, then models.js): when the page sticks, compare the Office `STATIC` list in `the_aw_office_app/broadcast.py` with `REQUIRED` in `obs_studio_app/scope.py`. `tests/test_scope.py` walks the Office import graph (sibling checkout or `AW_OFFICE_FRONTEND`) and fails on an ungranted module; `/api/ops` is deliberately never granted.
- `missing_on_host`: `obs_stream_reconcile`. `not_in_registry`: `obs_stream_add`.
- `last_error` can stay set after a recovery: trust `state` and `obs_verify`.
- A secret that needs human approval cannot be read unattended: gate off, or
  `agent:obs-studio` in `auto_approve_for`.
- Watchdog (on the Mac, per stream): relaunches dead OBS (backoff 2 to 60 s),
  restarts on silent websocket (30 s), starts an inactive output, restarts on flat
  bytes (20 s), refreshes the browser source on no page ping (30 s), reports
  `silent` after 60 s of no audio. It acts only on its own stream's pid.

## Known limits

- `autostart` is stored but **not acted on**.
- obs-websocket (`4455+slot`) binds **all interfaces** (OBS 33 has no loopback option),
  protected by a per-stream password only; the agent's own ports are loopback only (`obs_status` lists
  `obs_websocket_exposed_ports`). Closing them (macOS firewall or a `pf` anchor,
  loopback pass first) is a host decision, see README.
- macOS only; one OBS install shared by all streams; three or more streams unmeasured.

## Where to look

`README.md`, `docs/measurements.md`, `docs/runbooks/add-a-stream.md`,
`docs/runbooks/cutover-and-rollback.md`. Designs: `arch-4325bf3b-8167-v1`, `-v2`.
