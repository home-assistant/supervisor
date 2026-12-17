"""Manager for Supervisor Docker."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from http import HTTPStatus
from io import BufferedReader, BufferedWriter
from ipaddress import IPv4Address
import logging
import os
from pathlib import Path, PurePath
import re
import time
from typing import Any, Final, Self, cast

import aiodocker
from aiodocker.containers import DockerContainer, DockerContainers
from aiodocker.images import DockerImages
from aiodocker.stream import Stream
from aiodocker.types import JSONObject
from aiohttp import ClientTimeout, UnixConnector
from awesomeversion import AwesomeVersion, AwesomeVersionCompareException

from ..const import (
    ATTR_ENABLE_IPV6,
    ATTR_MTU,
    ATTR_REGISTRIES,
    DEFAULT_CHUNK_SIZE,
    DNS_SUFFIX,
    DOCKER_NETWORK,
    ENV_SUPERVISOR_CPU_RT,
    FILE_HASSIO_DOCKER,
    SOCKET_DOCKER,
    BusEvent,
)
from ..coresys import CoreSys, CoreSysAttributes
from ..exceptions import (
    DockerAPIError,
    DockerContainerNotFoundError,
    DockerContainerNotRunningError,
    DockerContainerPortConflict,
    DockerError,
    DockerNoSpaceOnDevice,
    DockerNotFound,
    DockerRegistryRateLimitExceeded,
    DockerStatsTimeoutError,
    DockerStatsUnknownError,
    DockerTimeoutError,
)
from ..utils.common import FileConfiguration
from ..validate import SCHEMA_DOCKER_CONFIG
from .const import (
    BUILD_CACHE_TYPE_CACHE_MOUNT,
    DOCKER_HUB,
    DOCKER_HUB_LEGACY,
    LABEL_MANAGED,
    Capabilities,
    DockerMount,
    MountType,
    RestartPolicy,
    Ulimit,
)
from .manifest import RegistryManifestFetcher
from .monitor import DockerMonitor
from .network import DockerNetwork
from .utils import get_registry_from_image, is_corrupt_container_error

_LOGGER: logging.Logger = logging.getLogger(__name__)

MIN_SUPPORTED_DOCKER: Final = AwesomeVersion("24.0.0")
DOCKER_NETWORK_HOST: Final = "host"
DISK_USAGE_CACHE_SECONDS: Final = 60
DISK_USAGE_TIMEOUT: Final = 60
RE_IMPORT_IMAGE_STREAM = re.compile(r"(^Loaded image ID: |^Loaded image: )(.+)$")
RE_PORT_CONFLICT_ERROR = re.compile(
    r"^failed to set up container networking: .*"
    r"0\.0\.0\.0:(\d+).*"
    r"(?:address already in use|port is already allocated)$"
)


@dataclass(slots=True, frozen=True)
class ExecReturn:
    """Return object from exec run."""

    exit_code: int
    output: bytes


@dataclass(slots=True, frozen=True)
class CommandReturn:
    """Return object from command run."""

    exit_code: int
    log: list[str]


@dataclass(slots=True, frozen=True)
class DockerImageUsage:
    """Disk usage of a Docker image."""

    repo_tags: list[str]
    unique_size: int
    containers: int


@dataclass(slots=True, frozen=True)
class DockerDiskUsage:
    """Disk usage of Docker images, containers and build cache."""

    images: list[DockerImageUsage]
    images_size: int
    containers_size: int
    build_cache_size: int

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DockerDiskUsage:
        """Create from a verbose Docker disk usage response."""
        # API 1.52+ nests items and totals in *Usage, older ones use flat lists
        if "ImageUsage" in data:
            image_usage = data["ImageUsage"] or {}
            image_records = image_usage.get("Items") or []
            layers_size = image_usage.get("TotalSize")
        else:
            image_records = data.get("Images") or []
            layers_size = data.get("LayersSize")

        if "ContainerUsage" in data:
            container_records = (data["ContainerUsage"] or {}).get("Items") or []
        else:
            container_records = data.get("Containers") or []

        images = [
            DockerImageUsage(
                repo_tags=record.get("RepoTags") or [],
                # SharedSize is -1 when Docker did not compute it
                unique_size=record.get("Size", 0) - max(record.get("SharedSize", 0), 0),
                containers=record.get("Containers", 0),
            )
            for record in image_records
        ]
        return cls(
            images=images,
            images_size=layers_size
            if layers_size is not None
            else sum(image.unique_size for image in images),
            containers_size=sum(
                record.get("SizeRw") or 0 for record in container_records
            ),
            # Approximation: shared records may also be part of an image
            build_cache_size=sum(
                record.get("Size") or 0 for record in _build_cache_records(data)
            ),
        )


def _build_cache_records(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return the build cache records of a Docker disk usage response."""
    # API 1.52+ lists records in BuildCacheUsage.Items, older ones in BuildCache
    if "BuildCacheUsage" in data:
        return (data["BuildCacheUsage"] or {}).get("Items") or []
    if "BuildCache" in data:
        return data["BuildCache"] or []
    _LOGGER.debug("Docker disk usage response has no build cache records")
    return []


@dataclass(slots=True, frozen=True)
class DockerInfo:
    """Return docker information."""

    version: AwesomeVersion
    storage: str
    logging: str
    cgroup: str
    support_cpu_realtime: bool

    @staticmethod
    async def new(data: Mapping[str, Any]) -> DockerInfo:
        """Create a object from docker info."""
        # Check if CONFIG_RT_GROUP_SCHED is loaded (blocking I/O in executor)
        cpu_rt_file_exists = await asyncio.get_running_loop().run_in_executor(
            None, Path("/sys/fs/cgroup/cpu/cpu.rt_runtime_us").exists
        )
        cpu_rt_supported = (
            cpu_rt_file_exists and os.environ.get(ENV_SUPERVISOR_CPU_RT) == "1"
        )

        return DockerInfo(
            AwesomeVersion(data.get("ServerVersion", "0.0.0")),
            data.get("Driver", "unknown"),
            data.get("LoggingDriver", "unknown"),
            data.get("CgroupVersion", "1"),
            cpu_rt_supported,
        )

    @property
    def builder_version_tag(self) -> str:
        """Return the tag of the app builder image matching this Docker version."""
        return f"{self.version.major}.{self.version.minor}.{self.version.micro}-cli"

    @property
    def supported_version(self) -> bool:
        """Return true, if docker version is supported."""
        try:
            return self.version >= MIN_SUPPORTED_DOCKER
        except AwesomeVersionCompareException:
            return False


