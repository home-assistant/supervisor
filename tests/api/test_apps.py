"""Test apps api."""

import asyncio
from collections.abc import Awaitable, Callable
import json
from pathlib import PurePath
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, patch

import aiodocker
from aiodocker.containers import DockerContainer
from aiohttp import ClientResponse
from aiohttp.test_utils import TestClient
import pytest

from supervisor.apps.app import App
from supervisor.apps.build import AppBuild
from supervisor.arch import CpuArchManager
from supervisor.const import AppState, CoreState, CpuArch
from supervisor.coresys import CoreSys
from supervisor.docker.app import DockerApp
from supervisor.docker.const import ContainerState
from supervisor.docker.interface import DockerInterface
from supervisor.docker.manager import CommandReturn, DockerAPI
from supervisor.docker.monitor import DockerContainerStateEvent
from supervisor.exceptions import DockerError, HassioError
from supervisor.host.const import LogFormatter
from supervisor.resolution.const import ContextType, IssueType, SuggestionType
from supervisor.resolution.data import Issue, Suggestion
from supervisor.store.repository import Repository
from supervisor.utils.json import json_dumps

from ..common import force_app_state, load_json_fixture
from ..const import TEST_ADDON_SLUG


@pytest.fixture(autouse=True)
async def running_state(coresys: CoreSys) -> None:
    """Set the default state to a fully started system.

    Starting/restarting/rebuilding an app via the API is only allowed once
    Supervisor has fully started (see require_running_system). Tests
    exercising other states set them explicitly.
    """
    await coresys.core.set_state(CoreState.RUNNING)


def _create_test_event(name: str, state: ContainerState) -> DockerContainerStateEvent:
    """Create a container state event."""
    return DockerContainerStateEvent(
        name=name,
        state=state,
        id="abc123",
        time=1,
    )


async def test_apps_info(
    app_api_client_with_root: tuple[TestClient, str], install_app_ssh: App
):
    """Test getting app info."""
    client, root = app_api_client_with_root
    force_app_state(install_app_ssh, AppState.STOPPED)
    install_app_ssh.ingress_panel = True
    install_app_ssh.protected = True
    install_app_ssh.watchdog = False

    resp = await client.get(f"{root}/{TEST_ADDON_SLUG}/info")
    result = await resp.json()
    assert result["data"]["version_latest"] == "9.2.1"
    assert result["data"]["version"] == "9.2.1"
    assert result["data"]["state"] == "stopped"
    assert result["data"]["ingress_panel"] is True
    assert result["data"]["protected"] is True
    assert result["data"]["watchdog"] is False
    assert result["data"]["log_format"] == "plain"


@pytest.mark.parametrize("api_client", ["local_example"], indirect=True)
async def test_apps_info_options_redacted_for_other_app(
    api_client: TestClient,
    install_app_ssh: App,
    install_app_example: App,
):
    """Test a default-role app cannot read another app's options via info."""
    install_app_example.data["hassio_role"] = "default"

    # Request originates from local_example, reading local_ssh's info
    resp = await api_client.get(f"/addons/{TEST_ADDON_SLUG}/info")
    result = await resp.json()
    # Non-secret metadata is still exposed...
    assert result["data"]["slug"] == TEST_ADDON_SLUG
    # ...but user options (which may hold secrets) are redacted
    assert install_app_ssh.options != {}
    assert result["data"]["options"] == {}


@pytest.mark.parametrize("api_client", ["local_example"], indirect=True)
async def test_apps_info_options_exposed_to_manager(
    api_client: TestClient,
    install_app_ssh: App,
    install_app_example: App,
):
    """Test a manager-role app can read another app's options via info."""
    install_app_example.data["hassio_role"] = "manager"

    # Request originates from local_example (manager), reading local_ssh's info
    resp = await api_client.get(f"/addons/{TEST_ADDON_SLUG}/info")
    result = await resp.json()
    assert install_app_ssh.options != {}
    assert result["data"]["options"] == install_app_ssh.options


@pytest.mark.parametrize("api_client", [TEST_ADDON_SLUG], indirect=True)
async def test_apps_info_options_visible_for_self(
    api_client: TestClient,
    install_app_ssh: App,
):
    """Test a default-role app can always read its own options via info."""
    install_app_ssh.data["hassio_role"] = "default"

    resp = await api_client.get("/addons/self/info")
    result = await resp.json()
    assert install_app_ssh.options != {}
    assert result["data"]["options"] == install_app_ssh.options


