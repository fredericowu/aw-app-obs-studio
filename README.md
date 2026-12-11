# aw-app-obs-studio

Run a smooth, GPU-rendered 1080p YouTube live stream from a linked Mac. The app
installs and supervises OBS Studio on the Mac (through aw-remote-host), checks
that the stream is really sending, and says what is wrong when it is not.

Status: **PR 3a of 4** — multi-stream skeleton: one OBS instance per stream on
one Mac, supervised by one host agent. No stream key and no RTMP yet (PR 3b);
`obs_bench` records locally. Designs: `arch-4325bf3b-8167-v1` and the
multi-stream addendum `arch-4325bf3b-8167-v2`.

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

## Tools

| Tool | What |
|---|---|
| `obs_status` | Host state (`host_offline`, `host_not_found`, `setup_error`, `not_installed`, `installing`, `stale`, `unreachable`, `stopped`, `starting`, `running`) plus one entry per stream, including streams known to only the registry (`missing_on_host`) or only the Mac (`not_in_registry`). Never healthy by default. |
| `obs_install` | Install or upgrade the agent and the pinned OBS build. Detached. |
| `obs_stream_list` / `obs_stream_add` / `obs_stream_remove` | Manage the registry and the stream's directory on the Mac. Removal refuses while the stream's OBS runs. |
| `obs_stream_sync_secrets` | Deliver a stream's page key from the vault to a 0600 file on the Mac (upload only, never an exec string). |
| `obs_bench` | Concurrent local-recording bench: per-stream fps, skipped frames, CPU, RSS plus system CPU, GPU, swapouts. |
| `obs_screenshot` | Program frame of one stream. |

CLI: `aw-workspace-cli obs-studio status [<stream>]`, `streams list|add|rm|sync-secrets`,
`bench <stream> [--with a,b] [--seconds N]`, `screenshot <stream>`.

## Development

    pip install -r requirements-dev.txt pytest-asyncio fastapi httpx
    pytest tests -q
