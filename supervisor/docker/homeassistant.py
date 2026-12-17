"""Init file for Supervisor Docker object."""

import asyncio
from ipaddress import IPv4Address
import logging
import re

from awesomeversion import AwesomeVersion

from ..const import LABEL_MACHINE, LABEL_TYPE, SOCKET_NAME_CORE, SOCKET_NAME_SUPERVISOR
from ..exceptions import DockerJobError
from ..hardware.const import PolicyGroup
from ..homeassistant.const import LANDINGPAGE, LANDINGPAGE_TYPE
from ..jobs.const import JobConcurrency
from ..jobs.decorator import Job
from .const import (
    ENV_CORE_API_SOCKET,
    ENV_DUPLICATE_LOG_FILE,
    ENV_SUPERVISOR_SOCKET,
    ENV_TIME,
    ENV_TOKEN,
    ENV_TOKEN_OLD,
    MOUNT_DBUS,
    MOUNT_DEV,
    MOUNT_MACHINE_ID,
    MOUNT_UDEV,
    PATH_MEDIA,
    PATH_PUBLIC_CONFIG,
    PATH_RUN_API,
    PATH_RUN_CORE,
    PATH_SHARE,
    PATH_SSL,
    DockerMount,
    MountBindOptions,
    MountType,
    PropagationMode,
)
from .interface import CommandReturn, DockerInterface

_LOGGER: logging.Logger = logging.getLogger(__name__)
_VERIFY_TRUST: AwesomeVersion = AwesomeVersion("2021.5.0")
_TOKEN_INSPECTION_TIMEOUT = 10
HASS_DOCKER_NAME: str = "homeassistant"
ENV_S6_GRACETIME = re.compile(r"^S6_SERVICES_GRACETIME=([0-9]+)$")
ENV_RESTORE_JOB_ID = "SUPERVISOR_RESTORE_JOB_ID"