# DEPRECATED - Remove with legacy routing logic on 1/2023
async def test_apps_info_not_installed(
    api_client: TestClient, coresys: CoreSys, test_repository: Repository
):
    """Test getting app info for not installed app."""
    resp = await api_client.get(f"/addons/{TEST_ADDON_SLUG}/info")
    result = await resp.json()
    assert result["data"]["version_latest"] == "9.2.1"
    assert result["data"]["version"] is None
    assert result["data"]["state"] == "unknown"
    assert result["data"]["update_available"] is False
    assert result["data"]["options"] == {
        "authorized_keys": [],
        "apks": [],
        "password": "",
        "server": {"tcp_forwarding": False},
    }


@pytest.mark.parametrize(
    ("config", "formatter"),
    [
        pytest.param({}, LogFormatter.PLAIN, id="default"),
        pytest.param({"log_format": "plain"}, LogFormatter.PLAIN, id="plain"),
        pytest.param(
            {"log_format": "timestamp"}, LogFormatter.TIMESTAMP, id="timestamp"
        ),
        pytest.param({"log_format": "verbose"}, LogFormatter.VERBOSE, id="verbose"),
    ],
)
async def test_api_app_logs(
    advanced_logs_tester: Callable[..., Awaitable[None]],
    install_app_ssh: App,
    config: dict[str, str],
    formatter: LogFormatter,
):
    """Test app logs."""
    install_app_ssh.data.update(config)
    await advanced_logs_tester(
        "/addons/local_ssh",
        ["addon_local_ssh", "app_local_ssh"],
        formatter,
        v2_path_prefix="/apps/local_ssh",
    )


async def test_api_app_logs_not_installed(api_client: TestClient):
    """Test error is returned for non-existing app."""
    resp = await api_client.get("/addons/hic_sunt_leones/logs")

    assert resp.status == 404
    assert resp.content_type == "text/plain"
    content = await resp.text()
    assert content == "App hic_sunt_leones does not exist"


@pytest.mark.usefixtures("install_app_ssh")
async def test_api_app_logs_latest_epoch_error(
    api_client: TestClient, journald_logs: MagicMock
):
    """Test latest app logs returns sanitized error when epoch lookup fails."""
    mock_response = MagicMock()
    mock_response.text = AsyncMock(return_value="not-json")
    journald_logs.return_value.__aenter__.return_value = mock_response

    resp = await api_client.get("/addons/local_ssh/logs/latest")

    assert resp.status == 500
    assert resp.content_type == "text/plain"
    content = await resp.text()
    assert (
        content
        == "Cannot determine CONTAINER_LOG_EPOCH of addon_local_ssh, app_local_ssh. "
        "Check Supervisor logs for details"
    )


