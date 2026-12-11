"""The ``aw-obs-studio`` MCP server over Streamable HTTP (``POST /mcp``). Known
remote-host errors come back as readable tool errors, never a 500 or a hang."""
from __future__ import annotations

import logging

from fastapi.concurrency import run_in_threadpool

from .. import host, registry, remote_host, secrets_client
from . import tools

log = logging.getLogger("aw_apps.obs-studio")

SERVER_NAME = "aw-obs-studio"
SERVER_VERSION = "1.0.0"

TOOLS_SCHEMA = tools.TOOLS

_KNOWN_ERRORS = (
    remote_host.NotConfigured,
    remote_host.HostOffline,
    remote_host.HostNotFound,
    remote_host.HostCommandFailed,
    host.AgentError,
    registry.RegistryError,
    secrets_client.SecretError,
)


def _result(req_id, text: str, is_error: bool) -> dict:
    return {"jsonrpc": "2.0", "id": req_id,
            "result": {"content": [{"type": "text", "text": text}],
                       "isError": is_error}}


async def handle_request(request: dict) -> dict | None:
    method = request.get("method", "")
    req_id = request.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32601, "message": f"Unknown method: {method}"}}

    params = request.get("params") or {}
    name = params.get("name", "")
    args = params.get("arguments") or {}

    handler = tools.HANDLERS.get(name)
    if not handler:
        return _result(req_id, f"Unknown tool: {name}", True)

    try:
        # Handlers use blocking urllib against aw-backend, so they must not
        # run on the event loop — a slow remote-host round trip would stall
        # every other app route in this process.
        text = await run_in_threadpool(handler, args)
    except _KNOWN_ERRORS as exc:
        return _result(req_id, str(exc), True)
    except Exception as exc:  # noqa: BLE001 — last resort, must not 500 the route
        log.exception("obs-studio MCP tool %s failed", name)
        return _result(req_id, f"{name} failed: {exc}", True)

    return _result(req_id, text, False)
