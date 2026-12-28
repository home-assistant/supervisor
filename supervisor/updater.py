"""Fetch last versions from webserver."""

import asyncio
from contextlib import suppress
from datetime import timedelta
import json
import logging
from typing import Any

import aiohttp
from awesomeversion import AwesomeVersion

from .bus import EventListener
from .const import (
    ATTR_AUDIO,
    ATTR_AUTO_UPDATE,
    ATTR_CHANNEL,
    ATTR_CLI,
    ATTR_DNS,
    ATTR_HASSOS_UNRESTRICTED,
    ATTR_HASSOS_UPGRADE,
    ATTR_HOMEASSISTANT,
    ATTR_IMAGE,
    ATTR_MULTICAST,
    ATTR_OBSERVER,
    ATTR_OTA,
    ATTR_SUPERVISOR,
    FILE_HASSIO_UPDATER,
    URL_HASSIO_VERSION,
    BusEvent,
    CoreState,
    UpdateChannel,
)
from .coresys import CoreSys, CoreSysAttributes
from .exceptions import HassOSReleaseError, UpdaterError, UpdaterJobError
from .jobs.const import JobConcurrency, JobThrottle
from .jobs.decorator import Job, JobCondition
from .os.releases import OSRelease
from .utils import has_only_field
from .utils.common import FileConfiguration
from .validate import SCHEMA_UPDATER_CONFIG

_LOGGER: logging.Logger = logging.getLogger(__name__)

FETCH_THROTTLE_PERIOD = timedelta(seconds=30)
CHANNEL_FETCH_ATTEMPTS = 5

# Placeholder the image_* properties fill in for each image in the version file
IMAGE_TEMPLATE_FIELDS = {
    "core": "machine",
    "supervisor": "arch",
    "audio": "arch",
    "cli": "arch",
    "dns": "arch",
    "observer": "arch",
    "multicast": "arch",
}


def _check_image_templates(images: dict[str, Any]) -> None:
    """Raise UpdaterError if an image uses a placeholder the Supervisor can't fill in."""
    for name, field in IMAGE_TEMPLATE_FIELDS.items():
        image = images[name]
        if not isinstance(image, str) or not has_only_field(image, field):
            raise UpdaterError(
                f"Invalid {name} image '{image}' in version data, "
                f"only {{{field}}} can be used",
                _LOGGER.warning,
            )