@pytest.mark.usefixtures("docker_logs", "install_app_ssh")
async def test_api_app_logs_error(api_client: TestClient, journald_logs: MagicMock):
    """Test errors are properly handled for app logs."""
    journald_logs.side_effect = HassioError("Something bad happened!")
    resp = await api_client.get("/addons/local_ssh/logs")

    assert resp.status == 400
    assert resp.content_type == "text/plain"
    content = await resp.text()
    assert content == "Something bad happened!"


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_start_healthcheck(
    api_client: TestClient, install_app_ssh: App, container: DockerContainer
):
    """Test starting an app waits for healthy."""
    install_app_ssh.path_data.mkdir()
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STOPPED

    state_changes: list[AppState] = []
    _container_events_task: asyncio.Task | None = None

    async def container_events():
        nonlocal state_changes
        await asyncio.sleep(0)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
        )
        state_changes.append(install_app_ssh.state)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY)
        )

    async def container_events_task(*args, **kwargs):
        nonlocal _container_events_task
        _container_events_task = asyncio.create_task(container_events())

    with patch.object(DockerApp, "run", new=container_events_task):
        resp = await api_client.post("/addons/local_ssh/start")

    assert state_changes == [AppState.STARTUP]
    assert install_app_ssh.state == AppState.STARTED
    assert resp.status == 200


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_restart_healthcheck(
    api_client: TestClient, install_app_ssh: App, container: DockerContainer
):
    """Test restarting an app waits for healthy."""
    install_app_ssh.path_data.mkdir()
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STOPPED

    state_changes: list[AppState] = []
    _container_events_task: asyncio.Task | None = None

    async def container_events():
        nonlocal state_changes
        await asyncio.sleep(0)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
        )
        state_changes.append(install_app_ssh.state)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY)
        )

    async def container_events_task(*args, **kwargs):
        nonlocal _container_events_task
        _container_events_task = asyncio.create_task(container_events())

    with patch.object(DockerApp, "run", new=container_events_task):
        resp = await api_client.post("/addons/local_ssh/restart")

    assert state_changes == [AppState.STARTUP]
    assert install_app_ssh.state == AppState.STARTED
    assert resp.status == 200


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_rebuild_healthcheck(
    api_client: TestClient,
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
):
    """Test rebuilding an app waits for healthy."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.path_data.mkdir()
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STARTUP

    state_changes: list[AppState] = []
    _container_events_task: asyncio.Task | None = None

    async def container_events():
        nonlocal state_changes

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED)
        )
        state_changes.append(install_app_ssh.state)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
        )
        state_changes.append(install_app_ssh.state)
        await asyncio.sleep(0)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY)
        )

    async def container_events_task(*args, **kwargs):
        nonlocal _container_events_task
        _container_events_task = asyncio.create_task(container_events())

    with (
        patch.object(AppBuild, "is_valid", return_value=True),
        patch.object(DockerApp, "is_running", return_value=False),
        patch.object(App, "need_build", new=PropertyMock(return_value=True)),
        patch.object(
            CpuArchManager, "supported", new=PropertyMock(return_value=["amd64"])
        ),
        patch.object(DockerApp, "run", new=container_events_task),
        patch.object(
            coresys.docker,
            "run_command",
            return_value=CommandReturn(0, ["Build successful"]),
        ),
        patch.object(
            DockerApp, "healthcheck", new=PropertyMock(return_value={"exists": True})
        ),
        patch.object(
            type(coresys.config),
            "local_to_extern_path",
            return_value=PurePath("/addon/path/on/host"),
        ),
    ):
        resp = await api_client.post("/addons/local_ssh/rebuild")

    assert state_changes == [AppState.STOPPED, AppState.STARTUP]
    assert install_app_ssh.state == AppState.STARTED
    assert resp.status == 200


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_rebuild_force(
    api_client: TestClient,
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
):
    """Test rebuilding an image-based app with force parameter."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.path_data.mkdir()
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STARTUP

    state_changes: list[AppState] = []
    _container_events_task: asyncio.Task | None = None

    async def container_events():
        nonlocal state_changes

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED)
        )
        state_changes.append(install_app_ssh.state)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
        )
        state_changes.append(install_app_ssh.state)
        await asyncio.sleep(0)

        await install_app_ssh.container_state_changed(
            _create_test_event(f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY)
        )

    async def container_events_task(*args, **kwargs):
        nonlocal _container_events_task
        _container_events_task = asyncio.create_task(container_events())

    # Test 1: Without force, image-based app should fail
    with (
        patch.object(AppBuild, "is_valid", return_value=True),
        patch.object(DockerApp, "is_running", return_value=False),
        patch.object(
            App, "need_build", new=PropertyMock(return_value=False)
        ),  # Image-based
        patch.object(
            CpuArchManager, "supported", new=PropertyMock(return_value=["amd64"])
        ),
    ):
        resp = await api_client.post("/addons/local_ssh/rebuild")

    assert resp.status == 400
    result = await resp.json()
    assert result["message"] == "Cannot rebuild app Terminal & SSH, it is image-based"

    # Reset state for next test
    state_changes.clear()

    # Test 2: With force=True, image-based app should succeed
    with (
        patch.object(AppBuild, "is_valid", return_value=True),
        patch.object(DockerApp, "is_running", return_value=False),
        patch.object(
            App, "need_build", new=PropertyMock(return_value=False)
        ),  # Image-based
        patch.object(
            CpuArchManager, "supported", new=PropertyMock(return_value=["amd64"])
        ),
        patch.object(DockerApp, "run", new=container_events_task),
        patch.object(
            coresys.docker,
            "run_command",
            return_value=CommandReturn(0, ["Build successful"]),
        ),
        patch.object(
            DockerApp, "healthcheck", new=PropertyMock(return_value={"exists": True})
        ),
        patch.object(
            type(coresys.config),
            "local_to_extern_path",
            return_value=PurePath("/addon/path/on/host"),
        ),
    ):
        resp = await api_client.post("/addons/local_ssh/rebuild", json={"force": True})

    assert state_changes == [AppState.STOPPED, AppState.STARTUP]
    assert install_app_ssh.state == AppState.STARTED
    assert resp.status == 200

    await _container_events_task


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_uninstall(
    app_api_client_with_root: tuple[TestClient, str],
    coresys: CoreSys,
    install_app_example: App,
):
    """Test uninstall."""
    client, root = app_api_client_with_root
    install_app_example.data["map"].append({"type": "addon_config", "read_only": False})
    install_app_example.path_config.mkdir()
    (test_file := install_app_example.path_config / "test.txt").touch()

    resp = await client.post(f"{root}/local_example/uninstall")
    assert resp.status == 200
    assert not coresys.apps.get("local_example", local_only=True)
    assert test_file.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_uninstall_remove_config(
    app_api_client_with_root: tuple[TestClient, str],
    coresys: CoreSys,
    install_app_example: App,
):
    """Test uninstall and remove config."""
    client, root = app_api_client_with_root
    install_app_example.data["map"].append({"type": "addon_config", "read_only": False})
    (test_folder := install_app_example.path_config).mkdir()
    (install_app_example.path_config / "test.txt").touch()

    resp = await client.post(
        f"{root}/local_example/uninstall", json={"remove_config": True}
    )
    assert resp.status == 200
    assert not coresys.apps.get("local_example", local_only=True)
    assert not test_folder.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_api_app_system_managed(
    api_client: TestClient,
    coresys: CoreSys,
    install_app_example: App,
    caplog: pytest.LogCaptureFixture,
):
    """Test setting system managed for an app."""
    install_app_example.data["ingress"] = False

    # Not system managed
    resp = await api_client.get("/addons")
    body = await resp.json()
    assert body["data"]["addons"][0]["slug"] == "local_example"
    assert body["data"]["addons"][0]["system_managed"] is False

    resp = await api_client.get("/addons/local_example/info")
    body = await resp.json()
    assert body["data"]["system_managed"] is False
    assert body["data"]["system_managed_config_entry"] is None

    # Mark as system managed
    coresys.apps.data.save_data.reset_mock()
    resp = await api_client.post(
        "/addons/local_example/sys_options",
        json={"system_managed": True, "system_managed_config_entry": "abc123"},
    )
    assert resp.status == 200
    coresys.apps.data.save_data.assert_called_once()

    resp = await api_client.get("/addons")
    body = await resp.json()
    assert body["data"]["addons"][0]["system_managed"] is True

    resp = await api_client.get("/addons/local_example/info")
    body = await resp.json()
    assert body["data"]["system_managed"] is True
    assert body["data"]["system_managed_config_entry"] == "abc123"

    # Revert. Log that cannot have a config entry if not system managed
    coresys.apps.data.save_data.reset_mock()
    resp = await api_client.post(
        "/addons/local_example/sys_options",
        json={"system_managed": False, "system_managed_config_entry": "abc123"},
    )
    assert resp.status == 200
    coresys.apps.data.save_data.assert_called_once()
    assert "Ignoring system managed config entry" in caplog.text

    resp = await api_client.get("/addons")
    body = await resp.json()
    assert body["data"]["addons"][0]["system_managed"] is False

    resp = await api_client.get("/addons/local_example/info")
    body = await resp.json()
    assert body["data"]["system_managed"] is False
    assert body["data"]["system_managed_config_entry"] is None


