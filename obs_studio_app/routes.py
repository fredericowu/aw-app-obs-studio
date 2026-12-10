"""Backend sub-app mounted at ``/api/apps/obs-studio`` behind IdentityGuard."""
from __future__ import annotations

from fastapi import Body, FastAPI, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import mcp_config, status
from .mcp import tools


def build_routes(ctx=None) -> FastAPI:
    app = FastAPI(title="obs-studio")

    @app.get("/status")
    async def get_status(remote_host_id: str = "") -> dict:
        return await run_in_threadpool(
            status.obs_status, tools.current_config(), remote_host_id or None)

    @app.get("/mcp.json")
    async def mcp_json() -> dict:
        return {"mcpServers": mcp_config.build_mcp_servers()}

    @app.post("/mcp")
    async def mcp_post(data: dict | list = Body(...)):
        from .mcp.http_handler import handle_request

        messages = data if isinstance(data, list) else [data]
        responses = [r for r in [await handle_request(m) for m in messages] if r is not None]
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses if isinstance(data, list) else responses[0])

    @app.get("/mcp")
    async def mcp_get():
        return Response(status_code=405)

    return app
