# aw-app-obs-studio

Run a smooth, GPU-rendered 1080p YouTube live stream from a linked Mac. The app
installs and supervises OBS Studio on the Mac (through aw-remote-host), checks
that the stream is really sending, and says what is wrong when it is not.

Status: **PR 1 of 4** — repo, manifest, remote-host client, `obs_status` and
`aw-workspace-cli obs-studio status`. Installer, host agent and streaming
arrive in the following PRs. Design: card 4325bf3b (Architect design
`arch-4325bf3b-8167-v1`).

## Configuration

Only `remote_host_id` is app config. The backend URL, workspace slug and host
token are read from the workspace process environment (`AW_BACKEND_URL`,
`AW_WORKSPACE`, `AW_WORKSPACE_HOST_TOKEN`), so this app stores no second copy of
a token that can run commands on the Mac.

## Tools

| Tool | What |
|---|---|
| `obs_status` | `host_offline`, `host_not_found`, `setup_error`, `not_installed`, `installing`, `stale`, `unreachable` or `installed`. Never healthy by default. |

## Development

    pip install -r requirements-dev.txt pytest-asyncio fastapi httpx
    pytest tests -q
