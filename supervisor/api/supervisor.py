"""Init file for Supervisor Supervisor RESTful API."""

import asyncio
from collections.abc import Awaitable
import logging
from typing import Any

from aiohttp import web
import voluptuous as vol

from ..const import (
    ATTR_ADDONS,
    ATTR_APPS_REPOSITORIES,
    ATTR_ARCH,
    ATTR_AUTO_UPDATE,
    ATTR_CHANNEL,
    ATTR_COUNTRY,
    ATTR_DEBUG,
    ATTR_DEBUG_BLOCK,
    ATTR_DETECT_BLOCKING_IO,
    ATTR_DIAGNOSTICS,
    ATTR_FEATURE_FLAGS,
    ATTR_HEALTHY,
    ATTR_ICON,
    ATTR_IP_ADDRESS,
    ATTR_LOGGING,
    ATTR_NAME,
    ATTR_ONE_SHOT,
    ATTR_OS_UPDATE_REPO,
    ATTR_REPOSITORY,
    ATTR_SLUG,
    ATTR_STATE,
    ATTR_SUPPORTED,
    ATTR_TIMEZONE,
    ATTR_UPDATE_AVAILABLE,
    ATTR_VERSION,
    ATTR_VERSION_LATEST,
    ATTR_VERSION_URL,
    ATTR_WAIT_BOOT,
    FeatureFlag,
    LogLevel,
    UpdateChannel,
)
from ..coresys import CoreSysAttributes
from ..exceptions import APIError
from ..store.validate import repositories
from ..utils.blockbuster import BlockBusterManager
from ..utils.sentry import close_sentry, init_sentry
from ..utils.validate import validate_timezone
from ..validate import version_tag, wait_boot
from .const import CONTENT_TYPE_TEXT, DetectBlockingIO
from .utils import api_process, api_process_raw, api_return_stats, api_validate

_LOGGER: logging.Logger = logging.getLogger(__name__)

# pylint: disable=no-value-for-parameter
SCHEMA_OPTIONS = vol.Schema(
    {
        vol.Optional(ATTR_CHANNEL): vol.Coerce(UpdateChannel),
        vol.Optional(ATTR_TIMEZONE): str,
        vol.Optional(ATTR_LOGGING): vol.Coerce(LogLevel),
        vol.Optional(ATTR_DEBUG): vol.Boolean(),
        vol.Optional(ATTR_DEBUG_BLOCK): vol.Boolean(),
        vol.Optional(ATTR_DIAGNOSTICS): vol.Boolean(),
        vol.Optional(ATTR_AUTO_UPDATE): vol.Boolean(),
        vol.Optional(ATTR_DETECT_BLOCKING_IO): vol.Coerce(DetectBlockingIO),
        vol.Optional(ATTR_COUNTRY): str,
        vol.Optional(ATTR_FEATURE_FLAGS): vol.Schema(
            {vol.Coerce(FeatureFlag): vol.Boolean()}
        ),
    }
)

SCHEMA_OPTIONS_V1 = SCHEMA_OPTIONS.extend(
    {
        vol.Optional(ATTR_APPS_REPOSITORIES): repositories,
        vol.Optional(ATTR_WAIT_BOOT): wait_boot,
    }
)

SCHEMA_VERSION = vol.Schema({vol.Optional(ATTR_VERSION): version_tag})


