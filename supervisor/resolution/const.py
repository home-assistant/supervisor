"""Constants for the resolution manager."""

from enum import StrEnum
from pathlib import Path
from uuid import UUID

from awesomeversion import AwesomeVersion

from ..const import SUPERVISOR_DATA

FILE_CONFIG_RESOLUTION = Path(SUPERVISOR_DATA, "resolution.json")

# Namespace of the uuids derived from issue and suggestion identities
NAMESPACE_RESOLUTION = UUID("c822cec1-f675-44e3-a89d-55d7d46355fc")

SCHEDULED_HEALTHCHECK = 3600

JOB_RUN_AUTOFIX = "resolution_fixup_run_autofix"

MINIMUM_FREE_SPACE_THRESHOLD = 2
MINIMUM_FULL_BACKUPS = 2

# Flash disks (eMMC, SSD) wear out within a few years above this many
# full-disk writes per day, averaged since boot
HIGH_DISK_WRITES_PER_DAY = 1.0
# Average over at least a day so boot, update and backup bursts even out
HIGH_DISK_WRITES_MIN_UPTIME = 86400

DNS_CHECK_HOST = "_checkdns.home-assistant.io"
DNS_ERROR_NO_DATA = 1

CGROUP_V1_VERSION = "1"
CGROUP_V2_VERSION = "2"


class ContextType(StrEnum):
    """Place where somethings was happening."""

    ADDON = "addon"
    CORE = "core"
    DNS_SERVER = "dns_server"
    MOUNT = "mount"
    OS = "os"
    PLUGIN = "plugin"
    SUPERVISOR = "supervisor"
    STORE = "store"
    SYSTEM = "system"


class UnsupportedReason(StrEnum):
    """Reasons for unsupported status."""

    APPARMOR = "apparmor"
    CGROUP_VERSION = "cgroup_version"
    CONNECTIVITY_CHECK = "connectivity_check"
    DBUS = "dbus"
    DNS_SERVER = "dns_server"
    DOCKER_CONFIGURATION = "docker_configuration"
    DOCKER_VERSION = "docker_version"
    HOME_ASSISTANT_CORE_CUSTOM_IMAGE = "home_assistant_core_custom_image"
    HOME_ASSISTANT_CORE_VERSION = "home_assistant_core_version"
    JOB_CONDITIONS = "job_conditions"
    LXC = "lxc"
    NETWORK_MANAGER = "network_manager"
    OS = "os"
    OS_AGENT = "os_agent"
    OS_VERSION = "os_version"
    PRIVILEGED = "privileged"
    RESTART_POLICY = "restart_policy"
    SOFTWARE = "software"
    SUPERVISOR_VERSION = "supervisor_version"
    SYSTEMD = "systemd"
    SYSTEMD_JOURNAL = "systemd_journal"
    SYSTEMD_RESOLVED = "systemd_resolved"
    VIRTUALIZATION_IMAGE = "virtualization_image"
    SYSTEM_ARCHITECTURE = "system_architecture"


class UnhealthyReason(StrEnum):
    """Reasons for unsupported status."""

    DATA_FILESYSTEM_CHECK_ERROR = "data_filesystem_check_error"
    DOCKER = "docker"
    DOCKER_GATEWAY_UNPROTECTED = "docker_gateway_unprotected"
    DUPLICATE_OS_INSTALLATION = "duplicate_os_installation"
    OSERROR_BAD_MESSAGE = "oserror_bad_message"
    OS_FILESYSTEM_CHECK_ERROR = "os_filesystem_check_error"
    PRIVILEGED = "privileged"
    SETUP = "setup"
    SUPERVISOR = "supervisor"
    UNTRUSTED = "untrusted"


