# Runbook: add a stream

Adds a stream (for example `radio`) next to the existing ones. Adding does **not**
go live: nothing is sent to YouTube until `obs_start`, which is a separate go.
Never put a key value in a command, a card, a log or a chat. Only secret **names**
appear below.

> From Settings: the OBS Studio panel does steps 1 to 3 below without a CLI (add a
> stream, store its key in Secrets by name, Verify). The key is typed into the panel
> but posted straight to the Secrets app. Going live (step 7) still needs the owner's go;
> the panel's Start asks for a second, named click before it sends `takeover=true`.

## 0. Before you start

- `obs_status`: host state is `running`-capable (not `host_offline`,
  `not_installed`, `setup_error`).
- Room: `max_streams` (app config, default 2) must exceed the current count, and the
  Mac refuses a bench with more streams than the limit. To bench N+1 streams, raise
  `max_streams` to N+1 **temporarily** for the bench (step 6), keeping no stream
  running on a real ingest meanwhile. Keep the new value only if the concurrent
  bench passes on every stream and the table is posted on the card; otherwise set
  it back and remove the extra stream. See `docs/measurements.md`.
- Slots are assigned at creation and persisted: stream `k` uses shell
  `47811+10k`, relay `47812+10k`, obs-websocket `4455+k`; control `47810` is shared.

## 1. Secrets (one per stream, never shared)

Per stream, in Apps, Secrets (workspace `aw`):

| Purpose | Naming (a convention, not enforced) | Needed for |
|---|---|---|
| YouTube stream key | `youtube_stream_key` (office), `youtube_stream_key_<id>` | `obs_start` |
| Page read key (**required** by the current relay and bench, even for a public page) | `aw_office_live_key`, or a key of the page's own read-only scope | page load and local bench |

Rules:
- **One key, one stream.** Two streams naming the same key secret are refused at
  `obs_start` (and the Mac refuses a same-value key even under different names).
- Each secret must be readable unattended: gate off, or `agent:obs-studio` in its
  `auto_approve_for` allowlist (the narrower choice). A gated read with neither
  would wait for a human and is refused.
- Create the secret through Apps, Secrets (or `collect_secret`), so the value is
  typed by the owner. Do not paste a key into an agent session.

## 2. Register the stream

    aw-workspace-cli obs-studio streams add radio \
        --page-url https://<tenant-host>/api/apps/<page>/?source=live \
        --page-key-secret <page_key_secret_name> \
        --stream-key-secret youtube_stream_key_radio \
        --audio page

