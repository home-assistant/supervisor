"""Init file for Supervisor Root RESTful API."""

import asyncio
import logging
from typing import Any

from aiohttp import web
import voluptuous as vol

from ..const import (
    ATTR_ARCH,
    ATTR_CHANNEL,
    ATTR_DOCKER,
    ATTR_FEATURES,
    ATTR_HASSOS,
    ATTR_HOMEASSISTANT,
    ATTR_HOSTNAME,
    ATTR_ICON,
    ATTR_LOGGING,
    ATTR_MACHINE,
    ATTR_MACHINE_ID,
    ATTR_NAME,
    ATTR_OPERATING_SYSTEM,
    ATTR_STATE,
    ATTR_SUPERVISOR,
    ATTR_SUPPORTED,
    ATTR_SUPPORTED_ARCH,
    ATTR_TIMEZONE,
    ATTR_VERSION_LATEST,
)
from ..coresys import CoreSysAttributes
from .const import (
    ATTR_AUTO_UPDATE_SUPERVISOR,
    ATTR_AVAILABLE_UPDATES,
    ATTR_PANEL_PATH,
    ATTR_UPDATE_TYPE,
)
from .utils import api_process, api_validate

_LOGGER: logging.Logger = logging.getLogger(__name__)

# pylint: disable=no-value-for-parameter
SCHEMA_RELOAD_UPDATES = vol.Schema(
    {vol.Optional(ATTR_AUTO_UPDATE_SUPERVISOR, default=True): vol.Boolean()}
)


class APIRoot(CoreSysAttributes):
    """Handle RESTful API for root functions."""

    @api_process
    async def info(self, request: web.Request) -> dict[str, Any]:
        """Show system info."""
        return {
            ATTR_SUPERVISOR: self.sys_supervisor.version,
            ATTR_HOMEASSISTANT: self.sys_homeassistant.version,
            ATTR_HASSOS: self.sys_os.version,
            ATTR_DOCKER: self.sys_docker.info.version,
            ATTR_HOSTNAME: self.sys_host.info.hostname,
            ATTR_OPERATING_SYSTEM: self.sys_host.info.operating_system,
            ATTR_FEATURES: self.sys_host.features,
            ATTR_MACHINE: self.sys_machine,
            ATTR_MACHINE_ID: self.sys_machine_id,
            ATTR_ARCH: self.sys_arch.default,
            ATTR_STATE: self.sys_core.state,
            ATTR_SUPPORTED_ARCH: self.sys_arch.supported,
            ATTR_SUPPORTED: self.sys_core.supported,
            ATTR_CHANNEL: self.sys_updater.channel,
            ATTR_LOGGING: self.sys_config.logging,
            ATTR_TIMEZONE: self.sys_timezone,
        }

    @api_process
    async def available_updates(self, request: web.Request) -> dict[str, Any]:
        """Return a list of items with available updates."""
        available_updates = []

        # Core
        if self.sys_homeassistant.need_update:
            available_updates.append(
                {
                    ATTR_UPDATE_TYPE: "core",
                    ATTR_PANEL_PATH: "/update-available/core",
                    ATTR_VERSION_LATEST: self.sys_homeassistant.latest_version,
                }
            )

        # Supervisor
        if self.sys_supervisor.need_update:
            available_updates.append(
                {
                    ATTR_UPDATE_TYPE: "supervisor",
                    ATTR_PANEL_PATH: "/update-available/supervisor",
                    ATTR_VERSION_LATEST: self.sys_supervisor.latest_version,
                }
            )

        # OS
        if self.sys_os.need_update:
            available_updates.append(
                {
                    ATTR_UPDATE_TYPE: "os",
                    ATTR_PANEL_PATH: "/update-available/os",
                    ATTR_VERSION_LATEST: self.sys_os.latest_version,
                }
            )

        # Apps
        available_updates.extend(
            {
                ATTR_UPDATE_TYPE: "addon",
                ATTR_NAME: app.name,
                ATTR_ICON: f"/addons/{app.slug}/icon" if app.with_icon else None,
                ATTR_PANEL_PATH: f"/update-available/{app.slug}",
                ATTR_VERSION_LATEST: app.latest_version,
            }
            for app in self.sys_apps.installed
            if app.need_update
        )

        return {ATTR_AVAILABLE_UPDATES: available_updates}

    @api_process
    async def refresh_updates(self, request: web.Request) -> None:
        """Refresh All system updates information."""
        await asyncio.shield(
            asyncio.gather(self.sys_updater.reload(), self.sys_store.reload())
        )

    @api_process
    async def reload_updates(self, request: web.Request) -> None:
        """Refresh updater update information."""
        body = await api_validate(SCHEMA_RELOAD_UPDATES, request)
        await self.sys_updater.reload(
            auto_update_supervisor=body[ATTR_AUTO_UPDATE_SUPERVISOR]
        )