async def test_app_options_boot_mode_manual_only_invalid(
    api_client: TestClient, install_app_example: App
):
    """Test changing boot mode is invalid if set to manual only."""
    install_app_example.data["ingress"] = False
    resp = await api_client.get("/addons/local_example/info")
    assert resp.status == 200
    body = await resp.json()
    assert body["data"]["boot"] == "manual"
    assert body["data"]["boot_config"] == "manual_only"

    resp = await api_client.post("/addons/local_example/options", json={"boot": "auto"})
    assert resp.status == 400
    body = await resp.json()
    assert (
        body["message"]
        == "App local_example boot option is set to manual_only so it cannot be changed"
    )
    assert body["error_key"] == "app_boot_config_cannot_change_error"
    assert body["extra_fields"] == {
        "app": "local_example",
        "boot_config": "manual_only",
    }


async def get_message(resp: ClientResponse, json_expected: bool) -> str:
    """Get message from response based on response type."""
    if json_expected:
        body = await resp.json()
        return body["message"]
    return await resp.text()


@pytest.mark.parametrize(
    ("method", "action", "json_expected"),
    [
        ("get", "bad/info", True),
        ("post", "bad/uninstall", True),
        ("post", "bad/start", True),
        ("post", "bad/stop", True),
        ("post", "bad/restart", True),
        ("post", "bad/options", True),
        ("post", "bad/sys_options", True),
        ("post", "bad/options/validate", True),
        ("post", "bad/rebuild", True),
        ("post", "bad/stdin", True),
        ("post", "bad/security", True),
        ("get", "bad/stats", True),
        ("get", "bad/logs", False),
        ("get", "bad/logs/follow", False),
        ("get", "bad/logs/boots/1", False),
        ("get", "bad/logs/boots/1/follow", False),
    ],
)
async def test_app_not_found(
    app_api_client_with_root: tuple[TestClient, str],
    method: str,
    action: str,
    json_expected: bool,
):
    """Test app not found error."""
    client, root = app_api_client_with_root
    resp = await client.request(method, f"{root}/{action}")
    assert resp.status == 404
    assert await get_message(resp, json_expected) == "App bad does not exist"