@dataclass(frozen=True, slots=True)
class PullProgressDetail:
    """Progress detail information for pull.

    Documentation lacking but both of these seem to be in bytes when populated.

    Containerd-snapshot update - When leveraging this new feature, this information
    becomes useless to us while extracting. It simply tells elapsed time using
    current and units.
    """

    current: int | None = None
    total: int | None = None
    units: str | None = None

    @classmethod
    def from_pull_log_dict(cls, value: dict[str, int]) -> PullProgressDetail:
        """Convert pull progress log dictionary into instance."""
        return cls(current=value.get("current"), total=value.get("total"))


@dataclass(frozen=True, slots=True)
class PullLogEntry:
    """Details for a entry in pull log.

    Not seeing documentation on this structure. Notes from exploration:
    1. All entries have status except errors
    2. Nearly all (but not all) entries have an id
    3. Most entries have progress but it may be empty string and dictionary
    4. Status is not an enum. It includes dynamic data like the image name
    5. Progress is what you see in the CLI. It's for humans, progressDetail is for machines

    Omitted field - errorDetail. It seems to be a dictionary with one field "message" that
    exactly matches "error". As that is redundant, skipping for now.
    """

    job_id: str  # Not part of the docker object. Used to link  log entries to supervisor jobs
    id: str | None = None
    status: str | None = None
    progress: str | None = None
    progress_detail: PullProgressDetail | None = None
    error: str | None = None

    @classmethod
    def from_pull_log_dict(cls, job_id: str, value: dict[str, Any]) -> PullLogEntry:
        """Convert pull progress log dictionary into instance."""
        return cls(
            job_id=job_id,
            id=value.get("id"),
            status=value.get("status"),
            progress=value.get("progress"),
            progress_detail=PullProgressDetail.from_pull_log_dict(
                value["progressDetail"]
            )
            if "progressDetail" in value
            else None,
            error=value.get("error"),
        )

    @property
    def exception(self) -> DockerError:
        """Converts error message into a raisable exception. Raises RuntimeError if there is no error."""
        if not self.error:
            raise RuntimeError("No error to convert to exception!")
        if self.error.endswith("no space left on device"):
            return DockerNoSpaceOnDevice(_LOGGER.error)
        if "toomanyrequests" in self.error:
            # Registry rate limit. The streaming pull protocol doesn't carry
            # HTTP status codes, so the error only surfaces as a text message
            # here. Install() refines this into a Docker Hub / GHCR specific
            # exception based on the image being pulled.
            return DockerRegistryRateLimitExceeded(_LOGGER.warning)
        return DockerError(self.error, _LOGGER.error)


class DockerConfig(FileConfiguration):
    """Home Assistant core object for Docker configuration."""

    def __init__(self):
        """Initialize the JSON configuration."""
        super().__init__(FILE_HASSIO_DOCKER, SCHEMA_DOCKER_CONFIG)

    @property
    def enable_ipv6(self) -> bool | None:
        """Return IPv6 configuration for docker network."""
        return self._data.get(ATTR_ENABLE_IPV6, None)

    @enable_ipv6.setter
    def enable_ipv6(self, value: bool | None) -> None:
        """Set IPv6 configuration for docker network."""
        self._data[ATTR_ENABLE_IPV6] = value

    @property
    def mtu(self) -> int | None:
        """Return MTU configuration for docker network."""
        return self._data.get(ATTR_MTU)

    @mtu.setter
    def mtu(self, value: int | None) -> None:
        """Set MTU configuration for docker network."""
        self._data[ATTR_MTU] = value

    @property
    def registries(self) -> dict[str, Any]:
        """Return credentials for docker registries."""
        return self._data[ATTR_REGISTRIES]

    def get_registry_for_image(self, image: str) -> str | None:
        """Return the registry name if credentials are available for the image.

        Matches the image against configured registries and returns the registry
        name if found, or None if no matching credentials are configured.

        Uses Docker's domain detection logic from:
        vendor/github.com/distribution/reference/normalize.go
        """
        if not self.registries:
            return None

        # Check if image uses a custom registry (e.g., ghcr.io/org/image)
        registry = get_registry_from_image(image)
        if registry and registry != DOCKER_HUB:
            return registry if registry in self.registries else None

        # No registry prefix or an explicit Docker Hub domain
        # Support both docker.io (official) and hub.docker.com (legacy)
        for hub_registry in (DOCKER_HUB, DOCKER_HUB_LEGACY):
            if hub_registry in self.registries:
                return hub_registry

        return None


