"""Entrypoint (``aw-app.json`` runtime.entrypoint). No subprocess, no port:
every call is an HTTPS request to aw-backend's remote-hosts routes."""
from __future__ import annotations

import asyncio
import logging
import os

from . import mcp_config, monitor, office_feed, registry, remote_host, routes as routes_mod, settings, status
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
        self._register_monitor(ctx, _resolve_config)
        self._register_office_feed(ctx)
        port = int(os.environ.get("AW_PORT") or 9030)
        doc = mcp_config.write_mcp_json(ctx.package_dir, port)
        log.info("aw-app-obs-studio activated: mcp=%s remote-hosts=%s", sorted(doc["mcpServers"]),
                 "configured" if remote_host.configured() else remote_host.missing_settings())

    def _register_monitor(self, ctx, resolve) -> None:
        """One leader-leased recurring check for every stream (a stream added later is
        picked up on the next tick: the task reads the registry each time). The interval
        is a callable, so a Settings save takes effect without a restart."""
        async def _tick() -> None:
            if not remote_host.configured():
                return
            await asyncio.to_thread(monitor.run_once, dict(ctx.config or {}))

        try:
            ctx.watchdog.register("obs-health-monitor", _tick,
                                  lambda: float(resolve()["monitor_interval_s"]), run_immediately=False)
        except Exception as exc:  # noqa: BLE001
            log.warning("obs-studio: health monitor not registered: %s", exc)

    def _register_office_feed(self, ctx) -> None:
        """The Office feed sender: one leader-leased 30 s task. Streams without ``office_feed``
        are skipped inside it, so with none enabled it only reads the registry."""
        def _intended(config: dict) -> set:
            st = status.with_streams(status.obs_status(config), registry.Registry().list())
            return {sid for sid, e in (st.get("streams") or {}).items()
                    if (e["intended"] if e.get("intended") is not None else e.get("streaming")) is True}

        feeder = office_feed.Feeder(intended=_intended, alert=monitor.send_telegram)

        async def _tick() -> None:
            if not remote_host.configured():
                return
            await asyncio.to_thread(feeder.run_once, dict(ctx.config or {}))

        try:
            ctx.watchdog.register("obs-office-feed", _tick, lambda: office_feed.FEED_EVERY_S, run_immediately=False)
        except Exception as exc:  # noqa: BLE001
            log.warning("obs-studio: office feed not registered: %s", exc)

    async def deactivate(self) -> None:
        log.info("aw-app-obs-studio deactivated")
