"""Backend sub-app mounted at ``/api/apps/obs-studio`` behind IdentityGuard."""
from __future__ import annotations

from fastapi import Body, FastAPI, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import host, mcp_config, remote_host, status
from .mcp import tools


def build_routes(ctx=None) -> FastAPI:
    app = FastAPI(title="obs-studio")

    @app.get("/status")
    async def get_status(remote_host_id: str = "") -> dict:
        return await run_in_threadpool(
            status.obs_status, tools.current_config(), remote_host_id or None)

    def _guard(fn, *args):
        try:
            return {"ok": True, **fn(*args)}
        except (remote_host.NotConfigured, remote_host.HostOffline, remote_host.HostNotFound,
                remote_host.HostCommandFailed, host.AgentError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    @app.post("/install")
    async def post_install(remote_host_id: str = ""):
        return await run_in_threadpool(_guard, host.install, remote_host_id or None)

    @app.post("/bench")
    async def post_bench(seconds: int = 120, remote_host_id: str = ""):
        return await run_in_threadpool(_guard, host.bench_start, seconds, remote_host_id or None)

    @app.get("/bench")
    async def get_bench(remote_host_id: str = ""):
        return await run_in_threadpool(_guard, host.bench_result, remote_host_id or None)

    @app.post("/screenshot")
    async def post_screenshot(remote_host_id: str = ""):
        return await run_in_threadpool(
            _guard, lambda h: host.screenshot(host_override=h), remote_host_id or None)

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
