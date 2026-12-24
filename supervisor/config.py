"""Bootstrap Supervisor."""

import asyncio
from datetime import UTC, datetime, tzinfo
import logging
import os
from pathlib import Path, PurePath

from awesomeversion import AwesomeVersion

from .const import (
    ATTR_APPS_CUSTOM_LIST,
    ATTR_COUNTRY,
    ATTR_DEBUG,
    ATTR_DEBUG_BLOCK,
    ATTR_DETECT_BLOCKING_IO,
    ATTR_DIAGNOSTICS,
    ATTR_FEATURE_FLAGS,
    ATTR_IMAGE,
    ATTR_LAST_BOOT,
    ATTR_LAST_BOOT_ID,
    ATTR_LOGGING,
    ATTR_TIMEZONE,
    ATTR_VERSION,
    ATTR_WAIT_BOOT,
    ENV_SUPERVISOR_SHARE,
    FILE_HASSIO_CONFIG,
    HOST_RUN_SUPERVISOR,
    RUN_OS,
    SUPERVISOR_DATA,
    FeatureFlag,
    LogLevel,
)
from .utils.common import FileConfiguration
from .utils.dt import get_time_zone, parse_datetime
from .validate import SCHEMA_SUPERVISOR_CONFIG

_LOGGER: logging.Logger = logging.getLogger(__name__)

HOMEASSISTANT_CONFIG = PurePath("homeassistant")

HASSIO_SSL = PurePath("ssl")

APPS_CORE = PurePath("apps/core")
APPS_DATA = PurePath("apps/data")
APPS_LOCAL = PurePath("apps/local")
APPS_GIT = PurePath("apps/git")

BACKUP_DATA = PurePath("backup")
SHARE_DATA = PurePath("share")
TMP_DATA = PurePath("tmp")
APPARMOR_DATA = PurePath("apparmor")
APPARMOR_CACHE = PurePath("apparmor/cache")
DNS_DATA = PurePath("dns")
AUDIO_DATA = PurePath("audio")
MEDIA_DATA = PurePath("media")
MOUNTS_FOLDER = PurePath("mounts")
MOUNTS_CREDENTIALS = PurePath(".mounts_credentials")
MOUNTS_DEVICES = PurePath(".mounts_devices")
APP_CONFIGS = PurePath("app_configs")
CORE_BACKUP_DATA = PurePath("core/backup")
CID_FILES = PurePath("cid_files")

RUN_SUPERVISOR = PurePath("supervisor")
RUN_CORE = PurePath("core")

DEFAULT_BOOT_TIME = datetime.fromtimestamp(0, UTC).isoformat()

# We filter out UTC because it's the system default fallback
# Core also does not respect the container timezone and resets timezones
# to UTC if the user skimmed through the onboarding.
_UTC = "UTC"

# Enabled on new installations only, existing installations keep their behavior
NEW_INSTALLATION_FEATURE_FLAGS = (
    FeatureFlag.APP_DROP_NET_RAW,
    FeatureFlag.APP_REDUCED_CAPABILITIES,
)