@pytest.mark.parametrize(
    ("method", "action", "json_expected"),
    [
        ("post", "local_ssh/uninstall", True),
        ("post", "local_ssh/start", True),
        ("post", "local_ssh/stop", True),
        ("post", "local_ssh/restart", True),
        ("post", "local_ssh/options", True),
        ("post", "local_ssh/sys_options", True),
        ("post", "local_ssh/options/validate", True),
        ("post", "local_ssh/rebuild", True),
        ("post", "local_ssh/stdin", True),
        ("post", "local_ssh/security", True),
        ("get", "local_ssh/stats", True),
        ("get", "local_ssh/logs", False),
        ("get", "local_ssh/logs/follow", False),
        ("get", "local_ssh/logs/boots/1", False),
        ("get", "local_ssh/logs/boots/1/follow", False),
    ],
)
@pytest.mark.usefixtures("test_repository")
async def test_app_not_installed(
    app_api_client_with_root: tuple[TestClient, str],
    method: str,
    action: str,
    json_expected: bool,
):
    """Test app not installed error."""
    client, root = app_api_client_with_root
    resp = await client.request(method, f"{root}/{action}")
    assert resp.status == 400
    assert await get_message(resp, json_expected) == "App is not installed"


async def test_app_set_options(
    app_api_client_with_root: tuple[TestClient, str], install_app_example: App
):
    """Test setting options for an app."""
    client, root = app_api_client_with_root
    resp = await client.post(
        f"{root}/local_example/options", json={"options": {"message": "test"}}
    )
    assert resp.status == 200
    assert install_app_example.options == {"message": "test"}


async def test_app_set_options_keeps_secret_refs(
    app_api_client_with_root: tuple[TestClient, str],
    install_app_example: App,
    coresys: CoreSys,
):
    """Test !secret references persist as references, not resolved values."""
    client, root = app_api_client_with_root
    coresys.homeassistant.secrets.secrets = {"example_secret": "hunter2"}
    install_app_example.data["schema"] = {
        "message": "str?",
        "credentials": {"username": "str", "password": "str"},
        "servers": [{"host": "str", "token": "str"}],
    }

    options = {
        "message": "!secret example_secret",
        "credentials": {"username": "alice", "password": "!secret example_secret"},
        "servers": [
            {"host": "server1", "token": "!secret example_secret"},
            {"host": "server2", "token": "plain-token"},
        ],
    }
    resp = await client.post(f"{root}/local_example/options", json={"options": options})
    assert resp.status == 200
    assert install_app_example.options == options


async def test_app_reset_options(
    app_api_client_with_root: tuple[TestClient, str], install_app_example: App
):
    """Test resetting options for an app to defaults.

    Fixes SUPERVISOR-171F.
    """
    client, root = app_api_client_with_root
    # First set some custom options
    install_app_example.options = {"message": "custom"}
    assert install_app_example.persist["options"] == {"message": "custom"}

    # Reset to defaults by sending null
    resp = await client.post(f"{root}/local_example/options", json={"options": None})
    assert resp.status == 200

    # Persisted options should be empty (meaning defaults will be used)
    assert install_app_example.persist["options"] == {}


@pytest.mark.usefixtures("install_app_example")
async def test_app_set_options_error(api_client: TestClient):
    """Test setting options for an app."""
    resp = await api_client.post(
        "/addons/local_example/options", json={"options": {"message": True}}
    )
    assert resp.status == 400
    body = await resp.json()
    assert (
        body["message"]
        == "App local_example has invalid options: expected str. Got {'message': True}"
    )
    assert body["error_key"] == "app_configuration_invalid_error"
    assert body["extra_fields"] == {
        "app": "local_example",
        "validation_error": "expected str. Got {'message': True}",
    }


async def test_app_start_options_error(
    api_client: TestClient,
    install_app_example: App,
    caplog: pytest.LogCaptureFixture,
):
    """Test error writing options when trying to start app."""
    install_app_example.options = {"message": "hello"}

    # Simulate OS error trying to write the file
    with patch("supervisor.utils.json.atomic_write", side_effect=OSError("fail")):
        resp = await api_client.post("/addons/local_example/start")
        assert resp.status == 500
        body = await resp.json()
        assert (
            body["message"]
            == "An unknown error occurred with app local_example. Check Supervisor logs for details"
        )
        assert body["error_key"] == "app_unknown_error"
        assert body["extra_fields"] == {
            "app": "local_example",
        }
        assert "App local_example can't write options" in caplog.text

    # Simulate an update with a breaking change for options schema creating failure on start
    caplog.clear()
    install_app_example.data["schema"] = {"message": "bool"}
    resp = await api_client.post("/addons/local_example/start")
    assert resp.status == 400
    body = await resp.json()
    assert (
        body["message"]
        == "App local_example has invalid options: expected boolean. Got {'message': 'hello'}"
    )
    assert body["error_key"] == "app_configuration_invalid_error"
    assert body["extra_fields"] == {
        "app": "local_example",
        "validation_error": "expected boolean. Got {'message': 'hello'}",
    }
    assert (
        "App local_example has invalid options: expected boolean. Got {'message': 'hello'}"
        in caplog.text
    )


