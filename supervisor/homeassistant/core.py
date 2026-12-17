"""Home Assistant control object."""

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import re
import secrets
import shutil
from typing import Final

from awesomeversion import AwesomeVersion
from dbus_fast import Variant

from supervisor.utils import remove_colors

from ..bus import EventListener
from ..const import BusEvent, CoreState
from ..coresys import CoreSys
from ..dbus.const import StartUnitMode, StopUnitMode, UnitActiveState
from ..dbus.systemd import ExecStartEntry
from ..docker.const import ContainerState
from ..docker.homeassistant import HASS_DOCKER_NAME, DockerHomeAssistant
from ..docker.monitor import DockerContainerStateEvent
from ..docker.stats import DockerStats
from ..docker.utils import normalize_image_name
from ..exceptions import (
    DBusObjectError,
    DBusSystemdNoSuchUnit,
    DockerContainerNotFoundError,
    DockerContainerNotRunningError,
    DockerError,
    DockerRegistryRateLimitExceeded,
    DockerStatsTimeoutError,
    HassioError,
    HomeAssistantCrashError,
    HomeAssistantError,
    HomeAssistantJobError,
    HomeAssistantNotRunningError,
    HomeAssistantSocketDirsError,
    HomeAssistantStartupTimeout,
    HomeAssistantStatsTimeoutError,
    HomeAssistantUnknownError,
    HomeAssistantUpdateAlreadyInstalledError,
    HomeAssistantUpdateError,
    HomeAssistantUpdateImageError,
    JobException,
    SupervisorUpdateError,
)
from ..jobs import ChildJobSyncFilter
from ..jobs.const import JOB_GROUP_HOME_ASSISTANT_CORE, JobConcurrency, JobThrottle
from ..jobs.decorator import Job, JobCondition
from ..jobs.job_group import JobGroup
from ..resolution.const import ContextType, IssueType
from ..utils.sentry import async_capture_exception
from .const import (
    LANDINGPAGE,
    SAFE_MODE_FILENAME,
    WATCHDOG_MAX_ATTEMPTS,
    WATCHDOG_RETRY_SECONDS,
    WATCHDOG_THROTTLE_MAX_CALLS,
    WATCHDOG_THROTTLE_PERIOD,
)
from .frontend_check import verify_frontend

_LOGGER: logging.Logger = logging.getLogger(__name__)

SECONDS_BETWEEN_API_CHECKS: Final[int] = 5
INSTALL_RETRY_WAIT_SECS: Final[int] = 30
# Core Stage 1 and some wiggle room
STARTUP_API_RESPONSE_TIMEOUT: Final[timedelta] = timedelta(minutes=10)
# All stages plus event start timeout and some wiggle rooom
STARTUP_API_CHECK_RUNNING_TIMEOUT: Final[timedelta] = timedelta(minutes=15)
# While database migration is running, the timeout will be extended
DATABASE_MIGRATION_TIMEOUT: Final[timedelta] = timedelta(
    seconds=SECONDS_BETWEEN_API_CHECKS * 10
)
RE_YAML_ERROR = re.compile(r"homeassistant\.util\.yaml")

# Transient systemd units used to hold Core's host port(s) during boot. The
# socket is paired with a no-op oneshot service (RemainAfterExit) so systemd
# always has a valid activation target -- otherwise it would tear the socket
# down on the first connection attempt before Core is ready.
_PORT_RESERVE_UNIT: Final = "homeassistant-core-port-reserve.socket"
_PORT_RESERVE_SERVICE: Final = "homeassistant-core-port-reserve.service"
_PORT_RESERVE_TIMEOUT: Final = 10
_TERMINAL_STATES: Final = {UnitActiveState.INACTIVE, UnitActiveState.FAILED}


def _format_bind_address(host: str, port: int) -> str:
    """Format a host/port pair for a systemd ``Listen`` directive.

    IPv6 addresses must be bracketed (e.g. ``[::]:8123``) or systemd rejects
    them; plain ``host:port`` is used for IPv4 addresses/hostnames.
    """
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


@dataclass
class ConfigResult:
    """Return object from config check."""

    valid: bool
    log: str