class DockerHomeAssistant(DockerInterface):
    """Docker Supervisor wrapper for Home Assistant."""

    @property
    def version(self) -> AwesomeVersion | None:
        """Return version of Home Assistant Docker image.

        Landingpage images always resolve to LANDINGPAGE, regardless of the
        version stamped into the io.hass.version label. The io.hass.type label
        is the authoritative signal for "this is a landingpage".
        """
        if self.meta_labels.get(LABEL_TYPE) == LANDINGPAGE_TYPE:
            return LANDINGPAGE
        return super().version

    @property
    def machine(self) -> str | None:
        """Return machine of Home Assistant Docker image."""
        if self._meta and LABEL_MACHINE in self._meta["Config"]["Labels"]:
            return self._meta["Config"]["Labels"][LABEL_MACHINE]
        return None

    @property
    def image(self) -> str:
        """Return name of Docker image."""
        return self.sys_homeassistant.image

    @property
    def name(self) -> str:
        """Return name of Docker container."""
        return HASS_DOCKER_NAME

    async def container_uses_supervisor_token(self, token: str) -> bool:
        """Check whether the existing Core container has the given token."""
        try:
            async with asyncio.timeout(_TOKEN_INSPECTION_TIMEOUT):
                container = await self._get_container()
        except TimeoutError:
            return False

        if not container:
            return False

        environment = dict(
            entry.split("=", 1)
            for entry in container.get("Config", {}).get("Env") or ()
            if entry.startswith((f"{ENV_TOKEN}=", f"{ENV_TOKEN_OLD}="))
        )
        return (environment.get(ENV_TOKEN) or environment.get(ENV_TOKEN_OLD)) == token

    @property
    def timeout(self) -> int:
        """Return timeout for Docker actions."""
        # Use S6_SERVICES_GRACETIME to avoid killing Home Assistant Core, see
        # https://github.com/home-assistant/core/tree/dev/Dockerfile
        if self.meta_config and "Env" in self.meta_config:
            for env in self.meta_config["Env"]:
                if match := ENV_S6_GRACETIME.match(env):
                    return 20 + int(int(match.group(1)) / 1000)

        # Fallback - as of 2024.3, S6 SERVICES_GRACETIME was set to 24000
        return 260

    @property
    def ip_address(self) -> IPv4Address:
        """Return IP address of this container."""
        return self.sys_docker.network.gateway

    @property
    def cgroups_rules(self) -> list[str]:
        """Return a list of needed cgroups permission."""
        return (
            []
            if self.sys_homeassistant.version == LANDINGPAGE
            else (
                self.sys_hardware.policy.get_cgroups_rules(PolicyGroup.UART)
                + self.sys_hardware.policy.get_cgroups_rules(PolicyGroup.VIDEO)
                + self.sys_hardware.policy.get_cgroups_rules(PolicyGroup.GPIO)
                + self.sys_hardware.policy.get_cgroups_rules(PolicyGroup.USB)
            )
        )

    @property
    def mounts(self) -> list[DockerMount]:
        """Return mounts for container."""
        mounts = [
            MOUNT_DEV,
            MOUNT_DBUS,
            MOUNT_UDEV,
            # HA config folder
            DockerMount(
                type=MountType.BIND,
                source=self.sys_config.path_extern_homeassistant.as_posix(),
                target=PATH_PUBLIC_CONFIG.as_posix(),
                read_only=False,
            ),
        ]

        # Landingpage does not need all this access
        if self.sys_homeassistant.version != LANDINGPAGE:
            mounts.extend(
                [
                    # All other folders
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_config.path_extern_ssl.as_posix(),
                        target=PATH_SSL.as_posix(),
                        read_only=True,
                    ),
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_config.path_extern_share.as_posix(),
                        target=PATH_SHARE.as_posix(),
                        read_only=False,
                        bind_options=MountBindOptions(
                            propagation=PropagationMode.RSLAVE
                        ),
                    ),
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_config.path_extern_media.as_posix(),
                        target=PATH_MEDIA.as_posix(),
                        read_only=False,
                        bind_options=MountBindOptions(
                            propagation=PropagationMode.RSLAVE
                        ),
                    ),
                    # Configuration audio
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_homeassistant.path_extern_pulse.as_posix(),
                        target="/etc/pulse/client.conf",
                        read_only=True,
                    ),
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_plugins.audio.path_extern_pulse.as_posix(),
                        target="/run/audio",
                        read_only=True,
                    ),
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_plugins.audio.path_extern_asound.as_posix(),
                        target="/etc/asound.conf",
                        read_only=True,
                    ),
                ]
            )

        # Machine ID
        if self.sys_machine_id:
            mounts.append(MOUNT_MACHINE_ID)

        if self.sys_homeassistant.api.supports_unix_socket:
            mounts.extend(
                [
                    # Core listens for Supervisor in here
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_config.path_extern_run_core.as_posix(),
                        target=PATH_RUN_CORE.as_posix(),
                        read_only=False,
                    ),
                    # Supervisor listens for Core in here
                    DockerMount(
                        type=MountType.BIND,
                        source=self.sys_homeassistant.path_extern_run_supervisor.as_posix(),
                        target=PATH_RUN_API.as_posix(),
                        read_only=True,
                    ),
                ]
            )

        return mounts

    @Job(
        name="docker_home_assistant_run",
        on_condition=DockerJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def run(self, *, restore_job_id: str | None = None) -> None:
        """Run Docker image."""
        environment = {
            "SUPERVISOR": str(self.sys_docker.network.supervisor),
            "HASSIO": str(self.sys_docker.network.supervisor),
            ENV_TIME: self.sys_timezone,
            ENV_TOKEN: self.sys_homeassistant.supervisor_token,
            ENV_TOKEN_OLD: self.sys_homeassistant.supervisor_token,
        }
        if restore_job_id:
            environment[ENV_RESTORE_JOB_ID] = restore_job_id
        if self.sys_homeassistant.api.supports_unix_socket:
            environment[ENV_CORE_API_SOCKET] = (
                PATH_RUN_CORE / SOCKET_NAME_CORE
            ).as_posix()
            environment[ENV_SUPERVISOR_SOCKET] = (
                PATH_RUN_API / SOCKET_NAME_SUPERVISOR
            ).as_posix()
        if self.sys_homeassistant.duplicate_log_file:
            environment[ENV_DUPLICATE_LOG_FILE] = "1"
        await self._run(
            tag=(self.sys_homeassistant.version),
            name=self.name,
            hostname=self.name,
            detach=True,
            privileged=self.sys_homeassistant.version != LANDINGPAGE,
            init=False,
            security_opt=self.security_opt,
            network_mode="host",
            mounts=self.mounts,
            device_cgroup_rules=self.cgroups_rules,
            extra_hosts={
                "supervisor": self.sys_docker.network.supervisor,
                "observer": self.sys_docker.network.observer,
            },
            environment=environment,
            tmpfs={"/tmp": ""},  # noqa: S108
            oom_score_adj=-300,
        )
        _LOGGER.info(
            "Starting Home Assistant %s with version %s", self.image, self.version
        )

    @Job(
        name="docker_home_assistant_execute_command",
        on_condition=DockerJobError,
        concurrency=JobConcurrency.GROUP_REJECT,
    )
    async def execute_command(self, command: list[str]) -> CommandReturn:
        """Create a temporary container and run command."""
        return await self.sys_docker.run_command(
            self.image,
            tag=str(self.sys_homeassistant.version),
            command=command,
            privileged=True,
            init=True,
            entrypoint=[],
            mounts=[
                DockerMount(
                    type=MountType.BIND,
                    source=self.sys_config.path_extern_homeassistant.as_posix(),
                    target="/config",
                    read_only=False,
                ),
                DockerMount(
                    type=MountType.BIND,
                    source=self.sys_config.path_extern_ssl.as_posix(),
                    target="/ssl",
                    read_only=True,
                ),
                DockerMount(
                    type=MountType.BIND,
                    source=self.sys_config.path_extern_share.as_posix(),
                    target="/share",
                    read_only=False,
                    # Receive mounts made after container start — without
                    # this, accessing a not-yet-activated automount from
                    # the container fails with ELOOP
                    bind_options=MountBindOptions(propagation=PropagationMode.RSLAVE),
                ),
            ],
            environment={ENV_TIME: self.sys_timezone},
        )

    async def is_initialize(self) -> bool:
        """Return True if Docker container exists."""
        if not self.sys_homeassistant.version:
            return False
        return await self.sys_docker.container_is_initialized(
            self.name, self.image, self.sys_homeassistant.version
        )
