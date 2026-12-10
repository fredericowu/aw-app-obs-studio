"""Entrypoint (``aw-app.json`` runtime.entrypoint). No subprocess, no port:
every call is an HTTPS request to aw-backend's remote-hosts routes."""
from __future__ import annotations

import logging
import os

from . import mcp_config, remote_host, routes as routes_mod, settings
from .mcp import tools

log = logging.getLogger("aw_apps.obs-studio")


class ObsStudioAppPlugin:
    async def activate(self, ctx) -> None:
        self.ctx = ctx

        def _resolve_config() -> dict:
            return settings.resolve(dict(ctx.config or {}))

        remote_host.set_config_resolver(_resolve_config)
        tools.set_config_resolver(_resolve_config)
        ctx.routes.register(routes_mod.build_routes(ctx))
        port = int(os.environ.get("AW_PORT") or 9030)
        doc = mcp_config.write_mcp_json(ctx.package_dir, port)
        log.info("aw-app-obs-studio activated: mcp=%s remote-hosts=%s", sorted(doc["mcpServers"]),
                 "configured" if remote_host.configured() else remote_host.missing_settings())

    async def deactivate(self) -> None:
        log.info("aw-app-obs-studio deactivated")