class HomeAssistantCore(JobGroup):
    """Home Assistant core object for handle it."""

    def __init__(self, coresys: CoreSys):
        """Initialize Home Assistant object."""
        super().__init__(coresys, JOB_GROUP_HOME_ASSISTANT_CORE)
        self.instance: DockerHomeAssistant = DockerHomeAssistant(coresys)
        self._error_state: bool = False
        self._watchdog_listener: EventListener | None = None
        self._port_reserved: bool = False
        self._port_lock = asyncio.Lock()

    @property
    def error_state(self) -> bool:
        """Return True if system is in error."""
        return self._error_state

    def clear_error_state(self) -> None:
        """Clear error state once Core was observed running again."""
        if self._error_state:
            _LOGGER.info("Home Assistant Core is running again, clearing error state")
            self._error_state = False

    async def load(self) -> None:
        """Prepare Home Assistant object."""
        self._watchdog_listener = self.sys_bus.register_event(
            BusEvent.DOCKER_CONTAINER_STATE_CHANGE, self.watchdog_container
        )
        self.sys_bus.register_event(
            BusEvent.SUPERVISOR_STATE_CHANGE, self._supervisor_state_changed
        )

        stored_version = self.sys_homeassistant.version
        try:
            # Evaluate Version if we lost this information
            if stored_version:
                version = stored_version
            else:
                self.sys_homeassistant.version = (
                    version
                ) = await self.instance.get_latest_version()

            await self.instance.attach(version=version, skip_state_event_if_down=True)

            # Ensure we are using correct image for this system (unless user has overridden it)
            if (
                not self.sys_homeassistant.override_image
                and self.sys_homeassistant.default_image_known
            ):
                await self._check_image(version)
        except DockerError:
            _LOGGER.info(
                "No Home Assistant Docker image %s found.", self.sys_homeassistant.image
            )
            # The image of an installed Core got lost (e.g. Docker storage was
            # wiped). Reinstall that version instead of installing the latest
            # release through the landingpage.
            if (
                stored_version
                and stored_version != LANDINGPAGE
                and await self._reinstall(stored_version)
            ):
                return
            await self.install_landingpage()
        else:
            self.sys_homeassistant.version = self.instance.version or version
            self.sys_homeassistant.set_image(self.instance.image)
            await self.sys_homeassistant.save_data()

        # Start landingpage
        if self.instance.version != LANDINGPAGE:
            return

        _LOGGER.info("Starting HomeAssistant landingpage")
        if not await self.instance.is_running():
            with suppress(HomeAssistantError):
                await self.start()

    @Job(
        name="home_assistant_core_install_landing_page",
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def install_landingpage(self) -> None:
        """Install a landing page."""
        # Try to use a preinstalled landingpage
        try:
            await self.instance.attach(
                version=LANDINGPAGE, skip_state_event_if_down=True
            )
        except DockerError:
            pass
        else:
            _LOGGER.info("Using preinstalled landingpage")
            self.sys_homeassistant.version = LANDINGPAGE
            self.sys_homeassistant.set_image(self.instance.image)
            await self.sys_homeassistant.save_data()
            return

        _LOGGER.info("Setting up Home Assistant landingpage")
        while True:
            # Pull only an image the custom version file names
            if not (
                self.sys_homeassistant.override_image
                or self.sys_homeassistant.default_image_known
            ):
                await self.sys_updater.reload()

            if (
                self.sys_homeassistant.override_image
                or self.sys_homeassistant.default_image_known
            ):
                install_image = self.sys_homeassistant.install_image
                try:
                    await self.instance.install(LANDINGPAGE, image=install_image)
                except DockerError, JobException:
                    pass
                except Exception as err:  # pylint: disable=broad-except
                    await async_capture_exception(err)
                else:
                    self.sys_homeassistant.version = LANDINGPAGE
                    self.sys_homeassistant.set_image(install_image)
                    await self.sys_homeassistant.save_data()
                    return
            else:
                _LOGGER.warning(
                    "Home Assistant image unknown until the version file is fetched"
                )

            _LOGGER.warning(
                "Failed to install landingpage, retrying after %ssec",
                INSTALL_RETRY_WAIT_SECS,
            )
            await asyncio.sleep(INSTALL_RETRY_WAIT_SECS)

    async def _check_image(self, version: AwesomeVersion) -> None:
        """Ensure Core uses the default image for this system."""
        default_image = self.sys_homeassistant.default_image
        old_image, old_version = self.instance.image, self.instance.version
        if not self.sys_version_url:
            await self.instance.check_image(version, default_image)
            self.sys_homeassistant.set_image(default_image)
            return

        # Docker resolves "example/core" and "docker.io/example/core" to one image
        if normalize_image_name(old_image) == normalize_image_name(default_image):
            await self.instance.check_image(version, old_image)
            self.sys_homeassistant.set_image(default_image)
            return

        # Keep the current image until the image from a custom version file is pulled
        try:
            await self.instance.install(version, image=default_image)
        except DockerError, JobException:
            _LOGGER.warning(
                "Can't pull Home Assistant image %s, keeping %s",
                default_image,
                old_image,
            )
            return

        try:
            await self.instance.stop()
        except DockerError, JobException:
            _LOGGER.warning(
                "Can't stop Home Assistant to switch to image %s, keeping %s",
                default_image,
                old_image,
            )
            return

        self.sys_homeassistant.set_image(default_image)
        if old_image and old_version:
            with suppress(DockerError):
                await self.sys_docker.remove_image(old_image, old_version)

    async def _reinstall(self, version: AwesomeVersion) -> bool:
        """Reinstall the lost image of an installed Home Assistant version.

        Return False if the image could not be pulled.
        """
        image = self.sys_homeassistant.install_image
        _LOGGER.info("Reinstalling Home Assistant %s", version)
        while True:
            try:
                await self.instance.install(version, image=image)
                break
            except DockerRegistryRateLimitExceeded:
                _LOGGER.warning(
                    "Rate limit reached while reinstalling Home Assistant,"
                    " retrying in %ssec",
                    INSTALL_RETRY_WAIT_SECS,
                )
                await asyncio.sleep(INSTALL_RETRY_WAIT_SECS)
            except DockerError, JobException:
                _LOGGER.warning(
                    "Could not reinstall Home Assistant %s,"
                    " installing latest version instead",
                    version,
                )
                return False

        self.sys_homeassistant.version = self.instance.version or version
        self.sys_homeassistant.set_image(image)
        await self.sys_homeassistant.save_data()
        return True

    @Job(
        name="home_assistant_core_install",
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
        # We assume for now the docker image pull is 100% of this task. But from
        # a user perspective that isn't true. Other steps that take time which
        # is not accounted for in progress include: image cleanup and Home
        # Assistant start. The reference is scoped to the Home Assistant
        # container so a Supervisor self-update done first (which also pulls an
        # image via docker_interface_install) does not count towards this job.
        child_job_syncs=[
            ChildJobSyncFilter(
                "docker_interface_install",
                reference=HASS_DOCKER_NAME,
                progress_allocation=1.0,
            )
        ],
    )
    async def install(self) -> None:
        """Install Home Assistant Core."""
        _LOGGER.info("Home Assistant setup")
        stop_progress_log = asyncio.Event()

        async def _periodic_progress_log() -> None:
            """Log installation progress periodically for user visibility."""
            while not stop_progress_log.is_set():
                try:
                    await asyncio.wait_for(stop_progress_log.wait(), timeout=15)
                except TimeoutError:
                    if (job := self.instance.active_job) and job.progress:
                        _LOGGER.info(
                            "Downloading Home Assistant Core image, %d%%",
                            int(job.progress),
                        )
                    else:
                        _LOGGER.info("Home Assistant Core installation in progress")

        progress_task = self.sys_create_background_task(_periodic_progress_log())
        install_image = self.sys_homeassistant.install_image
        try:
            while True:
                # read homeassistant tag and install it
                if not self.sys_homeassistant.latest_version:
                    await self.sys_updater.reload()

                if not (to_version := self.sys_homeassistant.latest_version):
                    _LOGGER.warning(
                        "Updater has no Home Assistant version information yet. Retrying in"
                        " %ssec",
                        INSTALL_RETRY_WAIT_SECS,
                    )
                    await asyncio.sleep(INSTALL_RETRY_WAIT_SECS)
                    continue

                # Supervisor must always be updated before Core to avoid
                # incompatibilities between a newer Core and an older Supervisor.
                # Cache need_update: it's checked twice below and must reflect
                # the same value both times.
                supervisor_needs_update = self.sys_supervisor.need_update
                if supervisor_needs_update and not self.sys_updater.auto_update:
                    _LOGGER.warning(
                        "Supervisor has a pending update but auto-update is"
                        " disabled. Installing Home Assistant Core anyway —"
                        " unknown issues may occur"
                    )
                elif supervisor_needs_update:
                    _LOGGER.info(
                        "Supervisor has a pending update and must be updated"
                        " before installing Home Assistant Core. Updating Supervisor first"
                    )
                    try:
                        if task := await self.sys_supervisor.update():
                            await task
                    except SupervisorUpdateError as err:
                        _LOGGER.warning(
                            "Supervisor update failed, retrying in %ssec: %s",
                            INSTALL_RETRY_WAIT_SECS,
                            err,
                        )
                        await asyncio.sleep(INSTALL_RETRY_WAIT_SECS)
                        continue

                try:
                    install_image = self.sys_homeassistant.install_image
                    await self.instance.update(to_version, image=install_image)
                    self.sys_homeassistant.version = self.instance.version or to_version
                    break
                except DockerError, JobException:
                    pass
                except Exception as err:  # pylint: disable=broad-except
                    await async_capture_exception(err)

                _LOGGER.warning(
                    "Error on Home Assistant installation. Retrying in %ssec",
                    INSTALL_RETRY_WAIT_SECS,
                )
                await asyncio.sleep(INSTALL_RETRY_WAIT_SECS)
        finally:
            stop_progress_log.set()
            await progress_task

        _LOGGER.info("Home Assistant docker now installed")
        self.sys_homeassistant.set_image(install_image)
        await self.sys_homeassistant.save_data()

        # finishing
        try:
            _LOGGER.info("Starting Home Assistant")
            await self.start()
        except HomeAssistantError:
            _LOGGER.error("Can't start Home Assistant!")

        # Cleanup
        with suppress(DockerError):
            await self.instance.cleanup()

    @Job(
        name="home_assistant_core_update",
        conditions=[
            JobCondition.FREE_SPACE,
            JobCondition.HEALTHY,
            JobCondition.INTERNET_HOST,
            JobCondition.PLUGINS_UPDATED,
            JobCondition.SUPERVISOR_UPDATED,
        ],
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
        # We assume for now the docker image pull is 100% of this task. But from
        # a user perspective that isn't true. Other steps that take time which
        # is not accounted for in progress include: partial backup, image
        # cleanup, and Home Assistant restart
        child_job_syncs=[
            ChildJobSyncFilter(
                "docker_interface_install",
                reference=HASS_DOCKER_NAME,
                progress_allocation=1.0,
            )
        ],
    )
    async def update(
        self,
        version: AwesomeVersion | None = None,
        backup: bool | None = False,
        validation_complete: asyncio.Event | None = None,
    ) -> None:
        """Update HomeAssistant version."""
        to_version = version or self.sys_homeassistant.latest_version
        if not to_version:
            raise HomeAssistantUpdateError(
                "Cannot determine latest version of Home Assistant for update",
                _LOGGER.error,
            )

        old_image = self.sys_homeassistant.image
        install_image = self.sys_homeassistant.install_image
        rollback_version = (
            self.sys_homeassistant.version if not self.error_state else None
        )
        running = await self.instance.is_running()
        exists = await self.instance.exists()

        if exists and to_version == self.instance.version:
            raise HomeAssistantUpdateAlreadyInstalledError(
                _LOGGER.warning, version=str(to_version)
            )

        # If being run in the background, notify caller that validation has completed
        if validation_complete:
            validation_complete.set()

        if backup:
            await self.sys_backups.do_backup_partial(
                name=f"core_{self.instance.version}",
                homeassistant=True,
            )

        # process an update
        async def _install_image(to_version: AwesomeVersion) -> None:
            """Pull the Home Assistant image for the given version."""
            _LOGGER.info("Updating Home Assistant to version %s", to_version)
            try:
                await self.instance.update(to_version, image=install_image)
            except DockerError as err:
                raise HomeAssistantUpdateImageError(
                    _LOGGER.warning, version=str(to_version)
                ) from err

        async def _start_update(to_version: AwesomeVersion) -> None:
            """Record the new version, (re)start Core and persist the change."""
            self.sys_homeassistant.version = self.instance.version or to_version
            self.sys_homeassistant.set_image(install_image)

            if running:
                await self.start()
            _LOGGER.info("Successfully started Home Assistant %s", to_version)

            # Successful - last step
            await self.sys_homeassistant.save_data()

        # A failed image install (e.g. the version does not exist) leaves the
        # running Core untouched, so bubble it out rather than masking it with
        # the health check below.
        await _install_image(to_version)

        # The image is in place; a start failure here defers to the health
        # check below to decide on a rollback.
        try:
            await _start_update(to_version)
        except HomeAssistantError as err:
            _LOGGER.debug("Error starting Home Assistant after update: %s", err)

        # If Core wasn't running on entry, the caller is responsible for
        # starting it (e.g. backup restore, which stops and removes Core
        # before calling update() and starts it later in its own stage).
        # _update() correspondingly skipped the start step, so there is no
        # running Core to health-check. Returning early avoids a spurious
        # rollback that would otherwise overwrite the freshly installed
        # image with the previous version. Nothing removes the previous
        # image later, so clean it up here.
        if not running:
            with suppress(DockerError):
                await self.instance.cleanup(old_image=old_image)
            return

        if not self.error_state and rollback_version:
            try:
                data = await self.sys_homeassistant.api.get_config()
            except HomeAssistantError:
                # The API stopped responding between the update and now
                self._error_state = True
            else:
                components = data.get("components", [])
                # Verify that the integrations needed to serve the frontend
                # are loaded
                for required in ("http", "frontend", "websocket_api"):
                    if required not in components:
                        _LOGGER.error("API responds but %s is not loaded", required)
                        self._error_state = True
                # Probe the public HTTP/WS endpoints as an external client
                # would, to catch cases where integrations are listed as
                # loaded but the endpoints don't actually function.
                if not self._error_state and not await verify_frontend(self.coresys):
                    self._error_state = True
                if not self._error_state:
                    # Health checks passed, clean up old image
                    with suppress(DockerError):
                        await self.instance.cleanup(old_image=old_image)
                    return

        # Update going wrong, revert it
        if self.error_state and rollback_version:
            _LOGGER.critical("HomeAssistant update failed -> rollback!")
            self.sys_resolution.create_issue(
                IssueType.UPDATE_ROLLBACK, ContextType.CORE, reference=str(to_version)
            )

            # Make a copy of the current log file if it exists
            logfile = self.sys_config.path_homeassistant / "home-assistant.log"
            if await self.sys_run_in_executor(logfile.exists):
                rollback_log = (
                    self.sys_config.path_homeassistant / "home-assistant-rollback.log"
                )

                await self.sys_run_in_executor(shutil.copy, logfile, rollback_log)
                _LOGGER.info(
                    "A backup of the logfile is stored in /config/home-assistant-rollback.log"
                )
            await _install_image(rollback_version)
            await _start_update(rollback_version)
        else:
            self.sys_resolution.create_issue(
                IssueType.UPDATE_FAILED, ContextType.CORE, reference=str(to_version)
            )
            raise HomeAssistantUpdateError

    @Job(
        name="home_assistant_core_start",
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def start(self) -> None:
        """Run Home Assistant docker."""
        if await self.instance.is_running():
            _LOGGER.warning("Home Assistant is already running!")
            return

        await self._prepare_run_dirs()

        async with self.port_released():
            # Instance/Container exists, simple start
            if await self.instance.is_initialize():
                try:
                    await self.instance.start()
                except DockerError as err:
                    raise HomeAssistantError from err
            # No Instance/Container found, extended start
            else:
                # Create new API token
                previous_token = self.sys_homeassistant.supervisor_token
                self.sys_homeassistant.supervisor_token = secrets.token_hex(56)
                await self.sys_homeassistant.save_data()

                # Write audio settings
                await self.sys_homeassistant.write_pulse()

                try:
                    await self.instance.run(
                        restore_job_id=self.sys_backups.current_restore
                    )
                except DockerError as err:
                    # Restore only the token issued before this attempt.
                    with suppress(DockerError):
                        if (
                            previous_token
                            and await self.instance.container_uses_supervisor_token(
                                previous_token
                            )
                        ):
                            self.sys_homeassistant.supervisor_token = previous_token
                            await self.sys_homeassistant.save_data()
                    raise HomeAssistantError from err

        await self._block_till_run()

    async def _prepare_run_dirs(self) -> None:
        """Create the folders Core's socket mounts need."""
        # Bind mount sources must exist before every container start, and the
        # run folder is a tmpfs that does not survive a host reboot
        if not self.sys_homeassistant.api.supports_unix_socket:
            return

        try:
            await self.sys_run_in_executor(self.sys_homeassistant.ensure_run_dirs)
        except OSError as err:
            _LOGGER.error("Can't create socket folders for Home Assistant: %s", err)
            raise HomeAssistantSocketDirsError from err

    @Job(
        name="home_assistant_core_stop",
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def stop(self, *, remove_container: bool = False) -> None:
        """Stop Home Assistant Docker."""
        try:
            return await self.instance.stop(remove_container=remove_container)
        except DockerError as err:
            raise HomeAssistantError from err

    @Job(
        name="home_assistant_core_restart",
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def restart(self, *, safe_mode: bool = False) -> None:
        """Restart Home Assistant Docker."""
        # Create safe mode marker file if necessary
        if safe_mode:
            _LOGGER.debug("Creating safe mode marker file.")
            await self.sys_run_in_executor(
                (self.sys_config.path_homeassistant / SAFE_MODE_FILENAME).touch
            )

        await self._prepare_run_dirs()
        async with self.port_released():
            try:
                await self.instance.restart()
            except DockerError as err:
                raise HomeAssistantError from err

        await self._block_till_run()

    @Job(
        name="home_assistant_core_rebuild",
        on_condition=HomeAssistantJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def rebuild(self, *, safe_mode: bool = False) -> None:
        """Rebuild Home Assistant Docker container."""
        # Create safe mode marker file if necessary
        if safe_mode:
            _LOGGER.debug("Creating safe mode marker file.")
            await self.sys_run_in_executor(
                (self.sys_config.path_homeassistant / SAFE_MODE_FILENAME).touch
            )

        with suppress(DockerError):
            await self.instance.stop()
        await self.start()

    async def stats(self, *, one_shot: bool = False) -> DockerStats:
        """Return stats of Home Assistant."""
        try:
            return await self.instance.stats(one_shot=one_shot)
        except (DockerContainerNotFoundError, DockerContainerNotRunningError) as err:
            raise HomeAssistantNotRunningError(_LOGGER.warning) from err
        except DockerStatsTimeoutError as err:
            raise HomeAssistantStatsTimeoutError(_LOGGER.error) from err
        except DockerError as err:
            _LOGGER.error(
                "Could not get stats of container for Home Assistant: %s", err
            )
            raise HomeAssistantUnknownError from err

    def is_running(self) -> Awaitable[bool]:
        """Return True if Docker container is running.

        Return a coroutine.
        """
        return self.instance.is_running()

    def is_failed(self) -> Awaitable[bool]:
        """Return True if a Docker container is failed state.

        Return a coroutine.
        """
        return self.instance.is_failed()

    @property
    def in_progress(self) -> bool:
        """Return True if a task is in progress."""
        return self.instance.in_progress or self.active_job is not None

    async def reserve_port(self) -> None:
        """Reserve Core's host TCP port(s) using a transient systemd socket.

        Used by the Supervisor boot flow to keep host-network apps from
        grabbing Core's port while they boot ahead of Core. Core runs with
        --network=host, so Supervisor (on the ``hassio`` Docker bridge
        network) can't bind the port itself -- instead systemd is asked to
        bind a transient ``.socket`` unit for each host, paired atomically
        (via ``aux``) with a no-op oneshot service so it has a valid
        activation target.

        ``start`` and ``restart`` run inside ``port_released``, which keeps
        the same lock held until their container is up, so a reservation can
        neither interleave with a Core start nor be created once Core runs.

        Failing to reserve is non-fatal: boot continues without the
        protection. Whether the units may still hold the port afterwards is
        tracked in ``_port_reserved`` so ``port_released`` keeps retrying.
        """
        async with self._port_lock:
            if await self.is_running():
                _LOGGER.debug("Home Assistant Core is running, no port reservation")
                return
            await self._reserve_port()

    async def _reserve_port(self) -> None:
        """Create the reservation units with the port lock held."""
        hosts = self.sys_homeassistant.http_server_host or ["0.0.0.0", "::"]
        port = self.sys_homeassistant.api_port

        if not self.sys_dbus.systemd.is_connected:
            _LOGGER.warning(
                "Cannot reserve Core port(s) %s:%d: systemd D-Bus not connected",
                hosts,
                port,
            )
            return

        # Clean up any unit left behind by a crashed Supervisor boot -- systemd
        # refuses to redefine a transient unit that's still loaded under the
        # same name, even with mode=replace.
        if not await self._stop_port_reserve_units():
            _LOGGER.warning(
                "Cannot reserve Core port(s) %s:%d: a previous reservation "
                "could not be confirmed released",
                hosts,
                port,
            )
            # Stale units may still hold the port: keep port_released retrying
            self._port_reserved = True
            return

        service_properties: list[tuple[str, Variant]] = [
            (
                "Description",
                Variant("s", "Home Assistant Core port reservation holder"),
            ),
            ("Type", Variant("s", "oneshot")),
            ("RemainAfterExit", Variant("b", True)),
            (
                "ExecStart",
                Variant(
                    "a(sasb)",
                    [ExecStartEntry("/bin/sh", ["/bin/sh", "-c", ":"], False)],
                ),
            ),
        ]
        socket_properties: list[tuple[str, Variant]] = [
            ("Description", Variant("s", "Home Assistant Core port reservation")),
            (
                "Listen",
                Variant(
                    "a(ss)",
                    [("Stream", _format_bind_address(host, port)) for host in hosts],
                ),
            ),
            ("BindIPv6Only", Variant("s", "ipv6-only")),
        ]

        try:
            await self.sys_dbus.systemd.start_transient_unit(
                _PORT_RESERVE_UNIT,
                StartUnitMode.REPLACE,
                socket_properties,
                aux=[(_PORT_RESERVE_SERVICE, service_properties)],
            )
            unit = await self.sys_dbus.systemd.get_unit(_PORT_RESERVE_UNIT)
            async with asyncio.timeout(_PORT_RESERVE_TIMEOUT):
                state = await unit.wait_for_active_state(
                    {UnitActiveState.ACTIVE, UnitActiveState.FAILED}
                )
            if state != UnitActiveState.ACTIVE:
                raise HassioError(f"unit entered state {state}")
        except (HassioError, TimeoutError) as err:
            _LOGGER.warning(
                "Could not reserve Home Assistant Core port(s) %s:%d: %s",
                hosts,
                port,
                err,
            )
            # The unit may have been created: stay flagged if that can't be
            # ruled out so port_released keeps retrying
            self._port_reserved = not await self._stop_port_reserve_units()
            return

        _LOGGER.debug(
            "Reserved Home Assistant Core port(s) %s:%d during app startup",
            hosts,
            port,
        )
        self._port_reserved = True

    async def release_port(self) -> None:
        """Release the port reservation made by ``reserve_port``, if any."""
        async with self.port_released():
            pass

    @asynccontextmanager
    async def port_released(self) -> AsyncIterator[None]:
        """Release the port reservation and keep it from being retaken until exit.

        Cheap no-op when nothing is reserved. If the release can't be
        confirmed the reservation stays flagged so a later call retries.
        """
        async with self._port_lock:
            if self._port_reserved:
                self._port_reserved = not await self._stop_port_reserve_units()
            yield

    async def _stop_unit_confirmed(self, unit_name: str) -> bool:
        """Stop a transient unit and confirm it actually reached INACTIVE.

        Retries once. Returns False if this can't be confirmed, meaning
        systemd may still be holding whatever resource the unit represents.
        """
        try:
            unit = await self.sys_dbus.systemd.get_unit(unit_name)
        except DBusSystemdNoSuchUnit:
            return True
        except HassioError:
            # Can't tell whether the unit exists, so can't confirm release
            return False

        for _attempt in range(2):
            # A stop error doesn't necessarily mean it didn't happen on the
            # systemd side -- always re-check the real state below instead.
            with suppress(HassioError):
                await self.sys_dbus.systemd.stop_unit(unit_name, StopUnitMode.REPLACE)

            try:
                with suppress(TimeoutError):
                    async with asyncio.timeout(_PORT_RESERVE_TIMEOUT):
                        await unit.wait_for_active_state(_TERMINAL_STATES)

                state = await unit.get_active_state()
            except DBusObjectError:
                return True  # unit disappeared -- nothing left to hold it
            except HassioError:
                continue

            if state == UnitActiveState.INACTIVE:
                return True

            if state == UnitActiveState.FAILED:
                # FAILED units stick around until explicitly reset.
                with suppress(HassioError):
                    await self.sys_dbus.systemd.reset_failed_unit(unit_name)
                with suppress(HassioError):
                    if await unit.get_active_state() == UnitActiveState.INACTIVE:
                        return True

        _LOGGER.error(
            "Could not confirm systemd unit %s was released; it may still be "
            "holding Home Assistant Core's port",
            unit_name,
        )
        return False

    async def _stop_port_reserve_units(self) -> bool:
        """Stop the port reservation units if they exist, releasing the port.

        Unconditional: also used to clean up units left behind by a crashed
        Supervisor before reserving again. Safe to call as a no-op when
        nothing exists yet. Returns True once both units are confirmed
        gone/INACTIVE, or False otherwise.
        """
        if not self.sys_dbus.systemd.is_connected:
            return False

        # Stop both units -- leaving either loaded would make systemd refuse
        # to redefine it under the same name next time.
        socket_released = await self._stop_unit_confirmed(_PORT_RESERVE_UNIT)
        service_released = await self._stop_unit_confirmed(_PORT_RESERVE_SERVICE)

        if socket_released and service_released:
            _LOGGER.debug("Stopped Home Assistant Core port reservation unit")

        return socket_released and service_released

    async def check_config(self) -> ConfigResult:
        """Run Home Assistant config check."""
        try:
            result = await self.instance.execute_command(
                [
                    "python3",
                    "-m",
                    "homeassistant",
                    "-c",
                    "/config",
                    "--script",
                    "check_config",
                ]
            )
        except DockerError as err:
            raise HomeAssistantError from err

        # If not valid
        if result.exit_code is None:
            raise HomeAssistantError("Fatal error on config check!", _LOGGER.error)

        # Convert output
        log = remove_colors("".join(result.log))
        _LOGGER.debug("Result config check: %s", log.strip())

        # Parse output
        if result.exit_code != 0 or RE_YAML_ERROR.search(log):
            _LOGGER.error("Invalid Home Assistant config found!")
            return ConfigResult(False, log)

        _LOGGER.info("Home Assistant config is valid")
        return ConfigResult(True, log)

    async def _block_till_run(self) -> None:
        """Block until Home-Assistant is booting up or startup timeout."""
        # Skip landingpage
        if self.sys_homeassistant.version == LANDINGPAGE:
            return
        _LOGGER.info("Wait until Home Assistant is ready")

        deadline = datetime.now() + STARTUP_API_RESPONSE_TIMEOUT
        last_state = None
        last_progress_log = datetime.now()
        while not (timeout := datetime.now() >= deadline):
            await asyncio.sleep(SECONDS_BETWEEN_API_CHECKS)

            # 1: Check if Container is is_running
            if not await self.instance.is_running():
                _LOGGER.error("Home Assistant has crashed!")
                break

            # 2: Check API response
            if state := await self.sys_homeassistant.api.get_api_state():
                if last_state is None:
                    # API initially available, move deadline up and check API
                    # state to be running now
                    deadline = datetime.now() + STARTUP_API_CHECK_RUNNING_TIMEOUT

                if last_state != state:
                    _LOGGER.info("Home Assistant Core state changed to %s", state)
                    last_state = state

                if state.core_state == "RUNNING":
                    _LOGGER.info("Detect a running Home Assistant instance")
                    self._error_state = False
                    return

                if state.offline_db_migration:
                    # Keep extended the deadline while database migration is active
                    deadline = datetime.now() + DATABASE_MIGRATION_TIMEOUT

            # Periodic progress log so the user knows we are still waiting
            if (datetime.now() - last_progress_log).total_seconds() >= 60:
                _LOGGER.info("Still waiting for Home Assistant Core to start...")
                last_progress_log = datetime.now()

        self._error_state = True
        if not timeout:
            raise HomeAssistantCrashError
        if last_state is None:
            raise HomeAssistantStartupTimeout(
                "No Home Assistant Core response, assuming a fatal startup error",
                _LOGGER.error,
            )
        raise HomeAssistantStartupTimeout(
            f"Home Assistant Core stuck in state {last_state.core_state}, "
            "assuming a fatal startup error",
            _LOGGER.error,
        )

    @Job(
        name="home_assistant_core_repair",
        conditions=[
            JobCondition.FREE_SPACE,
            JobCondition.INTERNET_HOST,
        ],
    )
    async def repair(self):
        """Repair local Home Assistant data."""
        if await self.instance.exists():
            return

        _LOGGER.info("Repair Home Assistant %s", self.sys_homeassistant.version)
        try:
            await self.instance.install(self.sys_homeassistant.version)
        except DockerError:
            _LOGGER.error("Repairing of Home Assistant failed")

    async def watchdog_container(self, event: DockerContainerStateEvent) -> None:
        """Process state changes in Home Assistant container and restart if necessary."""
        if not (event.name == self.instance.name and self.sys_homeassistant.watchdog):
            return

        if event.state in [ContainerState.FAILED, ContainerState.UNHEALTHY]:
            await self._restart_after_problem(event.state, event.exit_code)

    async def _supervisor_state_changed(self, state: CoreState) -> None:
        """Handle supervisor state changes to disable watchdog during shutdown."""
        if state in (CoreState.SHUTDOWN, CoreState.STOPPING, CoreState.CLOSE):
            if self._watchdog_listener:
                _LOGGER.debug(
                    "Unregistering Home Assistant watchdog due to system shutdown"
                )
                self.sys_bus.remove_listener(self._watchdog_listener)
                self._watchdog_listener = None

    @Job(
        name="home_assistant_core_restart_after_problem",
        throttle_period=WATCHDOG_THROTTLE_PERIOD,
        throttle_max_calls=WATCHDOG_THROTTLE_MAX_CALLS,
        throttle=JobThrottle.RATE_LIMIT,
    )
    async def _restart_after_problem(
        self, state: ContainerState, exit_code: int | None = None
    ):
        """Restart unhealthy or failed Home Assistant."""
        attempts = 0
        while await self.instance.current_state() == state:
            if self.in_progress:
                # Don't interrupt a task in progress, e.g. an update rollback
                pass
            else:
                if state == ContainerState.FAILED:
                    _LOGGER.warning(
                        "Watchdog found Home Assistant exited with code %d, "
                        "restarting...",
                        exit_code,
                    )
                else:
                    _LOGGER.warning(
                        "Watchdog found Home Assistant %s, restarting...", state
                    )
                if state == ContainerState.FAILED and attempts == 0:
                    try:
                        await self.start()
                    except HomeAssistantError as err:
                        await async_capture_exception(err)
                    else:
                        break

                try:
                    if state == ContainerState.FAILED:
                        await self.rebuild()
                    else:
                        await self.restart()
                except HomeAssistantError as err:
                    attempts = attempts + 1
                    _LOGGER.error("Watchdog restart of Home Assistant failed!")
                    await async_capture_exception(err)
                else:
                    break

            if attempts >= WATCHDOG_MAX_ATTEMPTS:
                _LOGGER.critical(
                    "Watchdog cannot restart Home Assistant, failed all %s attempts",
                    attempts,
                )
                break

            await asyncio.sleep(WATCHDOG_RETRY_SECONDS)