class IssueType(StrEnum):
    """Issue type."""

    APP_PORT_CONFLICT = "app_port_conflict"
    BOOT_FAIL = "boot_fail"
    CORRUPT_DOCKER = "corrupt_docker"
    CORRUPT_REPOSITORY = "corrupt_repository"
    CORRUPT_FILESYSTEM = "corrupt_filesystem"
    DEPRECATED_APP = "deprecated_app"
    DEPRECATED_ARCH_APP = "deprecated_arch_app"
    DEPRECATED_TCP_API_REQUEST = "deprecated_tcp_api_request"
    DETACHED_APP_MISSING = "detached_app_missing"
    DETACHED_APP_REMOVED = "detached_app_removed"
    DEVICE_ACCESS_MISSING = "device_access_missing"
    DISABLED_DATA_DISK = "disabled_data_disk"
    DISK_LIFETIME = "disk_lifetime"
    DNS_LOOP = "dns_loop"
    DUPLICATE_OS_INSTALLATION = "duplicate_os_installation"
    DNS_SERVER_FAILED = "dns_server_failed"
    DNS_SERVER_IPV6_ERROR = "dns_server_ipv6_error"
    DOCKER_CONFIG = "docker_config"
    DOCKER_RATELIMIT = "docker_ratelimit"
    FATAL_ERROR = "fatal_error"
    FREE_SPACE = "free_space"
    HIGH_DISK_WRITES = "high_disk_writes"
    IPV4_CONNECTION_PROBLEM = "ipv4_connection_problem"
    MISSING_IMAGE = "missing_image"
    MOUNT_FAILED = "mount_failed"
    MULTIPLE_DATA_DISKS = "multiple_data_disks"
    NO_CURRENT_BACKUP = "no_current_backup"
    NTP_SYNC_FAILED = "ntp_sync_failed"
    PWNED = "pwned"
    REBOOT_REQUIRED = "reboot_required"
    RPI_FIRMWARE_UPDATE_BLOCKED = "rpi_firmware_update_blocked"
    SECURITY = "security"
    SYSTEMD_UNIT_FAILED = "systemd_unit_failed"
    UPDATE_FAILED = "update_failed"
    UPDATE_ROLLBACK = "update_rollback"


class SuggestionType(StrEnum):
    """Suggestion type."""

    ADOPT_DATA_DISK = "adopt_data_disk"
    CLEAR_FULL_BACKUP = "clear_full_backup"
    CLEAR_PORT_CONFIG = "clear_port_config"
    CREATE_FULL_BACKUP = "create_full_backup"
    DISABLE_BOOT = "disable_boot"
    ENABLE_NTP = "enable_ntp"
    EXECUTE_REBOOT = "execute_reboot"
    EXECUTE_REBUILD = "execute_rebuild"
    EXECUTE_RELOAD = "execute_reload"
    EXECUTE_REMOVE = "execute_remove"
    EXECUTE_REPAIR = "execute_repair"
    EXECUTE_RESET = "execute_reset"
    EXECUTE_RESTART = "execute_restart"
    EXECUTE_START = "execute_start"
    EXECUTE_STOP = "execute_stop"
    EXECUTE_UPDATE = "execute_update"
    MOVE_LOCAL_DATA = "move_local_data"
    REGISTRY_LOGIN = "registry_login"
    RENAME_DATA_DISK = "rename_data_disk"


# Suggestions the Home Assistant frontend can only present from a given Core
# version on (the fix flow translations ship with Core). Suggestions below
# their minimum version are filtered from Core-facing API responses and
# events; all other API consumers always see them.
SUGGESTION_MIN_CORE_VERSION: dict[SuggestionType, AwesomeVersion] = {
    SuggestionType.MOVE_LOCAL_DATA: AwesomeVersion("2026.9.0b0"),
}


# Maps legacy check slugs to current slugs.
# Legacy slugs are stored in old resolution.json or in incoming REST API.
# Used to migrate persisted metadata on load and translate incoming V1 API
# requests.
LEGACY_CHECK_SLUG_MAP: dict[str, str] = {
    "addon_pwned": "app_pwned",
    "deprecated_addon": "deprecated_app",
    "deprecated_arch_addon": "deprecated_arch_app",
    "detached_addon_missing": "detached_app_missing",
    "detached_addon_removed": "detached_app_removed",
}

# Reverse map for translating current check slugs to legacy slugs for outgoing
# v1-compatible responses.
OUTGOING_LEGACY_CHECK_SLUG_MAP: dict[str, str] = {
    v: k for k, v in LEGACY_CHECK_SLUG_MAP.items()
}

# Maps new issue type values to legacy values for backward compatibility.
# Used for outgoing WS API compatibility (when SUPERVISOR_WEBSOCKET_V2_API is
# disabled) and V1 REST API responses.
LEGACY_ISSUE_TYPE_MAP: dict[str, str] = {
    "deprecated_app": "deprecated_addon",
    "deprecated_arch_app": "deprecated_arch_addon",
    "detached_app_missing": "detached_addon_missing",
    "detached_app_removed": "detached_addon_removed",
}