(or `obs_stream_add`). Id matches `^[a-z][a-z0-9-]{1,23}$`. `--audio page` makes
the watchdog report `silent` after 60 s without sound; use `off` for a silent page.
Per-stream video settings (`width`, `height`, `fps`, `bitrate_kbps`) are tool
arguments; a radio can run a lower bitrate. The registry stores names, URLs and
settings only. This creates `~/.aw-obs-studio/streams/<id>/` (0700) on the Mac:
`stream.json`, `secrets/`, `home/` (the stream's private OBS config), `logs/`,
`shots/`, `bench/`.

`page_url` and `audio` are per-stream registry fields, not global settings: each
stream carries its own page URL (including query flags) and its own audio mode.
A page that plays sound needs `&sound=1` in its `page_url` (for example
`.../the-aw-office/?source=live&sound=1`) together with `--audio page`.

### Page key needs an Office role (Office v0.63.0+)

Two gates: the core scope (`ensure-scope`, includes GET `/gate.js`, `/api/status`, `/api/world/structure` and
`/api/world/assets/*` on `the-aw-office`) and a role in The AW Office access document
(Settings, The AW Office, access). A key with no role sees nothing: the page pill is
`no-access`, `obs_verify` fails the page layer, Needs action lists it, and the monitor
reports it once without restarting OBS. Fix it by binding the key to a view-only role
there. Rotation: put the new key in the vault under the stream's secret name, run
`obs_stream_sync_secrets`, then `obs_restart` the stream so the page and its SSE connection reload with the new key (the relay reads the key file per request, so an already-open SSE connection keeps using the old key and would make `obs_verify` look green). Check `obs_verify` and a viewed `obs_screenshot` on the fresh session, then revoke the old key in the Office page.
No key ever goes in a URL; the relay sends it as `X-Api-Key` (including SSE) and forwards
`Last-Event-ID` so a reconnect resumes.

### Scoped page key and `sound=1` (DJ HLS audio)

When the page plays the DJ live stream, the scoped page key needs GET-only
access to more than the page itself. For the Office with `sound=1`, add these to
the key's existing scope (Settings, Integrations, API scopes). `PUT
/api/settings/api-scopes/{id}` replaces the whole `rules` list, so send it with
the existing rules preserved (dropping `/` makes the page return 403 on the next
load). Exact paths only, `methods: ["GET"]`:

| App | Path | Why |
|---|---|---|
| `the-aw-office` | `/dj.js`, `/api/dj` | DJ module and now-playing |
| `the-aw-office` | `/vendor/hls-1.7.5.min.js` | hls.js, which plays the HLS audio |
| `the-aw-office` | `/layout.js`, `/worldsync.js`, `/worldrev.js`, `/world_and_rules.json`, `/catalogues/core.json`, `/models.js` | the world-spec scene (without them the page sticks on connecting, upstream 403 on `/layout.js` or `/models.js`) |
| `dj` | `/live.m3u8` | the live playlist (`/api/apps/dj/live.m3u8`) |
| `dj` | `/segment` | the audio segments (`/api/apps/dj/segment?n=<N>`, query ignored by matching) |

Re-assert the DJ rules (and `/reload.js`) idempotently (workspace key from `.env`, never printed;
keeps every other rule; `--dry-run` shows whether it would change anything):

    aw-workspace-cli obs-studio ensure-scope [office-live-read] [--dry-run]

`obs_verify` reports `audio.blocked_paths` and fails the `audio` layer (and `ok`)
when `audio` is `page` and the relay saw a 401/403 on any path in the last 120 s,
so a lost scope shows up as a failing layer naming the path, not as silence.

### Page on the Office service host: DJ audio upstream (agent v6+)

The Office service host does not serve `/api/apps/dj/*`, but the page asks for its radio there
(`/api/apps/dj/live.m3u8`). Give the stream a second upstream and the relay sends only
`GET /api/apps/dj/*` to it, with its own key; every other path still goes to the host of
`page_url` with the page key:

    aw-workspace-cli obs-studio streams add radio --page-url https://office.example/?source=live&sound=1 \
      --page-key-secret aw_office_viewer_key \
      --audio-upstream https://api.example --audio-key-secret aw_office_live_key

- `audio_upstream` is an https base URL with no path, query or credentials; `audio_key_secret` is a
  vault secret NAME. Set both or neither. (Plain http is accepted for a loopback host only, for a bench.)
- The page key is never sent to the audio upstream and the audio key is never sent to the page upstream.
  Any method but GET under `/api/apps/dj/` is answered 405 by the relay and never forwarded.
- `obs_stream_sync_secrets` delivers the audio key as `secrets/audio.key` (0600, read per request, so a
  rotation needs no restart). A missing audio key answers 503 on the audio paths only; the page layer is
  not marked failed.
- `obs_verify` names the audio key (not the page key) when the audio upstream answers 401 or 403, or when
  the key is not on the Mac. `ensure-scope` is unchanged and only edits the page key's scope; the audio key
  needs its own DJ read scope (`GET /api/apps/dj/live.m3u8`, `/api/apps/dj/segment`).
- Changing either field needs the stream stopped, and an agent older than v6 refuses the update
  (Install / Update OBS in Settings first).

### Office feed (`office_feed`, default off)

A page on the Office service host with only a machine viewer (OBS) shows an idle office and no DJ,
because the service holds no platform credential and its DJ state is pushed. With `office_feed: true`
the app backend (next to the monitor, every 30 s, 60 s after a failure) sends, for each stream the Mac
says is intended to run, to the scheme and host of `page_url`:

- `PUT /api/hub-feed` with an empty body (the service holds the hub lease about 90 s);
- `PUT /api/dj-feed` with `{"v":1,"state":"on_air|standby|offline","entries":[...]}` read from this
  workspace's DJ app on loopback (no `now`: the service stamps it).

Both carry the workspace identity token from the runners app config, read per send, never stored, logged
or sent to the Mac. `PUT /api/hub-feed` is defined by the aw-office slice 3 card; until that is deployed the
feed reports `hub-feed answered HTTP 404`. A dead feed (2 failed rounds, or no success for 120 s) makes
`obs_verify` not ok with an `office_feed` section, raises a needs-action item and sends one alert. Toggling
`office_feed` takes effect live (no stop needed); the intended-to-run answer from the Mac is reused for 60 s.

### What survives what (sound=1 on the office stream)

| Piece | Lives in | Survives |
|---|---|---|
| `page_url` (with `sound=1`), `audio` | `.aw-workspace/data/obs-studio/streams.json` (registry, source of truth) and `~/.aw-obs-studio/streams/<id>/stream.json` on the Mac | OBS/watchdog restarts, agent restart, `obs_install` (never touches `streams/`), app reinstall/update (app data dir), workspace recreation (host-mounted tree). `obs_stream_reconcile` re-asserts the registry spec and is a no-op on a running stream when nothing changed |
| `office-live-read` scope | workspace DB `api_scopes` (no app declares it) | app install/update/restart, core restart. Lost only if the DB is recreated or someone edits the scope: run `ensure-scope` |
| page key | vault secret named by `page_key_secret`; `page.key` on the Mac | `obs_stream_sync_secrets` re-delivers it |

Without the `dj` rule the relay logs `upstream 403 GET /api/apps/dj/live.m3u8`
and `obs_verify` reports `audio.silent: true` (and, since v0.8.0, `audio.blocked_paths`). The relay re-reads the scope per
request, so no stream restart is needed. If the page does not retry, refresh the
OBS browser source directly. `office_reload_clients` only reaches an Office page
that loaded `/reload.js` through its GET scope; add `/reload.js` (app
`the-aw-office`) to the scope before page load if you want remote reload. The
tool reloads all open Office clients in the workspace.

## 3. Check the result

    aw-workspace-cli obs-studio streams list
    aw-workspace-cli obs-studio status radio

Expect the stream `stopped`, with its slot. `not_in_registry` means it exists on
the Mac only (add it); `missing_on_host` means registry only: run
`obs_stream_reconcile radio`. If the page key did not sync, `obs_stream_sync_secrets radio`.

## 4. Look at it without going live

    aw-workspace-cli obs-studio bench radio --seconds 60

The bench records locally: no key, no RTMP. It is detached and stops OBS when it
ends. For a screenshot, wait until `obs_status radio` shows OBS running, then run
`aw-workspace-cli obs-studio screenshot radio` before the bench finishes (use a
longer `--seconds` if needed); after the bench ends there is nothing to capture.

## 5. Test the start path safely (optional)

Against a loopback sink with a dummy key, never the real ingest:

    python3 tools/rtmp_sink.py --port 19350 --status /tmp/sink.json   # on the Mac; use a 127.0.0.1 target
    aw-workspace-cli obs-studio start radio --rtmp-server rtmp://127.0.0.1:19350/live
    aw-workspace-cli obs-studio verify radio
    aw-workspace-cli obs-studio stop radio

## 6. Concurrent bench before relying on N streams

    aw-workspace-cli obs-studio bench office --with radio --seconds 120

(Needs the temporary `max_streams` from step 0.) Pass criteria, on **every** stream: WebGL renderer names Apple/Metal; page fps >= 29;
OBS fps >= 29.5; render skipped < 1%; encoder skipped < 0.5%; OBS tree CPU < 200%.
Also read system CPU, GPU Device Utilization, per-tree RSS and the swapout delta
(RAM is the expected limit on a Mac that already swaps). Post the table on the
card before raising `max_streams`.

## 7. Going live

A separate decision, per stream, by the owner. Follow
`docs/runbooks/cutover-and-rollback.md`. Office and Radio are never cut over together.

## Removing a stream

`obs_stream_remove <id>` (refuses while its OBS runs; `obs_stop` first). It deletes
the stream's directory on the Mac, including its OBS-held key copy.

## Troubleshooting: Office page stuck on CONNECTING with an empty scene

`obs_status` shows `page.upstream_ok: 0` and a `last_error` such as
`upstream 403 GET /api/apps/the-aw-office/gestures.js`, while `page_fps` is
still ~30 (fps only proves the canvas repaints, not that the page has data).
The scoped read key's scope (Settings > Integrations > API scopes,
`office-live-read`) does not list every path the page fetches. The scope is
workspace state, not code: when the Office adds a file or endpoint, add it to
the scope. The `?source=live` page needs, GET only: `/`, `/index.html`,
`/app.js`, `/live.js`, `/inspect.js`, `/characters.js`, `/editor.js`,
`/wardrobe.js`, `/gestures.js`, `/dj.js`, `/style.css`,
`/vendor/three.module.js`, `/events.json`, `/characters.json`, `/api/poll`,
`/api/stream`, `/api/tower`, `/api/appearance`, `/api/dj`.
`obs_verify` now fails the page layer when `upstream_ok` is 0 or the page's
connection pill is still `connecting`/`reconnecting`, and names the last error.