class APISupervisor(CoreSysAttributes):
    """Handle RESTful API for Supervisor functions."""

    def _info_data(self) -> dict[str, Any]:
        """Build supervisor info response."""
        return {
            ATTR_VERSION: self.sys_supervisor.version,
            ATTR_VERSION_LATEST: self.sys_supervisor.latest_version,
            ATTR_UPDATE_AVAILABLE: self.sys_supervisor.need_update,
            ATTR_CHANNEL: self.sys_updater.channel,
            ATTR_VERSION_URL: self.sys_version_url,
            ATTR_OS_UPDATE_REPO: self.sys_os_update_repo,
            ATTR_ARCH: self.sys_supervisor.arch,
            ATTR_SUPPORTED: self.sys_core.supported,
            ATTR_HEALTHY: self.sys_core.healthy,
            ATTR_IP_ADDRESS: str(self.sys_supervisor.ip_address),
            ATTR_TIMEZONE: self.sys_config.timezone,
            ATTR_LOGGING: self.sys_config.logging,
            ATTR_DEBUG: self.sys_config.debug,
            ATTR_DEBUG_BLOCK: self.sys_config.debug_block,
            ATTR_DIAGNOSTICS: self.sys_config.diagnostics,
            ATTR_AUTO_UPDATE: self.sys_updater.auto_update,
            ATTR_DETECT_BLOCKING_IO: BlockBusterManager.is_enabled(),
            ATTR_COUNTRY: self.sys_config.country,
            ATTR_FEATURE_FLAGS: {
                feature.value: self.sys_config.feature_flags.get(feature, False)
                for feature in FeatureFlag
            },
        }

    @api_process
    async def ping(self, request: web.Request) -> bool:
        """Return ok for signal that the API is ready."""
        return True

    @api_process
    async def info(self, request: web.Request) -> dict[str, Any]:
        """Return host information for v2 contract."""
        return self._info_data()

    @api_process
    async def info_v1(self, request: web.Request) -> dict[str, Any]:
        """Return host information."""
        data = self._info_data()
        # Deprecated
        data[ATTR_WAIT_BOOT] = self.sys_config.wait_boot
        data[ATTR_ADDONS] = [
            {
                ATTR_NAME: app.name,
                ATTR_SLUG: app.slug,
                ATTR_VERSION: app.version,
                ATTR_VERSION_LATEST: app.latest_version,
                ATTR_UPDATE_AVAILABLE: app.need_update,
                ATTR_STATE: app.raw_state,
                ATTR_REPOSITORY: app.repository,
                ATTR_ICON: app.with_icon,
            }
            for app in self.sys_apps.local.values()
        ]
        data[ATTR_APPS_REPOSITORIES] = [
            {ATTR_NAME: store.name, ATTR_SLUG: store.slug}
            for store in self.sys_store.all
        ]
        return data

    @api_process
    async def options(self, request: web.Request) -> None:
        """Set Supervisor options for v2 contract."""
        body = await api_validate(SCHEMA_OPTIONS, request)
        await self._options(body)

        await self.sys_updater.save_data()
        await self.sys_config.save_data()

        await self.sys_resolution.evaluate.evaluate_system()

    @api_process
    async def options_v1(self, request: web.Request) -> None:
        """Set Supervisor options."""
        body = await api_validate(SCHEMA_OPTIONS_V1, request)
        await self._options(body)

        if ATTR_WAIT_BOOT in body:
            # Deprecated
            self.sys_config.wait_boot = body[ATTR_WAIT_BOOT]

        # Save changes before processing apps in case of errors
        await self.sys_updater.save_data()
        await self.sys_config.save_data()

        # Remove: 2022.9
        if ATTR_APPS_REPOSITORIES in body:
            await asyncio.shield(
                self.sys_store.update_repositories(set(body[ATTR_APPS_REPOSITORIES]))
            )

        await self.sys_resolution.evaluate.evaluate_system()

    async def _options(self, body: dict[str, Any]) -> None:
        """Apply supervisor options."""

        # Timezone must be first as validation is incomplete
        # If a timezone is present we do that validation after in the executor
        if (
            ATTR_TIMEZONE in body
            and (timezone := body[ATTR_TIMEZONE]) != self.sys_config.timezone
        ):
            await self.sys_run_in_executor(validate_timezone, timezone)
            await self.sys_config.set_timezone(timezone)
            await self.sys_host.control.set_timezone(timezone)

        if ATTR_CHANNEL in body and body[ATTR_CHANNEL] != self.sys_updater.channel:
            self.sys_updater.channel = body[ATTR_CHANNEL]
            # Fetch the OS version for the new channel because the change dropped it
            if self.sys_os_update_repo:
                self.sys_create_task(self.sys_updater.fetch_data_for_channel())

        if ATTR_COUNTRY in body:
            self.sys_config.country = body[ATTR_COUNTRY]

        if ATTR_DEBUG in body:
            self.sys_config.debug = body[ATTR_DEBUG]

        if ATTR_DEBUG_BLOCK in body:
            self.sys_config.debug_block = body[ATTR_DEBUG_BLOCK]

        if ATTR_DIAGNOSTICS in body:
            self.sys_config.diagnostics = body[ATTR_DIAGNOSTICS]
            await self.sys_dbus.agent.set_diagnostics(body[ATTR_DIAGNOSTICS])

            if body[ATTR_DIAGNOSTICS]:
                init_sentry(self.coresys)
            else:
                close_sentry()

        if ATTR_LOGGING in body:
            self.sys_config.logging = body[ATTR_LOGGING]

        if ATTR_AUTO_UPDATE in body:
            self.sys_updater.auto_update = body[ATTR_AUTO_UPDATE]

        if detect_blocking_io := body.get(ATTR_DETECT_BLOCKING_IO):
            if detect_blocking_io == DetectBlockingIO.ON_AT_STARTUP:
                self.sys_config.detect_blocking_io = True
                detect_blocking_io = DetectBlockingIO.ON

            if detect_blocking_io == DetectBlockingIO.ON:
                BlockBusterManager.activate()
            elif detect_blocking_io == DetectBlockingIO.OFF:
                self.sys_config.detect_blocking_io = False
                BlockBusterManager.deactivate()

        if ATTR_FEATURE_FLAGS in body:
            for feature, enabled in body[ATTR_FEATURE_FLAGS].items():
                self.sys_config.set_feature_flag(feature, enabled)

    @api_process
    async def stats(self, request: web.Request) -> dict[str, Any]:
        """Return resource information for v2 contract (always one-shot)."""
        stats = await self.sys_supervisor.stats(one_shot=True)
        return api_return_stats(stats, legacy=False)

    @api_process
    async def stats_v1(self, request: web.Request) -> dict[str, Any]:
        """Return resource information."""
        one_shot = ATTR_ONE_SHOT in request.query
        stats = await self.sys_supervisor.stats(one_shot=one_shot)

        return api_return_stats(stats, legacy=True)

    @api_process
    async def update(self, request: web.Request) -> None:
        """Update Supervisor OS."""
        body = await api_validate(SCHEMA_VERSION, request)
        version = body.get(ATTR_VERSION)

        # Updating to a specific version is only possible in DEV. Without an
        # explicit version an update is only triggered when one is actually
        # available (in DEV need_update is always False, so a versionless
        # request is a no-op).
        if version is None and not self.sys_supervisor.need_update:
            raise APIError(
                f"No supervisor update available - {self.sys_supervisor.version!s}"
            )

        if not self.sys_dev:
            version = self.sys_updater.version_supervisor

        # update() is detached: this may return a task already started by a
        # concurrent call (manual or auto-update) instead of a new one. Await
        # it so this request reflects the real (possibly shared) result.
        if task := await self.sys_supervisor.update(version):
            await asyncio.shield(task)

    @api_process
    async def reload(self, request: web.Request) -> None:
        """Reload apps, configuration, etc."""
        await asyncio.gather(
            asyncio.shield(self.sys_updater.reload()),
            asyncio.shield(self.sys_homeassistant.secrets.reload()),
            asyncio.shield(self.sys_resolution.evaluate.evaluate_system()),
        )

    @api_process
    def repair(self, request: web.Request) -> Awaitable[None]:
        """Try to repair the local setup / overlayfs."""
        return asyncio.shield(self.sys_core.repair())

    @api_process
    def restart(self, request: web.Request) -> Awaitable[None]:
        """Soft restart Supervisor."""
        return asyncio.shield(self.sys_supervisor.restart())

    @api_process_raw(CONTENT_TYPE_TEXT, error_type=CONTENT_TYPE_TEXT)
    async def logs(self, request: web.Request) -> bytes:
        """Return supervisor Docker logs."""
        logs = await self.sys_supervisor.logs()
        return "\n".join(logs).encode(errors="replace")