@pytest.mark.parametrize(("method", "action"), [("get", "stats"), ("post", "stdin")])
@pytest.mark.usefixtures("install_app_example")
async def test_app_not_running_error(api_client: TestClient, method: str, action: str):
    """Test app not running error for endpoints that require that.

    v2 stats always uses one-shot mode, which doesn't check whether the
    container is running (see test_app_stats_v2_one_shot_ignores_not_running),
    so this only covers v1 for the "stats" action.
    """
    with patch.object(App, "with_stdin", new=PropertyMock(return_value=True)):
        resp = await api_client.request(method, f"/addons/local_example/{action}")

    assert resp.status == 400
    body = await resp.json()
    assert body["message"] == "App local_example is not running"
    assert body["error_key"] == "app_not_running_error"
    assert body["extra_fields"] == {"app": "local_example"}


@pytest.mark.usefixtures("install_app_example")
async def test_app_not_running_error_stdin_v2(api_client_v2: TestClient):
    """Test app not running error for stdin on v2."""
    with patch.object(App, "with_stdin", new=PropertyMock(return_value=True)):
        resp = await api_client_v2.post("/v2/apps/local_example/stdin")

    assert resp.status == 400
    body = await resp.json()
    assert body["message"] == "App local_example is not running"
    assert body["error_key"] == "app_not_running_error"
    assert body["extra_fields"] == {"app": "local_example"}


@pytest.mark.usefixtures("install_app_example")
async def test_app_stats_v2_one_shot_ignores_not_running(api_client_v2: TestClient):
    """Test v2 app stats always uses one-shot mode, which doesn't require the container to be running."""
    stats_fixture = load_json_fixture("container_stats.json")
    del stats_fixture["precpu_stats"]

    with patch.object(
        DockerAPI, "_query_one_shot_stats", AsyncMock(return_value=stats_fixture)
    ):
        resp = await api_client_v2.get("/v2/apps/local_example/stats")

    assert resp.status == 200
    result = await resp.json()
    assert "cpu_percent" not in result["data"]
    assert result["data"]["cpu_usage"] == 190


@pytest.mark.usefixtures("install_app_example")
async def test_app_stats_v1(api_client: TestClient, container: DockerContainer):
    """Test v1 app stats returns a windowed sample including cpu_percent."""
    container.show.return_value["State"]["Status"] = "running"
    container.stats = AsyncMock(
        return_value=[load_json_fixture("container_stats.json")]
    )

    resp = await api_client.get("/addons/local_example/stats")

    assert resp.status == 200
    result = await resp.json()
    assert result["data"]["cpu_percent"] == 90.0
    assert result["data"]["memory_usage"] == 59700000


@pytest.mark.usefixtures("install_app_example")
async def test_app_write_stdin_not_supported_error(
    app_api_client_with_root: tuple[TestClient, str],
):
    """Test error when trying to write stdin to app that does not support it."""
    client, root = app_api_client_with_root
    resp = await client.post(f"{root}/local_example/stdin")
    assert resp.status == 400
    body = await resp.json()
    assert body["message"] == "App local_example does not support writing to stdin"
    assert body["error_key"] == "app_not_supported_write_stdin_error"
    assert body["extra_fields"] == {"app": "local_example"}


