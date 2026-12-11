# Runbook: add a stream

Adds a stream (for example `radio`) next to the existing ones. Adding does **not**
go live: nothing is sent to YouTube until `obs_start`, which is a separate go.
Never put a key value in a command, a card, a log or a chat. Only secret **names**
appear below.

## 0. Before you start

- `obs_status`: host state is `running`-capable (not `host_offline`,
  `not_installed`, `setup_error`).
- Room: `max_streams` (app config, default 2) must exceed the current count.
  Raising it needs a passing concurrent N-stream bench (step 6) with the table
  posted on the card. Do not raise it on a guess; see `docs/measurements.md`.
- Slots are assigned at creation and persisted: stream `k` uses shell
  `47811+10k`, relay `47812+10k`, obs-websocket `4455+k`; control `47810` is shared.

## 1. Secrets (one per stream, never shared)

Per stream, in Apps, Secrets (workspace `aw`):

| Purpose | Naming (a convention, not enforced) | Needed for |
|---|---|---|
| YouTube stream key | `youtube_stream_key` (office), `youtube_stream_key_<id>` | `obs_start` |
| Page read key (only if the page is authenticated) | `aw_office_live_key`, or a key of the page's own read-only scope | page load |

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

## 3. Check the result

    aw-workspace-cli obs-studio streams list
    aw-workspace-cli obs-studio status radio

Expect the stream `stopped`, with its slot. `not_in_registry` means it exists on
the Mac only (add it); `missing_on_host` means registry only: run
`obs_stream_reconcile radio`. If the page key did not sync, `obs_stream_sync_secrets radio`.

## 4. Look at it without going live

    aw-workspace-cli obs-studio bench radio --seconds 60
    aw-workspace-cli obs-studio screenshot radio

The bench records locally: no key, no RTMP.

## 5. Test the start path safely (optional)

Against a loopback sink with a dummy key, never the real ingest:

    python3 tools/rtmp_sink.py --port 19350 --status /tmp/sink.json   # on the Mac; use a 127.0.0.1 target
    aw-workspace-cli obs-studio start radio --rtmp-server rtmp://127.0.0.1:19350/live
    aw-workspace-cli obs-studio verify radio
    aw-workspace-cli obs-studio stop radio

## 6. Concurrent bench before relying on N streams

    aw-workspace-cli obs-studio bench office --with radio --seconds 120

Pass criteria, on **every** stream: WebGL renderer names Apple/Metal; page fps >= 29;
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
