"""Backend sub-app mounted at ``/api/apps/obs-studio`` behind IdentityGuard."""
from __future__ import annotations

import json

from fastapi import Body, FastAPI, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import host, mcp_config, registry, remote_host, secrets_client, status
from .mcp import tools


def build_routes(ctx=None) -> FastAPI:
    app = FastAPI(title="obs-studio")

    @app.get("/status")
    async def get_status(remote_host_id: str = "", stream: str = ""):
        return await run_in_threadpool(_tool, "obs_status", {
            "remote_host_id": remote_host_id, "stream": stream}, True)

    def _guard(fn, *args):
        try:
            return {"ok": True, **fn(*args)}
        except (remote_host.NotConfigured, remote_host.HostOffline, remote_host.HostNotFound,
                remote_host.HostCommandFailed, host.AgentError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    @app.post("/install")
    async def post_install(remote_host_id: str = ""):
        return await run_in_threadpool(_guard, host.install, remote_host_id or None)

    def _tool(name: str, args: dict, flat: bool = False):
        """Run an MCP tool body and shape its error like the other routes."""
        try:
            data = json.loads(tools.HANDLERS[name](args))
            return data if flat else {"ok": True, "result": data}
        except (remote_host.NotConfigured, remote_host.HostOffline, remote_host.HostNotFound,
                remote_host.HostCommandFailed, host.AgentError, registry.RegistryError,
                secrets_client.SecretError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    @app.get("/streams")
    async def get_streams(remote_host_id: str = ""):
        return await run_in_threadpool(_tool, "obs_stream_list", {"remote_host_id": remote_host_id})

    @app.post("/streams")
    async def post_stream(spec: dict = Body(...)):
        return await run_in_threadpool(_tool, "obs_stream_add", spec)

    @app.delete("/streams/{stream}")
    async def delete_stream(stream: str, remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_stream_remove", {"stream": stream, "remote_host_id": remote_host_id})

    @app.post("/streams/{stream}/sync-secrets")
    async def post_sync(stream: str, remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_stream_sync_secrets", {"stream": stream, "remote_host_id": remote_host_id})

    @app.post("/streams/{stream}/bench")
    async def post_bench(stream: str, seconds: int = 120, with_streams: str = "",
                         remote_host_id: str = ""):
        extra = [i for i in with_streams.split(",") if i]
        return await run_in_threadpool(_tool, "obs_bench", {
            "stream": stream, "seconds": seconds, "with_streams": extra,
            "remote_host_id": remote_host_id})

    @app.post("/streams/{stream}/start")
    async def post_start(stream: str, takeover: bool = False, rtmp_server: str = "",
                         remote_host_id: str = ""):
        return await run_in_threadpool(_tool, "obs_start", {
            "stream": stream, "takeover": takeover, "rtmp_server": rtmp_server,
            "remote_host_id": remote_host_id})

    @app.post("/streams/{stream}/stop")
    async def post_stop(stream: str, remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_stop", {"stream": stream, "remote_host_id": remote_host_id})

    @app.get("/streams/{stream}/verify")
    async def get_verify(stream: str, remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_verify", {"stream": stream, "remote_host_id": remote_host_id})

    @app.get("/bench")
    async def get_bench(remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_bench", {"action": "result", "remote_host_id": remote_host_id})

    @app.post("/streams/{stream}/screenshot")
    async def post_screenshot(stream: str, remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_screenshot", {"stream": stream, "remote_host_id": remote_host_id})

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