@pytest.mark.usefixtures("install_app_ssh")
async def test_app_rebuild_fails_error(api_client: TestClient, coresys: CoreSys):
    """Test error when build fails during rebuild for app."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.docker.containers.create.side_effect = aiodocker.DockerError(
        500, {"message": "fail"}
    )

    with (
        patch.object(
            CpuArchManager,
            "supported",
            new=PropertyMock(return_value=[CpuArch.AARCH64]),
        ),
        patch.object(
            CpuArchManager, "default", new=PropertyMock(return_value=CpuArch.AARCH64)
        ),
        patch.object(AppBuild, "get_docker_args", return_value={"command": ["build"]}),
    ):
        resp = await api_client.post("/addons/local_ssh/rebuild")
    assert resp.status == 500
    body = await resp.json()
    assert (
        body["message"]
        == "An unknown error occurred while trying to build the image for app local_ssh. Check Supervisor logs for details"
    )
    assert body["error_key"] == "app_build_failed_unknown_error"
    assert body["extra_fields"] == {
        "app": "local_ssh",
    }


# ── V2 API tests ──────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("install_app_ssh")
async def test_v2_list_apps_uses_apps_key(api_client_v2: TestClient):
    """V2 GET /v2/apps returns 'apps' key (not 'addons')."""
    resp = await api_client_v2.get("/v2/apps")
    assert resp.status == 200
    body = await resp.json()
    assert "apps" in body["data"]
    assert "addons" not in body["data"]
    assert body["data"]["apps"][0]["slug"] == "local_ssh"


@pytest.mark.usefixtures("install_app_ssh")
async def test_v1_list_apps_includes_deprecated_advanced(api_client: TestClient):
    """V1 GET /addons keeps deprecated advanced field."""
    resp = await api_client.get("/addons")
    assert resp.status == 200

    body = await resp.json()
    assert "advanced" in body["data"]["addons"][0]


@pytest.mark.usefixtures("install_app_ssh")
async def test_v2_list_apps_excludes_deprecated_advanced(api_client_v2: TestClient):
    """V2 GET /v2/apps drops deprecated advanced field."""
    resp = await api_client_v2.get("/v2/apps")
    assert resp.status == 200

    body = await resp.json()
    assert "advanced" not in body["data"]["apps"][0]


async def test_v1_app_state_stopping_reported_as_started(
    api_client: TestClient, install_app_ssh: App
):
    """V1 predates the stopping state and reports a stopping app as started."""
    force_app_state(install_app_ssh, AppState.STOPPING)

    resp = await api_client.get("/addons")
    assert (await resp.json())["data"]["addons"][0]["state"] == "started"

    resp = await api_client.get(f"/addons/{TEST_ADDON_SLUG}/info")
    assert (await resp.json())["data"]["state"] == "started"

    resp = await api_client.get("/supervisor/info")
    assert (await resp.json())["data"]["addons"][0]["state"] == "started"


async def test_v2_app_state_stopping(api_client_v2: TestClient, install_app_ssh: App):
    """V2 reports a stopping app as stopping."""
    force_app_state(install_app_ssh, AppState.STOPPING)

    resp = await api_client_v2.get("/v2/apps")
    assert (await resp.json())["data"]["apps"][0]["state"] == "stopping"

    resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/info")
    assert (await resp.json())["data"]["state"] == "stopping"


async def test_v2_app_status(api_client_v2: TestClient, install_app_ssh: App):
    """V2 app status endpoints return the status, including the operation."""
    statuses: list[dict[str, Any]] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/status")
        statuses.append((await resp.json())["data"])
        resp = await api_client_v2.get("/v2/apps/status")
        statuses.extend((await resp.json())["data"]["apps"])

    with patch.object(DockerInterface, "stop", side_effect=mock_stop):
        await install_app_ssh.stop()

    assert [status["operation"]["name"] for status in statuses] == [
        "stopping",
        "stopping",
    ]

    resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/status")
    assert (await resp.json())["data"] == json.loads(json_dumps(install_app_ssh.status))


@pytest.mark.usefixtures("test_repository")
async def test_v2_app_status_pending_install(
    api_client_v2: TestClient, coresys: CoreSys
):
    """V2 app status endpoints include an app which is still being installed."""
    coresys.apps.pending[TEST_ADDON_SLUG] = App(coresys, TEST_ADDON_SLUG)

    resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/status")
    status = (await resp.json())["data"]
    assert status["slug"] == TEST_ADDON_SLUG
    assert status["version"] is None

    resp = await api_client_v2.get("/v2/apps/status")
    assert [app["slug"] for app in (await resp.json())["data"]["apps"]] == [
        TEST_ADDON_SLUG
    ]

    resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/info")
    assert resp.status == 400


async def test_v2_app_status_not_found(api_client_v2: TestClient):
    """V2 app status of an unknown app is not found."""
    resp = await api_client_v2.get("/v2/apps/does_not_exist/status")
    assert resp.status == 404


async def test_v2_app_info_operation(api_client_v2: TestClient, install_app_ssh: App):
    """V2 app info includes the operation in progress."""
    operations: list[dict[str, Any]] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/info")
        operations.append((await resp.json())["data"]["operation"])

    with patch.object(DockerInterface, "stop", side_effect=mock_stop):
        await install_app_ssh.stop()

    assert [operation["name"] for operation in operations] == ["stopping"]

    resp = await api_client_v2.get(f"/v2/apps/{TEST_ADDON_SLUG}/info")
    assert (await resp.json())["data"]["operation"] is None


@pytest.mark.usefixtures("install_app_ssh")
async def test_apps_list_and_v1_info_exclude_operation(
    api_client: TestClient, api_client_v2: TestClient
):
    """App list leaves the operation to status endpoints and v1 info excludes it."""
    resp = await api_client_v2.get("/v2/apps")
    assert "operation" not in (await resp.json())["data"]["apps"][0]

    resp = await api_client.get(f"/addons/{TEST_ADDON_SLUG}/info")
    assert "operation" not in (await resp.json())["data"]


@pytest.mark.usefixtures("install_app_ssh")
async def test_apps_info_versioned_advanced_field(
    app_api_client_with_root: tuple[TestClient, str],
):
    """V1 app info keeps advanced, v2 app info drops it."""
    client, root = app_api_client_with_root

    resp = await client.get(f"{root}/{TEST_ADDON_SLUG}/info")
    assert resp.status == 200

    data = (await resp.json())["data"]
    if root == "/addons":
        assert "advanced" in data
    else:
        assert "advanced" not in data


@pytest.mark.usefixtures("os_available", "journald_logs")
@pytest.mark.parametrize(
    ("query", "accept", "formatter"),
    [
        pytest.param("format=plain", "text/plain", LogFormatter.PLAIN, id="plain"),
        pytest.param(
            "format=verbose", "text/plain", LogFormatter.VERBOSE, id="verbose"
        ),
        pytest.param(
            "verbose", "text/plain", LogFormatter.VERBOSE, id="legacy-verbose"
        ),
        pytest.param("", "text/x-log", LogFormatter.VERBOSE, id="legacy-accept"),
        pytest.param(
            "format=plain&verbose",
            "text/x-log",
            LogFormatter.PLAIN,
            id="explicit-priority",
        ),
    ],
)
async def test_api_app_logs_format_override(
    app_api_client_with_root: tuple[TestClient, str],
    coresys: CoreSys,
    install_app_ssh: App,
    journal_logs_reader: MagicMock,
    query: str,
    accept: str,
    formatter: LogFormatter,
):
    """Request formatting overrides the app's default log format."""
    client, root = app_api_client_with_root
    install_app_ssh.data["log_format"] = "timestamp"
    resp = await client.get(
        f"{root}/local_ssh/logs?{query}", headers={"Accept": accept}
    )
    assert resp.status == 200
    journal_logs_reader.assert_called_once_with(
        ANY, formatter, False, tz=coresys.timezone_tzinfo
    )