class Updater(FileConfiguration, CoreSysAttributes):
    """Fetch last versions from version.json."""

    def __init__(self, coresys: CoreSys) -> None:
        """Initialize updater."""
        super().__init__(FILE_HASSIO_UPDATER, SCHEMA_UPDATER_CONFIG)
        self.coresys = coresys
        self._connectivity_listener: EventListener | None = None

    async def load(self) -> None:
        """Update internal data."""
        # Delay loading data by default so JobCondition.OS_SUPPORTED works.
        # Use HAOS unrestricted as indicator as this is what we need to evaluate
        # if the operating system version is supported.
        if self.sys_os.board and self.version_hassos_unrestricted is None:
            _LOGGER.info(
                "No OS update information found, force refreshing updater information"
            )
            await self.reload()

    async def reload(self, *, auto_update_supervisor: bool = True) -> None:
        """Update internal data.

        Starts the Supervisor auto update if a newer version is found, unless
        auto_update_supervisor is False. The update is then left to the next
        reload.
        """
        if not self.sys_supervisor.connectivity:
            # If there's no connectivity, delay version fetch until it's back
            if not self._connectivity_listener:
                _LOGGER.debug("No Supervisor connectivity, delaying version fetch")
                self._connectivity_listener = self.sys_bus.register_event(
                    BusEvent.SUPERVISOR_CONNECTIVITY_CHANGE, self._check_connectivity
                )
        else:
            # fetch_data is a detached, REJECT-concurrency job. A call while
            # one is already in-flight gets back that same task instead of
            # starting a redundant fetch, and awaiting it here surfaces the
            # real outcome instead of relying on the throttle window.
            with suppress(UpdaterError):
                if task := await self.fetch_data():
                    await task

        if (
            auto_update_supervisor
            and self.sys_core.state == CoreState.RUNNING
            and self.sys_supervisor.need_update
        ):
            await self.sys_supervisor.auto_update_supervisor()

    async def fetch_data_for_channel(self) -> None:
        """Fetch update data for the current channel, without any update.

        Retry while the fetch is throttled, fails or stores data of a previous channel.
        """
        for attempt in range(CHANNEL_FETCH_ATTEMPTS):
            if attempt:
                await asyncio.sleep(FETCH_THROTTLE_PERIOD.total_seconds())
            with suppress(UpdaterError):
                if (task := await self.fetch_data()) and await task == self.channel:
                    return
        _LOGGER.warning("Can't fetch update data for the %s channel", self.channel)

    @property
    def version_homeassistant(self) -> AwesomeVersion | None:
        """Return latest version of Home Assistant."""
        return self._data.get(ATTR_HOMEASSISTANT)

    @property
    def version_supervisor(self) -> AwesomeVersion | None:
        """Return latest version of Supervisor."""
        return self._data.get(ATTR_SUPERVISOR)

    @property
    def version_hassos(self) -> AwesomeVersion | None:
        """Return latest version of HassOS."""
        upgrade_map = self.upgrade_map_hassos
        unrestricted = self.version_hassos_unrestricted

        # GitHub releases have no upgrade map
        if not upgrade_map or self.sys_os_update_repo:
            return unrestricted

        # If we have no unrestricted version or no current OS version, return unrestricted
        if (
            not unrestricted
            or not self.sys_os.version
            or self.sys_os.version.major is None
        ):
            return unrestricted

        # A major's map entry is the minimum version needed to move past that major
        current_major = int(self.sys_os.version.major)
        if (min_in_major := upgrade_map.get(str(current_major))) and (
            self.sys_os.version < AwesomeVersion(min_in_major)
        ):
            return AwesomeVersion(min_in_major)

        # Stop at the lowest later major that has an entry
        later_majors = [
            int(major)
            for major in upgrade_map
            if major.isdigit() and int(major) > current_major
        ]
        if later_majors:
            return AwesomeVersion(upgrade_map[str(min(later_majors))])

        return unrestricted

    @property
    def version_hassos_unrestricted(self) -> AwesomeVersion | None:
        """Return latest version of HassOS ignoring upgrade restrictions."""
        return self._data.get(ATTR_HASSOS_UNRESTRICTED)

    @property
    def upgrade_map_hassos(self) -> dict[str, str] | None:
        """Return HassOS upgrade map."""
        return self._data.get(ATTR_HASSOS_UPGRADE)

    @property
    def version_cli(self) -> AwesomeVersion | None:
        """Return latest version of CLI."""
        return self._data.get(ATTR_CLI)

    @property
    def version_dns(self) -> AwesomeVersion | None:
        """Return latest version of DNS."""
        return self._data.get(ATTR_DNS)

    @property
    def version_audio(self) -> AwesomeVersion | None:
        """Return latest version of Audio."""
        return self._data.get(ATTR_AUDIO)

    @property
    def version_observer(self) -> AwesomeVersion | None:
        """Return latest version of Observer."""
        return self._data.get(ATTR_OBSERVER)

    @property
    def version_multicast(self) -> AwesomeVersion | None:
        """Return latest version of Multicast."""
        return self._data.get(ATTR_MULTICAST)

    @property
    def image_homeassistant(self) -> str | None:
        """Return image of Home Assistant docker."""
        if ATTR_HOMEASSISTANT not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_HOMEASSISTANT].format(
            machine=self.sys_machine
        )

    @property
    def image_supervisor(self) -> str | None:
        """Return image of Supervisor docker."""
        if ATTR_SUPERVISOR not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_SUPERVISOR].format(
            arch=self.sys_arch.supervisor
        )

    @property
    def image_cli(self) -> str | None:
        """Return image of CLI docker."""
        if ATTR_CLI not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_CLI].format(arch=self.sys_arch.supervisor)

    @property
    def image_dns(self) -> str | None:
        """Return image of DNS docker."""
        if ATTR_DNS not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_DNS].format(arch=self.sys_arch.supervisor)

    @property
    def image_audio(self) -> str | None:
        """Return image of Audio docker."""
        if ATTR_AUDIO not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_AUDIO].format(arch=self.sys_arch.supervisor)

    @property
    def image_observer(self) -> str | None:
        """Return image of Observer docker."""
        if ATTR_OBSERVER not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_OBSERVER].format(
            arch=self.sys_arch.supervisor
        )

    @property
    def image_multicast(self) -> str | None:
        """Return image of Multicast docker."""
        if ATTR_MULTICAST not in self._data[ATTR_IMAGE]:
            return None
        return self._data[ATTR_IMAGE][ATTR_MULTICAST].format(
            arch=self.sys_arch.supervisor
        )

    @property
    def ota_url(self) -> str | None:
        """Return OTA url for OS."""
        return self._data.get(ATTR_OTA)

    @property
    def channel(self) -> UpdateChannel:
        """Return upstream channel of Supervisor instance."""
        return self._data[ATTR_CHANNEL]

    @channel.setter
    def channel(self, value: UpdateChannel):
        """Set upstream mode."""
        # Drop the OS version from GitHub releases because it depends on the channel
        if self.sys_os_update_repo and value != self._data[ATTR_CHANNEL]:
            self._data.pop(ATTR_HASSOS_UNRESTRICTED, None)
        self._data[ATTR_CHANNEL] = value

    @property
    def auto_update(self) -> bool:
        """Return if Supervisor auto updates enabled."""
        return self._data[ATTR_AUTO_UPDATE]

    @auto_update.setter
    def auto_update(self, value: bool) -> None:
        """Set Supervisor auto updates enabled."""
        self._data[ATTR_AUTO_UPDATE] = value

    async def _check_connectivity(self, connectivity: bool):
        """Fetch data once connectivity is true."""
        if connectivity:
            await self.reload()

    async def _fetch_os_release(self) -> OSRelease | None:
        """Return the newest OS release from SUPERVISOR_OS_UPDATE_REPO.

        Raise HassOSReleaseError if the releases can't be fetched.
        """
        release = await self.sys_os.releases.latest(self.channel)
        if not release:
            _LOGGER.warning(
                "No release with an update for board '%s' found in %s. No OS updates.",
                self.sys_os.board,
                self.sys_os_update_repo,
            )
        return release

    @Job(
        name="updater_fetch_data",
        conditions=[
            JobCondition.ARCHITECTURE_SUPPORTED,
            JobCondition.INTERNET_SYSTEM,
            JobCondition.HOME_ASSISTANT_CORE_SUPPORTED,
            JobCondition.OS_SUPPORTED,
        ],
        on_condition=UpdaterJobError,
        throttle_period=FETCH_THROTTLE_PERIOD,
        concurrency=JobConcurrency.REJECT,
        throttle=JobThrottle.THROTTLE,
        detach=True,
    )
    async def fetch_data(self) -> UpdateChannel:
        """Fetch current versions from Github.

        Return the channel of the stored data.
        """
        url = (self.sys_version_url or URL_HASSIO_VERSION).format(channel=self.channel)
        machine = self.sys_machine or "default"

        # Get data
        try:
            _LOGGER.info("Fetching update data from %s", url)
            timeout = aiohttp.ClientTimeout(total=10)
            async with self.sys_websession.get(url, timeout=timeout) as request:
                if request.status != 200:
                    raise UpdaterError(
                        f"Fetching version from {url} response with {request.status}",
                        _LOGGER.warning,
                    )
                data = await request.read()

        except (aiohttp.ClientError, TimeoutError) as err:
            # Nudge a fresh connectivity check; the probe is authoritative,
            # this error path only hints that something may be wrong.
            self.sys_supervisor.request_connectivity_check()
            raise UpdaterError(
                f"Can't fetch versions from {url}: {str(err) or 'Timeout'}",
                _LOGGER.warning,
            ) from err

        # Fetch was successful. If there's a connectivity listener, time to remove it
        if self._connectivity_listener:
            self.sys_bus.remove_listener(self._connectivity_listener)
            self._connectivity_listener = None

        # Parse data
        try:
            data = json.loads(data)
        except json.JSONDecodeError as err:
            raise UpdaterError(
                f"Can't parse versions from {url}: {err}", _LOGGER.warning
            ) from err

        # data valid?
        if not data or data.get(ATTR_CHANNEL) != self.channel:
            raise UpdaterError(f"Invalid data from {url}", _LOGGER.warning)

        os_release = None
        os_releases_fetched = False
        if self.sys_os.board and self.sys_os_update_repo:
            with suppress(HassOSReleaseError):
                os_release = await self._fetch_os_release()
                os_releases_fetched = True

            if data[ATTR_CHANNEL] != self.channel:
                raise UpdaterError(
                    "Channel changed while fetching OS releases", _LOGGER.warning
                )

        events = ["supervisor", "core"]
        # Collect into local dicts so a missing key leaves _data untouched
        versions: dict[str, Any] = {}
        images: dict[str, Any] = {}
        try:
            # Update supervisor version
            versions[ATTR_SUPERVISOR] = AwesomeVersion(data["supervisor"])

            # Update Home Assistant core version
            versions[ATTR_HOMEASSISTANT] = AwesomeVersion(
                data["homeassistant"][machine]
            )

            # Update HassOS version
            if os_release:
                versions[ATTR_HASSOS_UNRESTRICTED] = os_release.version
                events.append("os")
            elif self.sys_os.board and not self.sys_os_update_repo:
                versions[ATTR_OTA] = data["ota"]
                if version := data["hassos"].get(self.sys_os.board):
                    versions[ATTR_HASSOS_UNRESTRICTED] = AwesomeVersion(version)
                    # Store the upgrade map for persistent access
                    versions[ATTR_HASSOS_UPGRADE] = data.get("hassos-upgrade", {})
                    events.append("os")
                else:
                    _LOGGER.warning(
                        "Board '%s' not found in version file. No OS updates.",
                        self.sys_os.board,
                    )

            # Update Home Assistant plugins
            versions[ATTR_CLI] = AwesomeVersion(data["cli"])
            versions[ATTR_DNS] = AwesomeVersion(data["dns"])
            versions[ATTR_AUDIO] = AwesomeVersion(data["audio"])
            versions[ATTR_OBSERVER] = AwesomeVersion(data["observer"])
            versions[ATTR_MULTICAST] = AwesomeVersion(data["multicast"])

            # Update images for that versions
            images[ATTR_HOMEASSISTANT] = data["images"]["core"]
            images[ATTR_SUPERVISOR] = data["images"]["supervisor"]
            images[ATTR_AUDIO] = data["images"]["audio"]
            images[ATTR_CLI] = data["images"]["cli"]
            images[ATTR_DNS] = data["images"]["dns"]
            images[ATTR_OBSERVER] = data["images"]["observer"]
            images[ATTR_MULTICAST] = data["images"]["multicast"]

        except KeyError as err:
            raise UpdaterError(
                f"Can't process version data: {err}", _LOGGER.warning
            ) from err

        # Store upstream data as is so a newer Supervisor can use new placeholders
        if self.sys_version_url:
            _check_image_templates(data["images"])

        self._data.update(versions)
        if os_releases_fetched and not os_release:
            self._data.pop(ATTR_HASSOS_UNRESTRICTED, None)
            events.append("os")
        self._data[ATTR_IMAGE].update(images)

        await self.save_data()

        # Send status update to core
        for event in events:
            self.sys_homeassistant.websocket.supervisor_update_event(event)

        return UpdateChannel(data[ATTR_CHANNEL])
