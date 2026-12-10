"""Test Unix sockets the API listens on."""

import asyncio
from collections.abc import AsyncGenerator, Callable
import errno
from pathlib import Path
import socket
from unittest.mock import patch

from aiohttp import ClientSession, UnixConnector, web
from aiohttp.test_utils import TestClient
import pytest

from supervisor.api import RestAPI
from supervisor.api.sockets import SocketRegistry
from supervisor.apps.app import App
from supervisor.const import CoreState, FeatureFlag
from supervisor.coresys import CoreSys
from supervisor.exceptions import (
    APISocketAlreadyRegisteredError,
    APISocketListenError,
    APISocketPrepareError,
)
from supervisor.homeassistant.const import WSEvent

REGISTRY = web.AppKey("registry", SocketRegistry)


async def _principal_handler(request: web.Request) -> web.Response:
    """Return whether the request was identified by its socket."""
    registry = request.app[REGISTRY]
    return web.Response(text=str(registry.principal_for(request) is not None))


async def _principal_repr_handler(request: web.Request) -> web.Response:
    """Return who the request was identified as by its socket."""
    registry = request.app[REGISTRY]
    return web.Response(text=repr(registry.principal_for(request)))


async def _is_job_handler(request: web.Request) -> web.Response:
    """Return whether the request handler runs within a job."""
    return web.Response(text=str(request.app[REGISTRY].sys_jobs.is_job))


@pytest.fixture(name="registry")
async def fixture_registry(
    coresys: CoreSys,
) -> AsyncGenerator[tuple[SocketRegistry, web.AppRunner]]:
    """Return a socket registry serving a minimal app."""
    app = web.Application()
    app.router.add_get("/", _principal_handler)
    app.router.add_get("/principal", _principal_repr_handler)
    app.router.add_get("/is_job", _is_job_handler)
    runner = web.AppRunner(app)
    registry = SocketRegistry(coresys, runner)
    app[REGISTRY] = registry
    await runner.setup()
    yield registry, runner
    await registry.stop_all()
    await runner.cleanup()


async def _get(path: Path, resource: str = "/") -> str:
    """Request a resource over a Unix socket and return the body."""
    async with (
        ClientSession(connector=UnixConnector(path=str(path))) as session,
        session.get(f"http://localhost{resource}") as resp,
    ):
        assert resp.status == 200
        return await resp.text()


def _plant_nothing(path: Path) -> None:
    """Leave the socket folder missing."""


def _plant_regular_file(path: Path) -> None:
    """Leave a regular file at the socket path."""
    path.parent.mkdir()
    path.write_text("stale")


def _plant_socket_file(path: Path) -> None:
    """Leave a socket file without listener at the socket path."""
    path.parent.mkdir()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.close()


@pytest.mark.parametrize(
    "plant",
    [
        pytest.param(_plant_nothing, id="missing-dir"),
        pytest.param(_plant_regular_file, id="stale-regular-file"),
        pytest.param(_plant_socket_file, id="stale-socket-file"),
    ],
)
async def test_register(
    coresys: CoreSys,
    registry: tuple[SocketRegistry, web.AppRunner],
    tmp_run_dir: Path,
    plant: Callable[[Path], None],
):
    """Test requests on a registered socket are identified by it."""
    sockets, _ = registry
    path = tmp_run_dir / "core" / "test.sock"
    await asyncio.get_running_loop().run_in_executor(None, plant, path)

    await sockets.register(coresys.homeassistant, path)

    assert sockets.paths == [str(path)]
    assert await _get(path) == "True"
    stat = await asyncio.get_running_loop().run_in_executor(None, path.stat)
    assert stat.st_mode & 0o777 == 0o600


async def test_unregister(
    coresys: CoreSys, registry: tuple[SocketRegistry, web.AppRunner], tmp_run_dir: Path
):
    """Test unregistering stops listening and removes the socket file."""
    sockets, _ = registry
    path = tmp_run_dir / "test.sock"
    await sockets.register(coresys.homeassistant, path)

    await sockets.unregister(path)

    assert not sockets.paths
    assert not await asyncio.get_running_loop().run_in_executor(None, path.exists)


async def test_stop_all(
    coresys: CoreSys, registry: tuple[SocketRegistry, web.AppRunner], tmp_run_dir: Path
):
    """Test stopping all sockets releases each of them."""
    sockets, runner = registry
    paths = [tmp_run_dir / "core.sock", tmp_run_dir / "host.sock"]
    await sockets.register(coresys.homeassistant, paths[0])
    await sockets.register(coresys.host, paths[1])

    await sockets.stop_all()

    assert not sockets.paths
    assert not runner.sites
    loop = asyncio.get_running_loop()
    assert not any([await loop.run_in_executor(None, p.exists) for p in paths])