async def test_app_start_slug_too_long_for_core_socket(
    api_client: TestClient, install_app_ssh: App
):
    """Test an app with Core API access and a slug over the cap can't start."""
    install_app_ssh.data["homeassistant_api"] = True

    with (
        patch("supervisor.apps.model.SLUG_MAX_LENGTH", 5),
        patch.object(DockerAPI, "run") as run,
    ):
        resp = await api_client.post("/addons/local_ssh/start")

    assert resp.status == 400
    body = await resp.json()
    assert body["error_key"] == "app_slug_too_long_for_core_socket_error"
    assert body["message"] == (
        "App Terminal & SSH can't start: its slug is longer than 60 characters, too "
        "long for its Home Assistant API socket. Please report this to the app "
        "developer"
    )
    assert body["extra_fields"] == {
        "app": "Terminal & SSH",
        "slug": "local_ssh",
        "max_length": 60,
    }
    run.assert_not_called()


@pytest.mark.parametrize(
    (
        "stop_side_effect",
        "expected_status",
        "expected_issues",
        "expected_suggestions",
    ),
    [
        pytest.param(None, 200, [], [], id="success"),
        pytest.param(
            DockerError("boom"),
            500,
            [
                Issue(
                    IssueType.WATCHDOG_RESTART_FAILED,
                    ContextType.ADDON,
                    reference=TEST_ADDON_SLUG,
                )
            ],
            [
                Suggestion(
                    SuggestionType.EXECUTE_START,
                    ContextType.ADDON,
                    reference=TEST_ADDON_SLUG,
                )
            ],
            id="docker_error",
        ),
    ],
)
async def test_api_app_stop_watchdog_issue(
    app_api_client_with_root: tuple[TestClient, str],
    coresys: CoreSys,
    install_app_ssh: App,
    stop_side_effect: Exception | None,
    expected_status: int,
    expected_issues: list[Issue],
    expected_suggestions: list[Suggestion],
) -> None:
    """Test API app stop dismisses the watchdog failed issue only on success."""
    client, root = app_api_client_with_root
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    with patch.object(DockerInterface, "stop", side_effect=stop_side_effect):
        resp = await client.post(f"{root}/local_ssh/stop")

    assert resp.status == expected_status
    assert coresys.resolution.issues == expected_issues
    assert coresys.resolution.suggestions == expected_suggestions