class CoreConfig(FileConfiguration):
    """Hold all core config data."""

    def __init__(self) -> None:
        """Initialize config object."""
        super().__init__(FILE_HASSIO_CONFIG, SCHEMA_SUPERVISOR_CONFIG)
        self._timezone_tzinfo: tzinfo | None = None

    @property
    def timezone(self) -> str | None:
        """Return system timezone."""
        timezone = self._data.get(ATTR_TIMEZONE)
        if timezone != _UTC:
            return timezone
        self._data.pop(ATTR_TIMEZONE, None)
        return None

    @property
    def timezone_tzinfo(self) -> tzinfo | None:
        """Return system timezone as tzinfo object."""
        return self._timezone_tzinfo

    async def set_timezone(self, value: str) -> None:
        """Set system timezone."""
        if value == _UTC:
            return
        self._data[ATTR_TIMEZONE] = value
        self._timezone_tzinfo = await asyncio.get_running_loop().run_in_executor(
            None, get_time_zone, value
        )

    @property
    def country(self) -> str | None:
        """Return supervisor country.

        The format follows what Home Assistant Core provides, which today is
        ISO 3166-1 alpha-2.
        """
        return self._data.get(ATTR_COUNTRY)

    @country.setter
    def country(self, value: str | None) -> None:
        """Set supervisor country."""
        self._data[ATTR_COUNTRY] = value

    @property
    def version(self) -> AwesomeVersion:
        """Return supervisor version."""
        return self._data[ATTR_VERSION]

    @version.setter
    def version(self, value: AwesomeVersion) -> None:
        """Set supervisor version."""
        self._data[ATTR_VERSION] = value

    @property
    def image(self) -> str | None:
        """Return supervisor image."""
        return self._data.get(ATTR_IMAGE)

    @image.setter
    def image(self, value: str) -> None:
        """Set supervisor image."""
        self._data[ATTR_IMAGE] = value

    @property
    def wait_boot(self) -> int:
        """Return wait time for auto boot stages."""
        return self._data[ATTR_WAIT_BOOT]

    @wait_boot.setter
    def wait_boot(self, value: int) -> None:
        """Set wait boot time."""
        self._data[ATTR_WAIT_BOOT] = value

    @property
    def debug(self) -> bool:
        """Return True if ptvsd is enabled."""
        return self._data[ATTR_DEBUG]

    @debug.setter
    def debug(self, value: bool) -> None:
        """Set debug mode."""
        self._data[ATTR_DEBUG] = value

    @property
    def debug_block(self) -> bool:
        """Return True if ptvsd should waiting."""
        return self._data[ATTR_DEBUG_BLOCK]

    @debug_block.setter
    def debug_block(self, value: bool) -> None:
        """Set debug wait mode."""
        self._data[ATTR_DEBUG_BLOCK] = value

    @property
    def detect_blocking_io(self) -> bool:
        """Return True if blocking I/O in event loop detection enabled at startup."""
        return self._data[ATTR_DETECT_BLOCKING_IO]

    @detect_blocking_io.setter
    def detect_blocking_io(self, value: bool) -> None:
        """Enable/Disable blocking I/O in event loop detection at startup."""
        self._data[ATTR_DETECT_BLOCKING_IO] = value

    @property
    def diagnostics(self) -> bool | None:
        """Return bool if diagnostics is set otherwise None."""
        return self._data[ATTR_DIAGNOSTICS]

    @diagnostics.setter
    def diagnostics(self, value: bool) -> None:
        """Set diagnostics settings."""
        self._data[ATTR_DIAGNOSTICS] = value

    @property
    def logging(self) -> LogLevel:
        """Return log level of system."""
        return self._data[ATTR_LOGGING]

    @logging.setter
    def logging(self, value: LogLevel) -> None:
        """Set system log level."""
        self._data[ATTR_LOGGING] = value
        self.modify_log_level()

    def modify_log_level(self) -> None:
        """Change log level."""
        lvl = getattr(logging, self.logging.value.upper())
        logging.getLogger("supervisor").setLevel(lvl)

    @property
    def feature_flags(self) -> dict[FeatureFlag, bool]:
        """Return current state of explicitly configured experimental feature flags."""
        return self._data.get(ATTR_FEATURE_FLAGS, {})

    def set_feature_flag(self, feature: FeatureFlag, enabled: bool) -> None:
        """Enable or disable an experimental feature flag."""
        if ATTR_FEATURE_FLAGS not in self._data:
            self._data[ATTR_FEATURE_FLAGS] = {}
        self._data[ATTR_FEATURE_FLAGS][feature] = enabled

    @property
    def last_boot(self) -> datetime:
        """Return last boot datetime."""
        boot_str = self._data.get(ATTR_LAST_BOOT, DEFAULT_BOOT_TIME)

        boot_time = parse_datetime(boot_str)
        if not boot_time:
            return datetime.fromtimestamp(1, UTC)
        return boot_time

    @last_boot.setter
    def last_boot(self, value: datetime) -> None:
        """Set last boot datetime."""
        self._data[ATTR_LAST_BOOT] = value.isoformat()

    @property
    def last_boot_id(self) -> str | None:
        """Return the kernel boot ID stored at the last startup."""
        return self._data.get(ATTR_LAST_BOOT_ID)

    @last_boot_id.setter
    def last_boot_id(self, value: str | None) -> None:
        """Set the kernel boot ID of the current boot, None if unknown."""
        if value is None:
            self._data.pop(ATTR_LAST_BOOT_ID, None)
            return
        self._data[ATTR_LAST_BOOT_ID] = value

    @property
    def path_supervisor(self) -> Path:
        """Return Supervisor data path."""
        return SUPERVISOR_DATA

    @property
    def path_extern_supervisor(self) -> PurePath:
        """Return Supervisor data path external for Docker."""
        return PurePath(os.environ[ENV_SUPERVISOR_SHARE])

    @property
    def path_extern_homeassistant(self) -> PurePath:
        """Return config path external for Docker."""
        return PurePath(self.path_extern_supervisor, HOMEASSISTANT_CONFIG)

    @property
    def path_homeassistant(self) -> Path:
        """Return config path inside supervisor."""
        return self.path_supervisor / HOMEASSISTANT_CONFIG

    @property
    def path_extern_ssl(self) -> PurePath:
        """Return SSL path external for Docker."""
        return PurePath(self.path_extern_supervisor, HASSIO_SSL)

    @property
    def path_ssl(self) -> Path:
        """Return SSL path inside supervisor."""
        return self.path_supervisor / HASSIO_SSL

    @property
    def path_apps_core(self) -> Path:
        """Return git path for core Apps."""
        return self.path_supervisor / APPS_CORE

    @property
    def path_apps_git(self) -> Path:
        """Return path for Git App."""
        return self.path_supervisor / APPS_GIT

    @property
    def path_apps_local(self) -> Path:
        """Return path for custom Apps."""
        return self.path_supervisor / APPS_LOCAL

    @property
    def path_extern_apps_local(self) -> PurePath:
        """Return path for custom Apps."""
        return PurePath(self.path_extern_supervisor, APPS_LOCAL)

    @property
    def path_apps_data(self) -> Path:
        """Return root App data folder."""
        return self.path_supervisor / APPS_DATA

    @property
    def path_extern_apps_data(self) -> PurePath:
        """Return root app data folder external for Docker."""
        return PurePath(self.path_extern_supervisor, APPS_DATA)

    @property
    def path_app_configs(self) -> Path:
        """Return root App configs folder."""
        return self.path_supervisor / APP_CONFIGS

    @property
    def path_extern_app_configs(self) -> PurePath:
        """Return root App configs folder external for Docker."""
        return PurePath(self.path_extern_supervisor, APP_CONFIGS)

    @property
    def path_audio(self) -> Path:
        """Return root audio data folder."""
        return self.path_supervisor / AUDIO_DATA

    @property
    def path_extern_audio(self) -> PurePath:
        """Return root audio data folder external for Docker."""
        return PurePath(self.path_extern_supervisor, AUDIO_DATA)

    @property
    def path_tmp(self) -> Path:
        """Return Supervisor temp folder."""
        return self.path_supervisor / TMP_DATA

    @property
    def path_extern_tmp(self) -> PurePath:
        """Return Supervisor temp folder for Docker."""
        return PurePath(self.path_extern_supervisor, TMP_DATA)

    @property
    def path_backup(self) -> Path:
        """Return root backup data folder."""
        return self.path_supervisor / BACKUP_DATA

    @property
    def path_extern_backup(self) -> PurePath:
        """Return root backup data folder external for Docker."""
        return PurePath(self.path_extern_supervisor, BACKUP_DATA)

    @property
    def path_core_backup(self) -> Path:
        """Return core specific backup folder (cloud backup)."""
        return self.path_supervisor / CORE_BACKUP_DATA

    @property
    def path_extern_core_backup(self) -> PurePath:
        """Return core specific backup folder (cloud backup) external for Docker."""
        return PurePath(self.path_extern_supervisor, CORE_BACKUP_DATA)

    @property
    def path_share(self) -> Path:
        """Return root share data folder."""
        return self.path_supervisor / SHARE_DATA

    @property
    def path_apparmor(self) -> Path:
        """Return root Apparmor profile folder."""
        return self.path_supervisor / APPARMOR_DATA

    @property
    def path_apparmor_cache(self) -> Path:
        """Return root Apparmor cache folder."""
        return self.path_supervisor / APPARMOR_CACHE

    @property
    def path_extern_apparmor(self) -> Path:
        """Return root Apparmor profile folder external."""
        return Path(self.path_extern_supervisor, APPARMOR_DATA)

    @property
    def path_extern_apparmor_cache(self) -> Path:
        """Return root Apparmor cache folder external."""
        return Path(self.path_extern_supervisor, APPARMOR_CACHE)

    @property
    def path_extern_share(self) -> PurePath:
        """Return root share data folder external for Docker."""
        return PurePath(self.path_extern_supervisor, SHARE_DATA)

    @property
    def path_extern_dns(self) -> PurePath:
        """Return dns path external for Docker."""
        return PurePath(self.path_extern_supervisor, DNS_DATA)

    @property
    def path_dns(self) -> Path:
        """Return dns path inside supervisor."""
        return self.path_supervisor / DNS_DATA

    @property
    def path_media(self) -> Path:
        """Return root media data folder."""
        return self.path_supervisor / MEDIA_DATA

    @property
    def path_mounts(self) -> Path:
        """Return root mounts folder."""
        return self.path_supervisor / MOUNTS_FOLDER

    @property
    def path_extern_mounts(self) -> PurePath:
        """Return mounts path external for Docker."""
        return self.path_extern_supervisor / MOUNTS_FOLDER

    @property
    def path_mounts_credentials(self) -> Path:
        """Return mounts credentials folder."""
        return self.path_supervisor / MOUNTS_CREDENTIALS

    @property
    def path_extern_mounts_credentials(self) -> PurePath:
        """Return mounts credentials path external for Docker."""
        return self.path_extern_supervisor / MOUNTS_CREDENTIALS

    @property
    def path_mounts_devices(self) -> Path:
        """Return mounts device links folder."""
        return self.path_supervisor / MOUNTS_DEVICES

    @property
    def path_extern_mounts_devices(self) -> PurePath:
        """Return mounts device links path external for Docker."""
        return self.path_extern_supervisor / MOUNTS_DEVICES

    @property
    def path_extern_media(self) -> PurePath:
        """Return root media data folder external for Docker."""
        return PurePath(self.path_extern_supervisor, MEDIA_DATA)

    @property
    def path_cid_files(self) -> Path:
        """Return CID files folder."""
        return self.path_supervisor / CID_FILES

    @property
    def path_extern_cid_files(self) -> PurePath:
        """Return CID files folder."""
        return PurePath(self.path_extern_supervisor, CID_FILES)

    @property
    def path_run(self) -> Path:
        """Return the shared run folder for sockets inside supervisor."""
        return RUN_OS

    @property
    def path_extern_run(self) -> PurePath:
        """Return the shared run folder for sockets external for Docker."""
        return HOST_RUN_SUPERVISOR

    @property
    def path_run_supervisor(self) -> Path:
        """Return folder for sockets Supervisor listens on."""
        return self.path_run / RUN_SUPERVISOR

    @property
    def path_extern_run_supervisor(self) -> PurePath:
        """Return folder for sockets Supervisor listens on external for Docker."""
        return PurePath(self.path_extern_run, RUN_SUPERVISOR)

    @property
    def path_run_core(self) -> Path:
        """Return folder for sockets Core listens on."""
        return self.path_run / RUN_CORE

    @property
    def path_extern_run_core(self) -> PurePath:
        """Return folder for sockets Core listens on external for Docker."""
        return PurePath(self.path_extern_run, RUN_CORE)

    @property
    def apps_repositories(self) -> list[str]:
        """Return list of custom App repositories."""
        return self._data[ATTR_APPS_CUSTOM_LIST]

    def add_app_repository(self, repo: str) -> None:
        """Add a custom repository to list."""
        if repo in self._data[ATTR_APPS_CUSTOM_LIST]:
            return

        self._data[ATTR_APPS_CUSTOM_LIST].append(repo)

    def drop_app_repository(self, repo: str) -> None:
        """Remove a custom repository from list."""
        if repo not in self._data[ATTR_APPS_CUSTOM_LIST]:
            return

        self._data[ATTR_APPS_CUSTOM_LIST].remove(repo)

    def local_to_extern_path(self, path: PurePath) -> PurePath:
        """Translate a path relative to supervisor data in the container to its extern path."""
        return self.path_extern_supervisor / path.relative_to(self.path_supervisor)

    def extern_to_local_path(self, path: PurePath) -> Path:
        """Translate a path relative to extern supervisor data to its path in the container."""
        return self.path_supervisor / path.relative_to(self.path_extern_supervisor)

    async def read_data(self) -> None:
        """Read configuration file."""
        timezone = self.timezone
        new_installation = self._file is not None and not (
            await asyncio.get_running_loop().run_in_executor(None, self._file.is_file)
        )
        await super().read_data()

        if new_installation:
            for feature in NEW_INSTALLATION_FEATURE_FLAGS:
                self.set_feature_flag(feature, True)

        if not self.timezone:
            self._timezone_tzinfo = None
        elif timezone != self.timezone:
            self._timezone_tzinfo = await asyncio.get_running_loop().run_in_executor(
                None, get_time_zone, self.timezone
            )