async def test_register_twice(
    coresys: CoreSys, registry: tuple[SocketRegistry, web.AppRunner], tmp_run_dir: Path
):
    """Test a path can only be registered once."""
    sockets, _ = registry
    path = tmp_run_dir / "test.sock"
    await sockets.register(coresys.homeassistant, path)

    with pytest.raises(APISocketAlreadyRegisteredError):
        await sockets.register(coresys.host, path)


async def test_register_concurrently(
    coresys: CoreSys, registry: tuple[SocketRegistry, web.AppRunner], tmp_run_dir: Path
):
    """Test concurrent registrations of one path bind it once."""
    sockets, runner = registry
    path = tmp_run_dir / "test.sock"

    results = await asyncio.gather(
        sockets.register(coresys.homeassistant, path),
        sockets.register(coresys.host, path),
        return_exceptions=True,
    )

    assert results[0] is None
    assert isinstance(results[1], APISocketAlreadyRegisteredError)
    assert len(runner.sites) == 1
    assert await _get(path) == "True"


async def test_failed_start_does_not_poison_retry(
    coresys: CoreSys, registry: tuple[SocketRegistry, web.AppRunner], tmp_run_dir: Path
):
    """Test a failed bind leaves nothing behind that breaks a retry."""
    sockets, runner = registry
    path = tmp_run_dir / "test.sock"

    with (
        patch.object(
            asyncio.get_running_loop(), "create_unix_server", side_effect=OSError
        ),
        pytest.raises(APISocketListenError),
    ):
        await sockets.register(coresys.homeassistant, path)
    assert not runner.sites
    assert not sockets.paths

    await sockets.register(coresys.homeassistant, path)

    assert len(runner.sites) == 1
    assert await _get(path) == "True"


async def test_register_prepare_failure_logs_cause(
    coresys: CoreSys,
    registry: tuple[SocketRegistry, web.AppRunner],
    tmp_run_dir: Path,
    caplog: pytest.LogCaptureFixture,
):
    """Test the OS error behind a failed socket path preparation is logged."""
    sockets, _ = registry
    path = tmp_run_dir / "test.sock"
    await asyncio.get_running_loop().run_in_executor(None, path.mkdir)

    with pytest.raises(APISocketPrepareError):
        await sockets.register(coresys.homeassistant, path)

    assert f"Can't prepare path for API socket {path}: [Errno" in caplog.text


async def test_register_listen_failure_logs_cause(
    coresys: CoreSys,
    registry: tuple[SocketRegistry, web.AppRunner],
    tmp_run_dir: Path,
    caplog: pytest.LogCaptureFixture,
):
    """Test the OS error behind a failed socket bind is logged."""
    sockets, _ = registry
    path = tmp_run_dir / "test.sock"

    with (
        patch.object(
            asyncio.get_running_loop(),
            "create_unix_server",
            side_effect=OSError(errno.EADDRINUSE, "Address in use"),
        ),
        pytest.raises(APISocketListenError),
    ):
        await sockets.register(coresys.homeassistant, path)

    assert (
        f"Can't listen on API socket {path}: [Errno {errno.EADDRINUSE}] Address in use"
        in caplog.text
    )


async def test_principal_for_tcp(
    aiohttp_client: Callable[..., TestClient],
    registry: tuple[SocketRegistry, web.AppRunner],
):
    """Test a request on TCP has no socket principal."""
    sockets, _ = registry
    app = web.Application()
    app[REGISTRY] = sockets
    app.router.add_get("/", _principal_handler)
    client = await aiohttp_client(app)

    resp = await client.get("/")

    assert await resp.text() == "False"


async def test_api_listens_for_core_and_host(coresys: CoreSys, tmp_run_dir: Path):
    """Test the API serves Core and the host OS on their sockets without a token."""
    await coresys.core.set_state(CoreState.RUNNING)
    core_path = tmp_run_dir / "supervisor" / "core" / "supervisor.sock"
    host_path = tmp_run_dir / "supervisor" / "host" / "supervisor.sock"
    api = RestAPI(coresys)
    with patch("supervisor.docker.supervisor.os") as os:
        os.environ = {"SUPERVISOR_NAME": "hassio_supervisor"}
        await api.load()
    await api.start()

    try:
        assert api.sockets.paths == [str(core_path), str(host_path)]
        for path in (core_path, host_path):
            async with (
                ClientSession(connector=UnixConnector(path=str(path))) as session,
                session.get("http://localhost/supervisor/info") as resp,
            ):
                assert resp.status == 200
    finally:
        await api.stop()

    assert not api.sockets.paths
    loop = asyncio.get_running_loop()
    assert not await loop.run_in_executor(None, core_path.exists)
    assert not await loop.run_in_executor(None, host_path.exists)


