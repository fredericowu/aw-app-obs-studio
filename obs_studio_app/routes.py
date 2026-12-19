"""Backend sub-app mounted at ``/api/apps/obs-studio`` behind IdentityGuard."""
from __future__ import annotations

import json

from fastapi import Body, FastAPI, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from . import host, mcp_config, needs_action, registry, remote_host, scope, secrets_client, status
from .mcp import tools
from .panel import PANEL_HTML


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
                secrets_client.SecretError, scope.ScopeError) as exc:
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

    @app.get("/monitor")
    async def get_monitor(stream: str = ""):
        return await run_in_threadpool(_tool, "obs_monitor_status", {"stream": stream})

    @app.post("/monitor/apply")
    async def post_monitor_apply(body: dict = Body(...)):
        """Tell the Mac the global restart policy NOW, instead of at the next monitor check.
        The panel orders it: restricting goes here first and then saves; relaxing saves first
        and then comes here. Returns what the Mac says it holds."""
        def _apply():
            ar, cap = body.get("auto_restart"), body.get("restart_cap_per_hour")
            if not isinstance(ar, bool) or not isinstance(cap, int) or isinstance(cap, bool) or not 0 <= cap <= 20:
                return JSONResponse({"ok": False, "error": "auto_restart must be true or false and "
                                     "restart_cap_per_hour 0-20"}, status_code=400)
            return _guard(lambda: {"agent": host.agent_settings(ar, cap)})
        return await run_in_threadpool(_apply)

    @app.post("/ensure-scope")
    async def post_ensure_scope(scope: str = "", dry_run: bool = False):
        return await run_in_threadpool(_tool, "obs_ensure_scope", {"scope": scope, "dry_run": dry_run})

    @app.post("/streams/{stream}/reconcile")
    async def post_reconcile(stream: str, remote_host_id: str = ""):
        return await run_in_threadpool(
            _tool, "obs_stream_reconcile", {"stream": stream, "remote_host_id": remote_host_id})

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
        out = await run_in_threadpool(
            _tool, "obs_verify", {"stream": stream, "remote_host_id": remote_host_id})
        if isinstance(out, dict) and out.get("ok") is True and isinstance(out.get("result"), dict):
            out["needs_action"] = needs_action.from_verify(stream, out["result"])
        return out

    @app.patch("/streams/{stream}")
    async def patch_stream(stream: str, changes: dict = Body(...)):
        """Edit a stopped stream. The body is the tool's own arguments, so a key
        VALUE is refused there; the browser sends secret NAMES only."""
        return await run_in_threadpool(_tool, "obs_stream_update", {**changes, "stream": stream})

    @app.post("/streams/{stream}/restart")
    async def post_restart(stream: str, takeover: bool = False, rtmp_server: str = "",
                           remote_host_id: str = ""):
        return await run_in_threadpool(_tool, "obs_restart", {
            "stream": stream, "takeover": takeover, "rtmp_server": rtmp_server,
            "remote_host_id": remote_host_id})

    @app.get("/streams/{stream}/screenshot.png")
    async def get_screenshot_png(stream: str, remote_host_id: str = ""):
        """The stream's current program output as an image, for the panel's own
        <img>. The same tool the agents use; the file lands in .tmp/obs-studio."""
        def _shot():
            try:
                data = json.loads(tools.HANDLERS["obs_screenshot"](
                    {"stream": stream, "remote_host_id": remote_host_id}))
                with open(data["path"], "rb") as fh:
                    return Response(fh.read(), media_type="image/png",
                                    headers={"Cache-Control": "no-store"})
            except (remote_host.NotConfigured, remote_host.HostOffline, remote_host.HostNotFound,
                    remote_host.HostCommandFailed, host.AgentError, registry.RegistryError,
                    OSError, KeyError) as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
        return await run_in_threadpool(_shot)

    @app.get("/hosts")
    async def get_hosts():
        def _hosts():
            try:
                return {"ok": True, "hosts": remote_host.list_hosts()}
            except (remote_host.NotConfigured, RuntimeError) as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
        return await run_in_threadpool(_hosts)

    @app.get("/panel", response_class=HTMLResponse)
    async def get_panel() -> HTMLResponse:
        return HTMLResponse(PANEL_HTML)

    @app.get("/panel/state")
    async def get_panel_state(remote_host_id: str = ""):
        """One read for the whole panel: host, the registry's streams (secret
        NAMES, never values) merged with what the Mac reports, and Needs action."""
        def _state():
            cfg = tools.current_config()
            st = json.loads(tools.HANDLERS["obs_status"]({"remote_host_id": remote_host_id}))
            shipped = host.shipped_agent_version()
            reg = registry.Registry().list()
            streams = {}
            for sid, spec in sorted(reg.items()):
                streams[sid] = {"spec": spec, **((st.get("streams") or {}).get(sid) or {})}
            for sid, entry in (st.get("streams") or {}).items():
                streams.setdefault(sid, entry)
            return {"ok": True, "remote_host_id": st.get("remote_host_id") or cfg.get("remote_host_id", ""),
                    "max_streams": cfg.get("max_streams"), "host_state": st.get("state"),
                    "host_error": st.get("error"), "agent_version": st.get("agent_version"),
                    "shipped_agent_version": shipped, "install_phase": st.get("phase"),
                    "streams": streams, "needs_action": needs_action.from_status(st, shipped)}
        return await run_in_threadpool(_state)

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