class DockerAPI(CoreSysAttributes):
    """Docker Supervisor wrapper.

    This class is not AsyncIO safe!
    """

    def __init__(self, coresys: CoreSys):
        """Initialize Docker base wrapper."""
        self.coresys = coresys
        self.docker: aiodocker.Docker = aiodocker.Docker(
            url="unix://localhost",  # dummy hostname for URL composition
            connector=UnixConnector(SOCKET_DOCKER.as_posix()),
            timeout=ClientTimeout(900),
            api_version="auto",
        )

        self._network: DockerNetwork | None = None
        self._info: DockerInfo | None = None
        self._disk_usage: tuple[float, DockerDiskUsage] | None = None
        self.config: DockerConfig = DockerConfig()
        self._monitor: DockerMonitor = DockerMonitor(coresys, self.docker)
        self._manifest_fetcher: RegistryManifestFetcher = RegistryManifestFetcher(
            coresys
        )

    async def post_init(self) -> Self:
        """Post init actions that must be done in event loop."""
        try:
            self._info = await DockerInfo.new(await self.docker.system.info())
        except TimeoutError as err:
            raise DockerTimeoutError(
                "Timeout while getting Docker information", _LOGGER.error
            ) from err
        await self.config.read_data()
        self._network = await DockerNetwork(self.docker).post_init(
            self.config.enable_ipv6, self.config.mtu
        )
        return self

    @property
    def network(self) -> DockerNetwork:
        """Get Docker network."""
        if not self._network:
            raise RuntimeError("Docker Network not initialized!")
        return self._network

    @property
    def images(self) -> DockerImages:
        """Return API images."""
        return self.docker.images

    @property
    def containers(self) -> DockerContainers:
        """Return API containers."""
        return self.docker.containers

    @property
    def info(self) -> DockerInfo:
        """Return local docker info."""
        if not self._info:
            raise RuntimeError("Docker Info not initialized!")
        return self._info

    @property
    def monitor(self) -> DockerMonitor:
        """Return docker events monitor."""
        return self._monitor

    @property
    def manifest_fetcher(self) -> RegistryManifestFetcher:
        """Return manifest fetcher for registry access."""
        return self._manifest_fetcher

    async def load(self) -> None:
        """Start docker events monitor."""
        await self.monitor.load()

    async def unload(self) -> None:
        """Stop docker events monitor."""
        await self.monitor.unload()

    def _create_container_config(
        self,
        image: str,
        *,
        tag: str = "latest",
        dns: bool = True,
        init: bool = False,
        hostname: str | None = None,
        detach: bool = True,
        security_opt: list[str] | None = None,
        restart_policy: dict[str, RestartPolicy] | None = None,
        extra_hosts: dict[str, IPv4Address] | None = None,
        environment: dict[str, str | None] | None = None,
        mounts: list[DockerMount] | None = None,
        ports: dict[str, str | int | None] | None = None,
        oom_score_adj: int | None = None,
        network_mode: str | None = None,
        privileged: bool = False,
        device_cgroup_rules: list[str] | None = None,
        tmpfs: dict[str, str] | None = None,
        entrypoint: list[str] | None = None,
        cap_add: list[Capabilities] | None = None,
        cap_drop: list[Capabilities] | None = None,
        ulimits: list[Ulimit] | None = None,
        cpu_rt_runtime: int | None = None,
        stdin_open: bool = False,
        pid_mode: str | None = None,
        uts_mode: str | None = None,
        command: list[str] | None = None,
        networking_config: dict[str, Any] | None = None,
        working_dir: PurePath | None = None,
    ) -> JSONObject:
        """Map kwargs to create container config.

        This only covers the docker options we currently use. It is not intended
        to be exhaustive as its dockerpy equivalent was. We'll add to it as we
        make use of new feature.
        """
        # Set up host dependent config for container
        host_config: dict[str, Any] = {
            "NetworkMode": network_mode if network_mode else "default",
            "Init": init,
            "Privileged": privileged,
        }
        if security_opt:
            host_config["SecurityOpt"] = security_opt
        if restart_policy:
            host_config["RestartPolicy"] = restart_policy
        if extra_hosts:
            host_config["ExtraHosts"] = [f"{k}:{v!s}" for k, v in extra_hosts.items()]
        if mounts:
            host_config["Mounts"] = [mount.to_dict() for mount in mounts]
        if oom_score_adj is not None:
            host_config["OomScoreAdj"] = oom_score_adj
        if device_cgroup_rules:
            host_config["DeviceCgroupRules"] = device_cgroup_rules
        if tmpfs:
            host_config["Tmpfs"] = tmpfs
        if cap_add:
            host_config["CapAdd"] = cap_add
        if cap_drop:
            host_config["CapDrop"] = cap_drop
        if cpu_rt_runtime is not None:
            host_config["CPURealtimeRuntime"] = cpu_rt_runtime
        if pid_mode:
            host_config["PidMode"] = pid_mode
        if uts_mode:
            host_config["UtsMode"] = uts_mode
        if ulimits:
            host_config["Ulimits"] = [limit.to_dict() for limit in ulimits]

        # Full container config
        config: dict[str, Any] = {
            "Image": f"{image}:{tag}",
            "Labels": {LABEL_MANAGED: ""},
            "OpenStdin": stdin_open,
            "StdinOnce": not detach and stdin_open,
            "AttachStdin": not detach and stdin_open,
            "AttachStdout": not detach,
            "AttachStderr": not detach,
            "HostConfig": host_config,
        }
        if hostname:
            config["Hostname"] = hostname
        if environment:
            config["Env"] = [
                env if val is None else f"{env}={val}"
                for env, val in environment.items()
            ]
        if entrypoint is not None:
            config["Entrypoint"] = entrypoint
        if command:
            config["Cmd"] = command
        if networking_config:
            config["NetworkingConfig"] = networking_config
        if working_dir:
            config["WorkingDir"] = working_dir.as_posix()

        # Set up networking
        if dns:
            host_config["Dns"] = [str(self.network.dns)]
            host_config["DnsSearch"] = [DNS_SUFFIX]
            # CoreDNS forward plug-in fails in ~6s, then fallback triggers.
            # However, the default timeout of glibc and musl is 5s. Increase
            # default timeout to make sure CoreDNS fallback is working
            # on first query.
            host_config["DnsOptions"] = ["timeout:10"]
            if hostname:
                config["Domainname"] = DNS_SUFFIX

        # Setup ports
        if ports:
            port_bindings = {
                port if "/" in port else f"{port}/tcp": [
                    {"HostIp": "", "HostPort": str(host_port) if host_port else ""}
                ]
                for port, host_port in ports.items()
            }
            config["ExposedPorts"] = {port: {} for port in port_bindings}
            host_config["PortBindings"] = port_bindings

        return config

    async def _setup_container_network(
        self,
        container: DockerContainer,
        *,
        name: str | None,
        hostname: str | None,
        network_mode: str | None,
        networking_config: dict[str, Any] | None,
        ipv4: IPv4Address | None,
    ) -> None:
        """Set up networking for container before start."""
        if networking_config or network_mode not in ("host", None):
            return

        # Attach network
        if not network_mode:
            alias = [hostname] if hostname else None
            try:
                await self.network.attach_container(
                    container.id, name, alias=alias, ipv4=ipv4
                )
            except DockerError:
                _LOGGER.warning(
                    "Can't attach %s to hassio-network!", name or container.id
                )
            else:
                with suppress(DockerError):
                    await self.network.detach_default_bridge(container.id, name)
            return

        try:
            host_network = await self.docker.networks.get(DOCKER_NETWORK_HOST)
            host_network_meta = await host_network.show()
        except TimeoutError as err:
            raise DockerTimeoutError(
                "Timeout getting host network information from Docker",
                _LOGGER.error,
            ) from err
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't get host network information from Docker: {err!s}",
                _LOGGER.error,
            ) from err

        # Check if container is register on host
        # https://github.com/moby/moby/issues/23302
        if name and name in (
            val.get("Name") for val in host_network_meta.get("Containers", {}).values()
        ):
            try:
                await host_network.disconnect({"Container": name, "Force": True})
            except TimeoutError as err:
                raise DockerTimeoutError(
                    f"Timeout disconnecting container {name} from host network",
                    _LOGGER.error,
                ) from err
            except aiodocker.DockerError as err:
                if err.status != HTTPStatus.NOT_FOUND:
                    raise DockerError(
                        f"Can't disconnect container {name} from host network: {err!s}"
                    ) from err

    async def _run(
        self,
        image: str,
        *,
        name: str | None = None,
        tag: str = "latest",
        hostname: str | None = None,
        mounts: list[DockerMount] | None = None,
        network_mode: str | None = None,
        networking_config: dict[str, Any] | None = None,
        ipv4: IPv4Address | None = None,
        skip_cidfile: bool = False,
        **kwargs,
    ) -> DockerContainer:
        """Create a Docker container and run it."""
        if not image or not tag:
            raise ValueError("image and tag cannot be an empty string!")

        cidfile_path: Path | None = None
        if name and not skip_cidfile:
            # Setup cidfile and bind mount it
            cidfile_path = self.coresys.config.path_cid_files / f"{name}.cid"

            def create_cidfile() -> None:
                # Remove the file/directory if it exists e.g. as a leftover from unclean shutdown
                # Note: Can be a directory if Docker auto-started container with restart policy
                # before Supervisor could write the CID file
                try:
                    if cidfile_path.is_dir():
                        cidfile_path.rmdir()
                    elif cidfile_path.is_file():
                        cidfile_path.unlink(missing_ok=True)
                except OSError as err:
                    _LOGGER.error(
                        "Can't cleanup cidfile path %s: %s", cidfile_path, err
                    )

                # Create empty CID file before adding it to volumes to prevent Docker
                # from creating it as a directory if container auto-starts
                cidfile_path.touch()

            await self.sys_run_in_executor(create_cidfile)

            # Bind mount to /run/cid in container
            extern_cidfile_path = (
                self.coresys.config.path_extern_cid_files / f"{name}.cid"
            )
            cid_mount = DockerMount(
                type=MountType.BIND,
                source=extern_cidfile_path.as_posix(),
                target="/run/cid",
                read_only=True,
            )
            if mounts is None:
                mounts = [cid_mount]
            else:
                mounts = [*mounts, cid_mount]

        # Create container
        config = self._create_container_config(
            image,
            tag=tag,
            hostname=hostname,
            mounts=mounts,
            network_mode=network_mode,
            **kwargs,
        )
        try:
            container = await self.containers.create(config, name=name)
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout creating container from {image}:{tag}", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise DockerNotFound(
                    f"Image {image}:{tag} does not exist", _LOGGER.error
                ) from err
            raise DockerAPIError(
                f"Can't create container from {image}:{tag}: {err}", _LOGGER.error
            ) from err

        # Store container id in cidfile
        def setup_cidfile(cidfile_path: Path) -> None:
            # Write cidfile
            with cidfile_path.open("w", encoding="ascii") as cidfile:
                cidfile.write(str(container.id))

        if cidfile_path:
            await self.sys_run_in_executor(setup_cidfile, cidfile_path)

        # Setup network for host and default modes
        await self._setup_container_network(
            container,
            name=name,
            hostname=hostname,
            network_mode=network_mode,
            networking_config=networking_config,
            ipv4=ipv4,
        )

        # Run container
        try:
            await container.start()
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout starting {name or container.id}", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.INTERNAL_SERVER_ERROR and (
                match := RE_PORT_CONFLICT_ERROR.match(err.message)
            ):
                _LOGGER.debug(
                    "Docker port conflict starting %s: %s",
                    name or container.id,
                    err.message,
                )
                raise DockerContainerPortConflict(
                    _LOGGER.error, name=name or container.id, port=int(match.group(1))
                ) from err
            raise DockerAPIError(
                f"Can't start {name or container.id}: {err}", _LOGGER.error
            ) from err
        return container

    async def run(
        self, image: str, *, name: str, tag: str = "latest", **kwargs
    ) -> dict[str, Any]:
        """Create and run a container from provided config, returning its inspect metadata."""
        container = await self._run(image, name=name, tag=tag, **kwargs)

        # Get container metadata after the container is started
        try:
            container_attrs = await container.show()
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout inspecting started container {name}", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            raise DockerAPIError(
                f"Can't inspect started container {name}: {err}", _LOGGER.error
            ) from err

        return container_attrs

    async def run_command(
        self,
        image: str,
        command: list[str],
        tag: str = "latest",
        stdout: bool = True,
        stderr: bool = True,
        **kwargs: Any,
    ) -> CommandReturn:
        """Create a temporary container and run command, returning its output."""
        _LOGGER.info("Running command '%s' on %s:%s", command, image, tag)
        container: DockerContainer | None = None

        # Ensure image exists, pull if not found
        try:
            await self.images.inspect(f"{image}:{tag}")
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout inspecting image {image}:{tag}", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            if err.status != HTTPStatus.NOT_FOUND:
                raise DockerError(
                    f"Can't inspect image {image}:{tag}: {err}", _LOGGER.error
                ) from err
            _LOGGER.info("Pulling image %s:%s", image, tag)
            try:
                # Timeout is disabled for pull operations by default, matching docker-py behavior.
                await self.images.pull(image, tag=tag)
            except aiodocker.DockerError as pull_err:
                raise DockerError(
                    f"Can't pull image {image}:{tag}: {pull_err}", _LOGGER.error
                ) from pull_err

        try:
            container = await self._run(
                image,
                tag=tag,
                command=command,
                detach=True,
                network_mode=self.network.name,
                networking_config={self.network.name: None},
                skip_cidfile=True,
                **kwargs,
            )
        except DockerError as err:
            # _run() already logs the root cause when creating DockerError-derived exceptions.
            # Re-raise here with command context without duplicating error-level logging.
            raise DockerError(f"Can't execute command: {err}") from err

        try:
            # wait until command is done
            result = await container.wait()
            log = await container.log(stdout=stdout, stderr=stderr, follow=False)
        except aiodocker.DockerError as err:
            raise DockerError(f"Can't execute command: {err}", _LOGGER.error) from err

        finally:
            # cleanup container
            if container:
                with suppress(aiodocker.DockerError):
                    await container.delete(force=True, v=True)

        return CommandReturn(result["StatusCode"], log)

    async def pull_image(
        self,
        job_id: str,
        repository: str,
        tag: str = "latest",
        platform: str | None = None,
        auth: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Pull the specified image and return it.

        Streams the pull to fire progress reports on the bus so listeners can
        update status for users. aiodocker raises DockerStreamError on error
        entries in the stream, which is mapped to the matching Supervisor
        exception (e.g. registry rate limit or no space left on device).
        """
        # Timeout is disabled for pull operations by default, matching docker-py behavior.
        try:
            async for e in self.images.pull(
                repository, tag=tag, platform=platform, auth=auth, stream=True
            ):
                entry = PullLogEntry.from_pull_log_dict(job_id, e)
                await asyncio.gather(
                    *self.sys_bus.fire_event(BusEvent.DOCKER_IMAGE_PULL_UPDATE, entry)
                )
        except aiodocker.DockerStreamError as err:
            # aiodocker raises on error chunks in the stream instead of yielding them
            raise PullLogEntry(job_id=job_id, error=err.message).exception from err

        sep = "@" if tag.startswith("sha256:") else ":"
        return await self.images.inspect(f"{repository}{sep}{tag}")

    async def repair(self) -> None:
        """Repair local docker overlayfs2 issues."""

        _LOGGER.info("Prune stale containers")
        try:
            output = await self.docker.containers.prune()
            _LOGGER.debug("Containers prune: %s", output)
        except TimeoutError:
            _LOGGER.warning("Error for containers prune: timed out")
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for containers prune: %s", err)

        _LOGGER.info("Prune stale images")
        try:
            output = await self.images.prune(filters={"dangling": "false"})
            _LOGGER.debug("Images prune: %s", output)
        except TimeoutError:
            _LOGGER.warning("Error for images prune: timed out")
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for images prune: %s", err)

        _LOGGER.info("Prune stale builds")
        await self.prune_build_cache()

        _LOGGER.info("Prune stale volumes")
        try:
            output = await self.docker.volumes.prune()
            _LOGGER.debug("Volumes prune: %s", output)
        except TimeoutError:
            _LOGGER.warning("Error for volumes prune: timed out")
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for volumes prune: %s", err)

        _LOGGER.info("Prune stale networks")
        try:
            output = await self.docker.networks.prune()
            _LOGGER.debug("Networks prune: %s", output)
        except TimeoutError:
            _LOGGER.warning("Error for networks prune: timed out")
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for networks prune: %s", err)

        _LOGGER.info("Fix stale container on hassio network")
        try:
            await self.prune_networks(DOCKER_NETWORK)
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for networks hassio prune: %s", err)

        _LOGGER.info("Fix stale container on host network")
        try:
            await self.prune_networks(DOCKER_NETWORK_HOST)
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for networks host prune: %s", err)

    async def prune_build_cache(self, filters: Mapping[str, Any] | None = None) -> None:
        """Remove build cache not used by any image. Errors are logged, not raised."""
        try:
            output = await self.images.prune_builds(filters=filters)
            _LOGGER.debug("Builds prune: %s", output)
        except TimeoutError:
            _LOGGER.warning("Error for builds prune: timed out")
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error for builds prune: %s", err)

    async def _query_build_cache(self) -> dict[str, dict[str, Any]]:
        """Return build cache records by ID.

        aiodocker has no wrapper for the disk usage endpoint yet. Switch to
        docker.system.df() once https://github.com/aio-libs/aiodocker/pull/1049
        is released.
        """
        data = await self.docker._query_json(  # pylint: disable=protected-access
            "system/df", params={"type": "build-cache", "verbose": "1"}
        )
        return {record["ID"]: record for record in _build_cache_records(data)}

    async def disk_usage(self) -> DockerDiskUsage:
        """Return disk usage of images, containers and build cache.

        The result is cached briefly, computing container sizes is expensive.
        Volumes are left out, sizing them walks every volume.
        """
        if (
            self._disk_usage is not None
            and time.monotonic() - self._disk_usage[0] < DISK_USAGE_CACHE_SECONDS
        ):
            return self._disk_usage[1]

        try:
            # Docker takes the type filter as a repeated query parameter, which
            # aiodocker's params mapping can't express
            data = await self.docker._query_json(  # pylint: disable=protected-access
                "system/df?type=image&type=container&type=build-cache&verbose=1",
                timeout=ClientTimeout(total=DISK_USAGE_TIMEOUT),
            )
        except TimeoutError as err:
            raise DockerTimeoutError(
                "Timeout reading Docker disk usage", _LOGGER.warning
            ) from err
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't read Docker disk usage: {err}", _LOGGER.warning
            ) from err

        usage = DockerDiskUsage.from_dict(data)
        self._disk_usage = (time.monotonic(), usage)
        return usage

    async def _prune_released_build_cache(
        self, before: dict[str, dict[str, Any]]
    ) -> None:
        """Prune build cache records released since the before snapshot."""
        try:
            after = await self._query_build_cache()
        except TimeoutError:
            _LOGGER.warning("Error reading build cache: timed out")
            return
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error reading build cache: %s", err)
            return

        # Unused records that are new (failed builds, multi-stage intermediates)
        # or that only a removed image was sharing. Cache mounts are never
        # shared but are kept so they can speed up the next build.
        released = [
            record_id
            for record_id, record in after.items()
            if not record["Shared"]
            and not record["InUse"]
            and record.get("Type") != BUILD_CACHE_TYPE_CACHE_MOUNT
            and (record_id not in before or before[record_id]["Shared"])
        ]
        if released:
            # Docker matches the id filter as a regex and takes one value per key
            await self.prune_build_cache(filters={"id": f"^({'|'.join(released)})$"})

    @asynccontextmanager
    async def release_build_cache(self) -> AsyncIterator[None]:
        """Prune in the background the build cache released by the wrapped block.

        Docker can't map build cache to images, so the records are found by
        comparing them before and after a build or image removal.
        """
        before: dict[str, dict[str, Any]] | None = None
        try:
            before = await self._query_build_cache()
        except TimeoutError:
            _LOGGER.warning("Error reading build cache: timed out")
        except aiodocker.DockerError as err:
            _LOGGER.warning("Error reading build cache: %s", err)

        try:
            yield
        finally:
            if before is not None:
                self.sys_create_task(self._prune_released_build_cache(before))

    async def prune_networks(self, network_name: str) -> None:
        """Prune stale container from network.

        Fix: https://github.com/moby/moby/issues/23302
        """
        try:
            network = await self.docker.networks.get(network_name)
            network_meta = await network.show()
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout loading network metadata for {network_name}",
                _LOGGER.warning,
            ) from err

        for cid, data in network_meta.get("Containers", {}).items():
            try:
                await self.containers.get(cid)
                continue
            except TimeoutError as err:
                raise DockerTimeoutError(
                    f"Timeout checking container {cid} on {network_name}",
                    _LOGGER.warning,
                ) from err
            except aiodocker.DockerError as err:
                if err.status != HTTPStatus.NOT_FOUND:
                    _LOGGER.warning(
                        "Docker fatal error on container %s on %s: %s",
                        cid,
                        network_name,
                        err,
                    )
                    continue

                _LOGGER.debug(
                    "Docker network %s is corrupt on container: %s", network_name, cid
                )
                with suppress(aiodocker.DockerError, TimeoutError):
                    await network.disconnect(
                        {"Container": data.get("Name", cid), "Force": True}
                    )

    async def container_is_initialized(
        self, name: str, image: str, version: AwesomeVersion
    ) -> bool:
        """Return True if docker container exists in good state and is built from expected image."""
        try:
            # container() builds the handle from the name with no I/O;
            # show() below performs the actual inspect call.
            container_metadata = await self.containers.container(name).show()
            docker_image = await self.images.inspect(f"{image}:{version}")
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout getting container {name} or image {image}:{version} to check state",
                _LOGGER.error,
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                return False
            if is_corrupt_container_error(err):
                _LOGGER.warning(
                    "Container %s storage metadata is corrupt, "
                    "treating the container as missing: %s",
                    name,
                    err,
                )
                return False
            raise DockerError(
                f"Could not get container {name} or image {image}:{version} to check state: {err!s}",
                _LOGGER.error,
            ) from err

        # Check the image is correct and state is good
        metadata_image = container_metadata.get("ImageID", container_metadata["Image"])
        status = container_metadata["State"]["Status"]
        return metadata_image == docker_image["Id"] and status in (
            "exited",
            "running",
            "created",
        )

    async def stop_container(
        self, name: str, timeout: int, remove_container: bool = True
    ) -> None:
        """Stop/remove Docker container."""
        # container() builds the handle from the name with no I/O; stop()
        # below addresses it by name/id directly. Docker returns 304 (not
        # an error) if the container was already stopped, so there's no
        # need to inspect it first just to check its state.
        docker_container = self.containers.container(name)
        try:
            _LOGGER.info("Stopping %s application", name)
            await docker_container.stop(t=timeout)
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout stopping container {name}",
                _LOGGER.error,
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                # Generally suppressed so we don't log this
                raise DockerNotFound from None
            raise DockerError(
                f"Could not stop container {name}: {err!s}",
                _LOGGER.error,
            ) from err

        if remove_container:
            _LOGGER.info("Cleaning %s application", name)
            await self._remove_container_record(name)

    async def _remove_container_record(self, name: str) -> None:
        """Force remove a container and its cid file without inspecting it.

        Only safe under the container's job lock (stop/start/restart), where
        no concurrent lifecycle operation can have recreated the name.
        """
        with suppress(aiodocker.DockerError):
            await self.containers.container(name).delete(force=True, v=True)

        cidfile_path = self.coresys.config.path_cid_files / f"{name}.cid"
        with suppress(OSError):
            await self.sys_run_in_executor(cidfile_path.unlink, missing_ok=True)

    async def start_container(self, name: str) -> None:
        """Start Docker container."""
        try:
            docker_container = await self.containers.get(name)
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout getting {name} for starting up", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise DockerNotFound(
                    f"{name} not found for starting up", _LOGGER.error
                ) from None
            if is_corrupt_container_error(err):
                raise DockerNotFound(
                    f"Container {name} storage metadata is corrupt, "
                    "treating the container as missing",
                    _LOGGER.warning,
                ) from err
            raise DockerError(
                f"Could not get {name} for starting up", _LOGGER.error
            ) from err

        _LOGGER.info("Starting %s", name)
        try:
            await docker_container.start()
        except TimeoutError as err:
            raise DockerTimeoutError(f"Timeout starting {name}", _LOGGER.error) from err
        except aiodocker.DockerError as err:
            if is_corrupt_container_error(err):
                # With the containerd image store a corrupt container inspects
                # fine and only fails here; remove the broken record so the
                # next start recreates the container.
                await self._remove_container_record(name)
                raise DockerNotFound(
                    f"Container {name} storage metadata is corrupt, removed the "
                    "container so the next start recreates it",
                    _LOGGER.warning,
                ) from err
            raise DockerError(f"Can't start {name}: {err}", _LOGGER.error) from err

    async def restart_container(self, name: str, timeout: int) -> None:
        """Restart docker container."""
        try:
            container = await self.containers.get(name)
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout getting container {name} for restarting",
                _LOGGER.error,
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise DockerNotFound(
                    f"Container {name} not found for restarting", _LOGGER.warning
                ) from None
            if is_corrupt_container_error(err):
                raise DockerNotFound(
                    f"Container {name} storage metadata is corrupt, "
                    "treating the container as missing",
                    _LOGGER.warning,
                ) from err
            raise DockerError(
                f"Could not get container {name} for restarting: {err!s}", _LOGGER.error
            ) from err

        _LOGGER.info("Restarting %s", name)
        try:
            await container.restart(t=timeout)
        except aiodocker.DockerError as err:
            if is_corrupt_container_error(err):
                # With the containerd image store a corrupt container inspects
                # fine and only fails here; remove the broken record so the
                # next start recreates the container.
                await self._remove_container_record(name)
                raise DockerNotFound(
                    f"Container {name} storage metadata is corrupt, removed the "
                    "container so the next start recreates it",
                    _LOGGER.warning,
                ) from err
            raise DockerError(f"Can't restart {name}: {err}", _LOGGER.warning) from err

    async def container_logs(self, name: str, tail: int = 100) -> list[str]:
        """Return Docker logs of container."""
        try:
            container = await self.containers.get(name)
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout getting container {name} for logs", _LOGGER.warning
            ) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise DockerNotFound(
                    f"Container {name} not found for logs", _LOGGER.warning
                ) from None
            if is_corrupt_container_error(err):
                raise DockerNotFound(
                    f"Container {name} storage metadata is corrupt, "
                    "treating the container as missing",
                    _LOGGER.warning,
                ) from err
            raise DockerError(
                f"Could not get container {name} for logs: {err!s}", _LOGGER.error
            ) from err

        try:
            return await container.log(
                follow=False, stdout=True, stderr=True, tail=tail
            )
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't grep logs from {name}: {err}", _LOGGER.warning
            ) from err

    async def _query_one_shot_stats(self, name: str) -> dict[str, Any]:
        """Query Docker directly for a one-shot container stats sample.

        aiodocker has no native support for the "one-shot" query parameter
        added in Docker API 1.41, so the request is made directly against the
        same endpoint it uses internally. There's an open PR to add proper
        support upstream: https://github.com/aio-libs/aiodocker/pull/1054.
        Kept as a small, standalone wrapper so this reach into aiodocker's
        protected internals is contained to a single spot, making it easy to
        remove once that's available.
        """
        async with self.docker._query(  # pylint: disable=protected-access
            f"containers/{name}/stats",
            params={"stream": "0", "one-shot": "1"},
        ) as response:
            return await response.json(content_type=None)

    async def container_stats(
        self, name: str, *, one_shot: bool = False
    ) -> dict[str, Any]:
        """Read and return stats from container.

        By default this waits ~1s for Docker to gather two samples so it can
        return a windowed CPU percentage, which requires the container to be
        running. When ``one_shot`` is True, Docker is asked directly for a
        single, immediate sample of the container's lifetime totals instead
        (no wait, no comparison window, and it doesn't matter whether the
        container is currently running).
        """
        stats: dict[str, Any] | None
        try:
            if one_shot:
                stats = await self._query_one_shot_stats(name)
            else:
                # containers.container() builds a container handle from the
                # name alone with no I/O, unlike containers.get(), which
                # would inspect the container just to look up its id.
                stats_list = await self.containers.container(name).stats(stream=False)
                stats = stats_list[-1] if stats_list else None
        except TimeoutError as err:
            raise DockerStatsTimeoutError(_LOGGER.error, name=name) from err
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise DockerContainerNotFoundError(_LOGGER.warning, name=name) from None
            _LOGGER.error("Can't read stats from %s: %s", name, err)
            raise DockerStatsUnknownError(name=name) from err

        if not stats:
            _LOGGER.error("Docker returned no stats for %s", name)
            raise DockerStatsUnknownError(name=name)

        # Docker returns a stub response containing only the container's
        # id/name (no cpu_stats/memory_stats/networks data) for a
        # container that is stopped or restarting, instead of an error.
        # online_cpus is only ever present while the container is
        # running, making it a reliable way to detect that stub.
        if "online_cpus" not in stats.get("cpu_stats", {}):
            raise DockerContainerNotRunningError(_LOGGER.error, name=name)

        return stats

    async def container_run_inside(self, name: str, command: str) -> ExecReturn:
        """Execute a command inside Docker container."""
        # container() builds the handle from the name with no I/O; exec()
        # below addresses it by name/id directly and will surface a
        # not-found error itself.
        docker_container = self.containers.container(name)

        # Execute - use detach=False to wait for completion and capture output
        try:
            docker_exec = await docker_container.exec(command)
            # start() with detach=False returns a Stream object (not a coroutine)
            stream: Stream = docker_exec.start(detach=False)

            # Read all output from the stream until exec completes
            output_parts = []
            async with stream:
                while msg := await stream.read_out():
                    output_parts.append(msg.data)

            # Combine all output parts
            output = b"".join(output_parts)

            # After stream closes, exec is complete and exit code should be available
            exec_metadata = await docker_exec.inspect()

            # Validate exit code is present
            exit_code = exec_metadata.get("ExitCode")
            if exit_code is None:
                raise DockerError(
                    f"Exec command '{command}' in {name} completed but ExitCode is None. "
                    f"Metadata: {exec_metadata}",
                    _LOGGER.error,
                )
        except aiodocker.DockerError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise DockerNotFound(
                    f"Container {name} not found for running command", _LOGGER.warning
                ) from None
            raise DockerError(
                f"Can't run command in container {name}: {err!s}"
            ) from err
        except TimeoutError as err:
            raise DockerTimeoutError(
                f"Timeout running command in container {name}", _LOGGER.error
            ) from err

        _LOGGER.debug(
            "Exec command '%s' in %s exited with %d", command, name, exit_code
        )
        return ExecReturn(exit_code, output)

    async def remove_image(
        self, image: str, version: AwesomeVersion, latest: bool = True
    ) -> None:
        """Remove a Docker image by version and latest."""
        try:
            if latest:
                _LOGGER.info("Removing image %s with latest", image)
                try:
                    await self.images.delete(f"{image}:latest", force=True)
                except TimeoutError as err:
                    raise DockerTimeoutError(
                        f"Timeout removing image {image}:latest", _LOGGER.warning
                    ) from err
                except aiodocker.DockerError as err:
                    if err.status != HTTPStatus.NOT_FOUND:
                        raise

            _LOGGER.info("Removing image %s with %s", image, version)
            try:
                await self.images.delete(f"{image}:{version!s}", force=True)
            except TimeoutError as err:
                raise DockerTimeoutError(
                    f"Timeout removing image {image}:{version!s}",
                    _LOGGER.warning,
                ) from err
            except aiodocker.DockerError as err:
                if err.status != HTTPStatus.NOT_FOUND:
                    raise

        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't remove image {image}: {err}", _LOGGER.warning
            ) from err

    async def import_image(self, tar_file: Path) -> dict[str, Any] | None:
        """Import a tar file as image."""
        image_tar_stream: BufferedReader | None = None
        try:
            # Lambda avoids need for a cast here. Since return type of open is based on mode
            image_tar_stream = await self.sys_run_in_executor(
                lambda: tar_file.open("rb")
            )
            resp: list[dict[str, Any]] = await self.images.import_image(
                image_tar_stream
            )
        except aiodocker.DockerStreamError as err:
            raise DockerError(
                f"Can't import image from tar: {err.message}", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't import image from tar: {err}", _LOGGER.error
            ) from err
        except OSError as err:
            self.sys_resolution.check_oserror(err)
            raise DockerError(
                f"Can't read tar file {tar_file}: {err}", _LOGGER.error
            ) from err
        finally:
            if image_tar_stream:
                await self.sys_run_in_executor(image_tar_stream.close)

        docker_image_list: list[str] = []
        for chunk in resp:
            if "stream" in chunk:
                if match := RE_IMPORT_IMAGE_STREAM.search(chunk["stream"]):
                    docker_image_list.append(match.group(2))

        if len(docker_image_list) != 1:
            _LOGGER.warning(
                "Unexpected image count %d while importing image from tar",
                len(docker_image_list),
            )
            return None

        try:
            return await self.images.inspect(docker_image_list[0])
        except TimeoutError as err:
            raise DockerTimeoutError(
                "Timeout inspecting imported image", _LOGGER.error
            ) from err
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Could not inspect imported image due to: {err!s}", _LOGGER.error
            ) from err

    async def export_image(
        self, image: str, version: AwesomeVersion, tar_file: Path
    ) -> None:
        """Export current images into a tar file."""
        _LOGGER.info("Exporting image %s to %s", image, tar_file)
        image_tar_stream: BufferedWriter | None = None

        try:
            # Lambda avoids need for a cast here. Since return type of open is based on mode
            image_tar_stream = await self.sys_run_in_executor(
                lambda: tar_file.open("wb")
            )
            async with self.images.export_image(f"{image}:{version}") as content:
                async for chunk in content.iter_chunked(DEFAULT_CHUNK_SIZE):
                    await self.sys_run_in_executor(image_tar_stream.write, chunk)
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't fetch image {image}:{version}: {err}", _LOGGER.error
            ) from err
        except OSError as err:
            self.sys_resolution.check_oserror(err)
            raise DockerError(
                f"Can't write tar file {tar_file}: {err}", _LOGGER.error
            ) from err
        finally:
            if image_tar_stream:
                await self.sys_run_in_executor(image_tar_stream.close)

        _LOGGER.info("Export image %s done", image)

    async def cleanup_old_images(
        self,
        current_image: str,
        current_version: AwesomeVersion,
        old_images: set[str] | None = None,
        *,
        keep_images: set[str] | None = None,
    ) -> None:
        """Clean up old versions of an image."""
        image = f"{current_image}:{current_version!s}"
        try:
            try:
                image_attr = await self.images.inspect(image)
            except TimeoutError as err:
                raise DockerTimeoutError(
                    f"Timeout getting {current_image} for cleanup",
                    _LOGGER.warning,
                ) from err
            except aiodocker.DockerError as err:
                if err.status == HTTPStatus.NOT_FOUND:
                    raise DockerNotFound(
                        f"{current_image} not found for cleanup", _LOGGER.warning
                    ) from None
                raise
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Can't get {current_image} for cleanup", _LOGGER.warning
            ) from err
        keep = {cast(str, image_attr["Id"])}

        if keep_images:
            keep_images -= {image}
            results = await asyncio.gather(
                *[self.images.inspect(image) for image in keep_images],
                return_exceptions=True,
            )
            for result in results:
                # If its not found, no need to preserve it from getting removed
                if (
                    isinstance(result, aiodocker.DockerError)
                    and result.status == HTTPStatus.NOT_FOUND
                ):
                    continue
                if isinstance(result, BaseException):
                    raise DockerError(
                        f"Failed to get one or more images from {keep} during cleanup",
                        _LOGGER.warning,
                    ) from result
                keep.add(cast(str, result["Id"]))

        # Cleanup old and current
        image_names = list(
            old_images | {current_image} if old_images else {current_image}
        )
        try:
            images_list = await self.images.list(filters={"reference": image_names})
        except TimeoutError as err:
            raise DockerTimeoutError(
                "Timeout listing images for cleanup", _LOGGER.warning
            ) from err
        except aiodocker.DockerError as err:
            raise DockerError(
                f"Corrupt docker overlayfs found: {err}", _LOGGER.warning
            ) from err

        for docker_image in images_list:
            if docker_image["Id"] in keep:
                continue

            with suppress(aiodocker.DockerError, TimeoutError):
                _LOGGER.info("Cleanup images: %s", docker_image["RepoTags"])
                await self.images.delete(docker_image["Id"], force=True)