@pytest.mark.parametrize(("failing", "working"), [("core", "host"), ("host", "core")])
async def test_api_retries_socket(
    coresys: CoreSys, tmp_run_dir: Path, failing: str, working: str
):
    """Test the API retries a failed socket without holding up the other one."""
    failing_path = tmp_run_dir / "supervisor" / failing / "supervisor.sock"
    working_path = tmp_run_dir / "supervisor" / working / "supervisor.sock"
    loop = asyncio.get_running_loop()
    # A directory in the way makes preparing the socket path fail
    await loop.run_in_executor(None, lambda: failing_path.mkdir(parents=True))
    api = RestAPI(coresys)

    with patch("supervisor.api.SOCKET_RETRY_MIN", 0):
        await api.start()
        try:
            assert api.sockets.paths == [str(working_path)]
            await loop.run_in_executor(None, failing_path.rmdir)
            # pylint: disable-next=protected-access
            await asyncio.wait_for(asyncio.gather(*api._socket_retries), timeout=5)

            assert sorted(api.sockets.paths) == sorted(
                [str(working_path), str(failing_path)]
            )
        finally:
            await api.stop()


async def test_api_stop_cancels_socket_retries(coresys: CoreSys, tmp_run_dir: Path):
    """Test stopping the API ends retrying the sockets."""
    loop = asyncio.get_running_loop()
    for name in ("core", "host"):
        path = tmp_run_dir / "supervisor" / name / "supervisor.sock"
        await loop.run_in_executor(None, lambda p=path: p.mkdir(parents=True))
    api = RestAPI(coresys)
    await api.start()
    # pylint: disable-next=protected-access
    retries = list(api._socket_retries)

    await api.stop()

    assert len(retries) == 2
    assert all(retry.cancelled() for retry in retries)
    assert not api.sockets.paths


async def test_app_sockets(
    coresys: CoreSys,
    registry: tuple[SocketRegistry, web.AppRunner],
    install_app_ssh: App,
    install_app_example: App,
):
    """Test each app gets its own socket identifying it."""
    sockets, _ = registry
    ssh_path = install_app_ssh.path_run_supervisor / "supervisor.sock"
    example_path = install_app_example.path_run_supervisor / "supervisor.sock"

    with patch.object(coresys.api, "sockets", sockets):
        await install_app_ssh.prepare_sockets()
        await install_app_example.prepare_sockets()
        # Every start prepares the sockets again
        await install_app_ssh.prepare_sockets()

    assert sockets.paths == [str(ssh_path), str(example_path)]
    assert await _get(ssh_path, "/principal") == "<Addon: local_ssh>"
    assert await _get(example_path, "/principal") == "<Addon: local_example>"

    with pytest.raises(APISocketAlreadyRegisteredError):
        await sockets.register(install_app_ssh, ssh_path)

    await sockets.unregister(ssh_path)

    assert sockets.paths == [str(example_path)]
    assert await _get(example_path, "/principal") == "<Addon: local_example>"


async def test_request_not_in_register_job(
    coresys: CoreSys, registry: tuple[SocketRegistry, web.AppRunner], tmp_run_dir: Path
):
    """Test requests on a socket do not inherit the job that registered it."""
    sockets, _ = registry
    path = tmp_run_dir / "test.sock"

    await sockets.register(coresys.homeassistant, path)

    assert await _get(path, "/is_job") == "False"


async def test_api_streams_events_to_core(coresys: CoreSys, tmp_run_dir: Path):
    """Test the API streams events to Core on its socket without a token."""
    coresys.config.set_feature_flag(FeatureFlag.SUPERVISOR_V2_API, True)
    await coresys.core.set_state(CoreState.RUNNING)
    path = tmp_run_dir / "supervisor" / "core" / "supervisor.sock"
    api = RestAPI(coresys)
    with patch("supervisor.docker.supervisor.os") as os:
        os.environ = {"SUPERVISOR_NAME": "hassio_supervisor"}
        await api.load()
    await api.start()

    try:
        async with (
            ClientSession(connector=UnixConnector(path=str(path))) as session,
            session.ws_connect("http://localhost/v2/events") as ws,
        ):
            coresys.homeassistant.websocket.supervisor_event(WSEvent.STORE_RELOADED)
            message = await ws.receive_json(timeout=1)
    finally:
        await api.stop()

    assert message == {"event": "store_reloaded", "data": {}}
