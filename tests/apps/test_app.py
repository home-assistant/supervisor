"""Test Home Assistant Apps."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import timedelta
import errno
from http import HTTPStatus
import logging
import os
from pathlib import Path, PurePath
from tarfile import TarFile
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, call, patch

import aiodocker
from aiodocker.containers import DockerContainer
from awesomeversion import AwesomeVersion
import pytest
from securetar import SecureTarArchive, SecureTarFile

from supervisor.api.sockets import SocketRegistry
from supervisor.apps.app import App
from supervisor.apps.const import (
    ATTR_BREAKING_VERSIONS,
    WATCHDOG_MAX_ATTEMPTS,
    WATCHDOG_RETRY_SECONDS,
    WATCHDOG_THROTTLE_MAX_CALLS,
    AppBackupMode,
    AppOperation,
    AppOperationInitiator,
    HomeAssistantAPIRole,
)
from supervisor.apps.model import AppModel, read_in_repository, resolve_in_repository
from supervisor.apps.options import AppOptions
from supervisor.apps.validate import SCHEMA_APP_USER
from supervisor.const import (
    ATTR_ADVANCED,
    ATTR_IMAGE,
    ATTR_LOCATION,
    ATTR_PORTS,
    ATTR_SLUG,
    AppBoot,
    AppState,
    BusEvent,
    FeatureFlag,
)
from supervisor.coresys import CoreSys
from supervisor.docker.app import DockerApp
from supervisor.docker.const import ContainerState
from supervisor.docker.interface import DockerInterface
from supervisor.docker.manager import CommandReturn, DockerAPI
from supervisor.docker.monitor import DockerContainerStateEvent
from supervisor.exceptions import (
    APISocketListenError,
    AppConfigurationDeviceMissingError,
    AppConfigurationInvalidError,
    AppFileReadError,
    AppNotRunningError,
    AppNotSupportedArchitectureError,
    AppPortConflict,
    AppPrePostBackupCommandReturnedError,
    AppRepositoryFileUnsafeError,
    AppsError,
    AppsJobError,
    AppSlugTooLongForCoreSocketError,
    AppSocketDirsError,
    AppSocketListenError,
    AppStatsTimeoutError,
    AppUnknownError,
    AudioUpdateError,
    DockerAPIError,
    DockerContainerNotFoundError,
    DockerContainerNotRunningError,
    DockerError,
    DockerRegistryAuthError,
    DockerStatsTimeoutError,
    HassioError,
    HostAppArmorError,
    StoreRepositoryFileUnsafeError,
)
from supervisor.hardware.helper import HwHelper
from supervisor.homeassistant.api import APIState, HomeAssistantAPI
from supervisor.homeassistant.const import WSEvent, WSType
from supervisor.ingress import Ingress
from supervisor.jobs.const import JOB_GROUP_APP
from supervisor.resolution.const import (
    ContextType,
    IssueType,
    SuggestionType,
    UnhealthyReason,
)
from supervisor.resolution.data import Issue, Suggestion
from supervisor.store.app import AppStore
from supervisor.utils.dt import utcnow

from .test_manager import BOOT_FAIL_ISSUE, BOOT_FAIL_SUGGESTIONS

from tests.common import (
    MockResponse,
    fire_bus_event,
    force_app_state,
    get_fixture_path,
    is_in_list,
    reset_rate_limited_calls,
)
from tests.const import TEST_ADDON_SLUG

_ALL_BACKOFF_SLEEPS = [
    call(WATCHDOG_RETRY_SECONDS << i) for i in range(WATCHDOG_MAX_ATTEMPTS - 1)
]
_WATCHDOG_FAILED_ISSUE = Issue(
    IssueType.WATCHDOG_RESTART_FAILED, ContextType.ADDON, reference=TEST_ADDON_SLUG
)
_WATCHDOG_START_SUGGESTION = Suggestion(
    SuggestionType.EXECUTE_START, ContextType.ADDON, reference=TEST_ADDON_SLUG
)


@pytest.fixture(autouse=True)
def reset_watchdog_rate_limit() -> None:
    """Reset the app watchdog rate limit, which outlives each test."""
    reset_rate_limited_calls(
        App._restart_after_problem,  # pylint: disable=protected-access
        JOB_GROUP_APP.format(slug=TEST_ADDON_SLUG),
    )


async def _fire_test_event(
    coresys: CoreSys,
    name: str,
    state: ContainerState,
    exit_code: int | None = None,
) -> None:
    """Fire a test event and await the listener tasks the bus spawned."""
    await fire_bus_event(
        coresys,
        BusEvent.DOCKER_CONTAINER_STATE_CHANGE,
        DockerContainerStateEvent(
            name=name,
            state=state,
            id="abc123",
            time=1,
            exit_code=exit_code,
        ),
    )


def test_options_merge(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test options merge."""
    app = coresys.apps.get(TEST_ADDON_SLUG)

    assert app.options == {
        "apks": [],
        "authorized_keys": [],
        "password": "",
        "server": {"tcp_forwarding": False},
    }

    app.options = {"password": "test"}
    assert app.persist["options"] == {"password": "test"}
    assert app.options == {
        "apks": [],
        "authorized_keys": [],
        "password": "test",
        "server": {"tcp_forwarding": False},
    }

    app.options = {"password": "test", "apks": ["gcc"]}
    assert app.persist["options"] == {"password": "test", "apks": ["gcc"]}
    assert app.options == {
        "apks": ["gcc"],
        "authorized_keys": [],
        "password": "test",
        "server": {"tcp_forwarding": False},
    }

    app.options = {"password": "test", "server": {"tcp_forwarding": True}}
    assert app.persist["options"] == {
        "password": "test",
        "server": {"tcp_forwarding": True},
    }
    assert app.options == {
        "apks": [],
        "authorized_keys": [],
        "password": "test",
        "server": {"tcp_forwarding": True},
    }

    # Test overwrite
    test = app.options
    test["server"]["test"] = 1
    assert app.options == {
        "apks": [],
        "authorized_keys": [],
        "password": "test",
        "server": {"tcp_forwarding": True},
    }
    app.options = {"password": "test", "server": {"tcp_forwarding": True}}


async def test_app_state_listener(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test app is setting state from docker events."""
    with (
        patch.object(DockerApp, "attach"),
        patch.object(DockerApp, "current_state", return_value=ContainerState.UNKNOWN),
    ):
        await install_app_ssh.load()

    assert install_app_ssh.state == AppState.UNKNOWN

    with patch.object(App, "watchdog_container"):
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        assert install_app_ssh.state == AppState.STARTED

        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )
        assert install_app_ssh.state == AppState.STOPPED

        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STARTING
        )
        assert install_app_ssh.state == AppState.STARTUP

        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY
        )
        assert install_app_ssh.state == AppState.STARTED

        await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.FAILED)
        assert install_app_ssh.state == AppState.ERROR

        # Test other apps are ignored
        await _fire_test_event(
            coresys, "app_local_non_installed", ContainerState.RUNNING
        )
        assert install_app_ssh.state == AppState.ERROR


@pytest.mark.parametrize(
    ("websocket_v2_enabled", "expected_data"),
    [
        pytest.param(
            False,
            lambda app: {
                "event": "addon",
                "slug": TEST_ADDON_SLUG,
                "state": AppState.STARTED,
            },
            id="v1",
        ),
        pytest.param(True, lambda app: {"event": "app"} | app.status, id="v2"),
    ],
)
async def test_app_state_event_name_compatibility(
    install_app_ssh: App,
    ha_ws_client: AsyncMock,
    websocket_v2_enabled: bool,
    expected_data: Callable[[App], dict[str, Any]],
) -> None:
    """Test app state event uses legacy/new metadata based on WS v2 feature flag."""
    install_app_ssh.sys_config.set_feature_flag(
        FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, websocket_v2_enabled
    )

    with (
        patch.object(DockerApp, "attach"),
        patch.object(DockerApp, "current_state", return_value=ContainerState.UNKNOWN),
        patch.object(App, "watchdog_container"),
    ):
        await install_app_ssh.load()
        ha_ws_client.async_send_command.reset_mock()

        await _fire_test_event(
            install_app_ssh.coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        await asyncio.sleep(0)

    ha_ws_client.async_send_command.assert_any_call(
        {
            "type": WSType.SUPERVISOR_EVENT,
            "data": expected_data(install_app_ssh),
        }
    )


@pytest.mark.parametrize(
    "not_started_state",
    [
        pytest.param(AppState.ERROR, id="error"),
        pytest.param(AppState.STOPPED, id="stopped"),
    ],
)
async def test_app_not_started_pushes_next_discovery_send(
    coresys: CoreSys,
    install_app_ssh: App,
    install_app_example: App,
    websession: MagicMock,
    not_started_state: AppState,
) -> None:
    """Test the first discovery send after an app was not started is pushed.

    Home Assistant lists discovery messages only of started apps, so it may have
    missed the message in the meantime.
    """
    coresys.homeassistant.api._ensure_access_token = AsyncMock()  # pylint: disable=protected-access
    websession.request.return_value = MockResponse()
    force_app_state(install_app_ssh, AppState.STARTED)
    force_app_state(install_app_example, AppState.STARTED)
    message = await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.discovery.send(install_app_example, "test", {})
    await coresys.block_till_done()
    websession.request.reset_mock()

    force_app_state(install_app_ssh, not_started_state)
    force_app_state(install_app_ssh, AppState.STARTED)
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()

    websession.request.assert_called_once()
    assert websession.request.call_args.args[0] == "post"
    assert (
        str(websession.request.call_args.args[1])
        == f"http://172.30.32.1/api/hassio_push/discovery/{message.uuid}"
    )
    assert websession.request.call_args.kwargs["json"] == {
        "addon": TEST_ADDON_SLUG,
        "service": "test",
        "uuid": message.uuid,
    }

    # Only the first send is pushed, and the app which kept running is not
    websession.request.reset_mock()
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.discovery.send(install_app_example, "test", {})
    await coresys.block_till_done()
    websession.request.assert_not_called()


@pytest.mark.parametrize(
    "state_at_push_end",
    [
        pytest.param(AppState.STOPPED, id="stopped"),
        pytest.param(AppState.STARTED, id="restarted"),
    ],
)
async def test_app_stopped_during_discovery_push_pushes_next_send(
    coresys: CoreSys,
    install_app_ssh: App,
    websession: MagicMock,
    state_at_push_end: AppState,
) -> None:
    """Test the next send is pushed if the app stopped while its push was running.

    The push reached Home Assistant, but the app's next start needs it again.
    """
    coresys.homeassistant.api._ensure_access_token = AsyncMock()  # pylint: disable=protected-access
    websession.request.return_value = MockResponse()
    force_app_state(install_app_ssh, AppState.STARTED)

    async def stop_app_during_push() -> APIState:
        force_app_state(install_app_ssh, AppState.STOPPED)
        force_app_state(install_app_ssh, state_at_push_end)
        return APIState("RUNNING", False)

    coresys.homeassistant.api.get_api_state.side_effect = stop_app_during_push
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()

    # Started again, the app sends the unchanged message
    coresys.homeassistant.api.get_api_state.side_effect = None
    websession.request.reset_mock()
    force_app_state(install_app_ssh, AppState.STARTED)
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()


async def test_app_discovery_send_while_stopped_pushes_next_send(
    coresys: CoreSys,
    install_app_ssh: App,
    websession: MagicMock,
) -> None:
    """Test the next send is pushed if the app sent while it was not started.

    The request of an app can reach Supervisor after Supervisor saw its container stop.
    """
    coresys.homeassistant.api._ensure_access_token = AsyncMock()  # pylint: disable=protected-access
    websession.request.return_value = MockResponse()
    force_app_state(install_app_ssh, AppState.STOPPED)
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()

    # Started now, the app sends the unchanged message
    force_app_state(install_app_ssh, AppState.STARTED)
    websession.request.reset_mock()
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()


async def test_app_restarted_during_discovery_save_pushes_next_send(
    coresys: CoreSys,
    install_app_ssh: App,
    websession: MagicMock,
) -> None:
    """Test the next send is pushed if the app restarted during a send's save.

    The push of that earlier send does not count for the new start.
    """
    coresys.homeassistant.api._ensure_access_token = AsyncMock()  # pylint: disable=protected-access
    websession.request.return_value = MockResponse()
    force_app_state(install_app_ssh, AppState.STARTED)

    async def restart_app_during_save() -> None:
        force_app_state(install_app_ssh, AppState.STOPPED)
        force_app_state(install_app_ssh, AppState.STARTED)

    with patch.object(
        coresys.discovery, "save_data", side_effect=restart_app_during_save
    ):
        await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()

    # The restarted app sends the unchanged message
    websession.request.reset_mock()
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()


@pytest.mark.parametrize(
    ("core_state", "startup_pushes"),
    [
        pytest.param(None, 0, id="core-down"),
        pytest.param(APIState("RUNNING", False), 2, id="core-running"),
    ],
)
async def test_app_discovery_sent_in_startup_pushed_when_startup_ends(
    coresys: CoreSys,
    install_app_ssh: App,
    install_app_example: App,
    websession: MagicMock,
    core_state: APIState | None,
    startup_pushes: int,
) -> None:
    """Test all messages of an app are pushed once it leaves startup.

    A push during startup was dropped or came before the app was ready.
    """
    coresys.homeassistant.api._ensure_access_token = AsyncMock()  # pylint: disable=protected-access
    websession.request.return_value = MockResponse()
    force_app_state(install_app_ssh, AppState.STARTED)
    force_app_state(install_app_example, AppState.STARTED)
    known = await coresys.discovery.send(install_app_ssh, "known", {})
    await coresys.discovery.send(install_app_example, "other", {})
    await coresys.block_till_done()

    # The app restarts and sends a known and a new message during startup
    coresys.homeassistant.api.get_api_state.return_value = core_state
    websession.request.reset_mock()
    force_app_state(install_app_ssh, AppState.STOPPED)
    force_app_state(install_app_ssh, AppState.STARTUP)
    await coresys.discovery.send(install_app_ssh, "known", {})
    new = await coresys.discovery.send(install_app_ssh, "new", {})
    await coresys.block_till_done()

    # Home Assistant got both pushes, or none while it was down
    assert websession.request.call_count == startup_pushes

    # Startup ends while Home Assistant is running
    coresys.homeassistant.api.get_api_state.return_value = APIState("RUNNING", False)
    websession.request.reset_mock()
    force_app_state(install_app_ssh, AppState.STARTED)
    await coresys.block_till_done()

    # Both messages of the app are pushed, the message of the other app is not
    assert websession.request.call_count == 2
    assert {str(push.args[1]) for push in websession.request.call_args_list} == {
        f"http://172.30.32.1/api/hassio_push/discovery/{known.uuid}",
        f"http://172.30.32.1/api/hassio_push/discovery/{new.uuid}",
    }

    # Home Assistant got both after startup ended, so these sends are not pushed
    websession.request.reset_mock()
    await coresys.discovery.send(install_app_ssh, "known", {})
    await coresys.discovery.send(install_app_ssh, "new", {})
    await coresys.block_till_done()
    websession.request.assert_not_called()


@pytest.mark.parametrize(
    "container_state",
    [
        pytest.param(ContainerState.HEALTHY, id="healthcheck-passes"),
        pytest.param(ContainerState.UNHEALTHY, id="healthcheck-fails"),
    ],
)
async def test_app_healthcheck_during_discovery_push_pushes_next_send(
    coresys: CoreSys,
    install_app_ssh: App,
    websession: MagicMock,
    container_state: ContainerState,
) -> None:
    """Test the next send is pushed if the healthcheck ends during a push from startup.

    The push from startup reached Home Assistant before the app was ready.
    The push at the end of startup fails, so the next send is pushed.
    """
    coresys.homeassistant.api._ensure_access_token = AsyncMock()  # pylint: disable=protected-access
    force_app_state(install_app_ssh, AppState.STARTUP)
    responses = iter([MockResponse(), MockResponse(status=503)])

    def healthcheck_ends_during_push(*_args: Any, **_kwargs: Any) -> MockResponse:
        install_app_ssh._update_state(container_state=container_state)  # pylint: disable=protected-access
        return next(responses)

    websession.request.side_effect = healthcheck_ends_during_push
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()

    # One push from startup, and one more when startup ends, whatever the result
    assert websession.request.call_count == 2

    # Home Assistant has no valid push for this start, so the next send is pushed
    websession.request.side_effect = None
    websession.request.return_value = MockResponse()
    websession.request.reset_mock()
    await coresys.discovery.send(install_app_ssh, "test", {})
    await coresys.block_till_done()
    websession.request.assert_called_once()


async def test_app_failed_logs_exit_code(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test FAILED transition logs exit code with appropriate severity."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    with patch.object(App, "watchdog_container"):
        # Exit 143 (SIGTERM default disposition): warning nudging author
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=143,
        )
        assert install_app_ssh.state == AppState.ERROR
        warnings = [
            r for r in caplog.records if r.levelno == logging.WARNING and r.message
        ]
        assert any("did not handle SIGTERM" in r.message for r in warnings)

        # Any other non-zero exit: error
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("exit code 1" in r.message for r in errors)

        # No exit code available: stay silent
        caplog.clear()
        await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.FAILED)
        assert not any(
            "exit code" in r.message or "SIGTERM" in r.message for r in caplog.records
        )


async def test_app_watchdog(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test app watchdog works correctly."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    # Watchdog does ``await (await self.start())`` because App.start returns
    # an asyncio.Task. The mock must mirror that shape.
    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)) as start,
        patch.object(DockerApp, "stop") as stop,
        patch.object(DockerApp, "current_state") as current_state,
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
    ):
        # Restart if it becomes unhealthy, without marking it stopped by the user
        current_state.side_effect = [ContainerState.UNHEALTHY, ContainerState.RUNNING]
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.UNHEALTHY
        )
        stop.assert_called_once_with()
        start.assert_called_once()
        sleep.assert_not_awaited()
        assert install_app_ssh._manual_stop is False  # pylint: disable=protected-access

        stop.reset_mock()
        start.reset_mock()

        # Rebuild if it failed
        current_state.side_effect = [ContainerState.FAILED, ContainerState.RUNNING]
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )
        stop.assert_called_once_with()
        start.assert_called_once()
        sleep.assert_not_awaited()

        start.reset_mock()
        current_state.side_effect = None

        # Do not process event if container state has changed since fired
        current_state.return_value = ContainerState.HEALTHY
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )
        start.assert_not_called()

        # Do not restart while the healthcheck is still starting
        current_state.return_value = ContainerState.STARTING
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STARTING
        )
        start.assert_not_called()

        # Other apps ignored
        current_state.return_value = ContainerState.UNHEALTHY
        await _fire_test_event(
            coresys, "app_local_non_installed", ContainerState.UNHEALTHY
        )
        start.assert_not_called()


async def test_watchdog_port_conflict_does_not_retry(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Watchdog must not retry or capture when start fails with a port conflict."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    with (
        patch.object(
            App, "start", side_effect=AppPortConflict(name=TEST_ADDON_SLUG, port=2222)
        ) as start,
        patch.object(DockerApp, "current_state", return_value=ContainerState.FAILED),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
        patch("supervisor.apps.app.async_capture_exception") as capture_exception,
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

        start.assert_called_once()
        sleep.assert_not_awaited()
        capture_exception.assert_not_called()
        assert f"Watchdog cannot restart app {install_app_ssh.name}" in caplog.text
        assert coresys.resolution.issues == []
        assert coresys.resolution.suggestions == []


async def test_watchdog_retries_socket_error(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test the watchdog retries a start that failed to listen on the socket."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(
            App,
            "start",
            side_effect=[AppSocketListenError(app=TEST_ADDON_SLUG), done_task],
        ) as start,
        patch.object(
            DockerApp,
            "current_state",
            side_effect=[
                ContainerState.FAILED,
                ContainerState.UNKNOWN,
                ContainerState.UNKNOWN,
                ContainerState.RUNNING,
            ],
        ),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert start.await_count == 2
    assert sleep.await_args_list == [call(WATCHDOG_RETRY_SECONDS)]


@pytest.mark.parametrize(
    (
        "start_errors",
        "active_jobs",
        "container_states",
        "expected_sleeps",
        "expected_starts",
        "expected_captures",
    ),
    [
        pytest.param(
            [],
            [MagicMock(), None],
            [ContainerState.FAILED, ContainerState.FAILED, ContainerState.RUNNING],
            [call(WATCHDOG_RETRY_SECONDS)],
            1,
            0,
            id="before_first_attempt",
        ),
        pytest.param(
            [AppsError("fail")],
            [None, MagicMock(), None],
            [
                ContainerState.FAILED,
                ContainerState.UNKNOWN,
                ContainerState.UNKNOWN,
                ContainerState.UNKNOWN,
                ContainerState.RUNNING,
            ],
            [call(WATCHDOG_RETRY_SECONDS), call(WATCHDOG_RETRY_SECONDS)],
            2,
            1,
            id="after_failed_attempt",
        ),
    ],
)
async def test_watchdog_waits_for_app_job(
    coresys: CoreSys,
    install_app_ssh: App,
    start_errors: list[Exception],
    active_jobs: list[MagicMock | None],
    container_states: list[ContainerState],
    expected_sleeps: list[Any],
    expected_starts: int,
    expected_captures: int,
) -> None:
    """Test the watchdog makes no attempt while another app job is running."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", side_effect=[*start_errors, done_task]) as start,
        patch.object(
            App,
            "active_job",
            new=PropertyMock(side_effect=active_jobs),
        ) as active_job,
        patch.object(
            DockerApp,
            "current_state",
            side_effect=container_states,
        ),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
        patch("supervisor.apps.app.async_capture_exception") as capture_exception,
    ):
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert active_job.call_count == len(active_jobs)
    assert start.await_count == expected_starts
    assert sleep.await_args_list == expected_sleeps
    assert capture_exception.await_count == expected_captures


@pytest.mark.parametrize(
    (
        "error",
        "expected_starts",
        "expected_sleeps",
        "message",
        "expected_suggestions",
    ),
    [
        pytest.param(
            AppConfigurationDeviceMissingError,
            WATCHDOG_MAX_ATTEMPTS,
            _ALL_BACKOFF_SLEEPS,
            f"device still missing after {WATCHDOG_MAX_ATTEMPTS} attempts",
            [_WATCHDOG_START_SUGGESTION],
            id="device_missing",
        ),
        pytest.param(
            AppConfigurationInvalidError,
            1,
            [],
            "until its options are fixed",
            [],
            id="invalid_options",
        ),
    ],
)
async def test_watchdog_configuration_error(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    error: type[AppConfigurationInvalidError],
    expected_starts: int,
    expected_sleeps: list[Any],
    message: str,
    expected_suggestions: list[Suggestion],
) -> None:
    """Test the watchdog only retries invalid options for a missing device."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    with (
        patch.object(
            App,
            "start",
            side_effect=error(app=TEST_ADDON_SLUG, validation_error="invalid"),
        ) as start,
        patch.object(DockerApp, "current_state", return_value=ContainerState.FAILED),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
        patch("supervisor.apps.app.async_capture_exception") as capture_exception,
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert start.call_count == expected_starts
    assert sleep.await_args_list == expected_sleeps
    # Neither an explicit capture nor a critical log, both reach Sentry
    capture_exception.assert_not_called()
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]
    assert message in caplog.text
    assert coresys.resolution.issues == [install_app_ssh.watchdog_restart_failed_issue]
    assert coresys.resolution.suggestions == expected_suggestions


@pytest.mark.parametrize(
    (
        "error",
        "initial_issue",
        "initial_suggestions",
        "expected_issues",
        "expected_suggestions",
    ),
    [
        pytest.param(
            AppConfigurationInvalidError,
            _WATCHDOG_FAILED_ISSUE,
            [SuggestionType.EXECUTE_START],
            [_WATCHDOG_FAILED_ISSUE],
            [],
            id="invalid_options_clears_stale_start",
        ),
        pytest.param(
            AppConfigurationDeviceMissingError,
            _WATCHDOG_FAILED_ISSUE,
            [],
            [_WATCHDOG_FAILED_ISSUE],
            [_WATCHDOG_START_SUGGESTION],
            id="device_missing_restores_start",
        ),
        pytest.param(
            AppConfigurationInvalidError,
            BOOT_FAIL_ISSUE,
            [SuggestionType.EXECUTE_START],
            [BOOT_FAIL_ISSUE, _WATCHDOG_FAILED_ISSUE],
            [_WATCHDOG_START_SUGGESTION],
            id="invalid_options_preserves_boot_fail_start",
        ),
    ],
)
async def test_watchdog_configuration_error_existing_issue_suggestions(
    coresys: CoreSys,
    install_app_ssh: App,
    error: type[AppConfigurationInvalidError],
    initial_issue: Issue,
    initial_suggestions: list[SuggestionType],
    expected_issues: list[Issue],
    expected_suggestions: list[Suggestion],
) -> None:
    """Test configuration error updates or preserves shared execute_start suggestions."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access
    coresys.resolution.add_issue(initial_issue, suggestions=initial_suggestions)

    with (
        patch.object(
            App,
            "start",
            side_effect=error(app=TEST_ADDON_SLUG, validation_error="invalid"),
        ),
        patch.object(DockerApp, "current_state", return_value=ContainerState.FAILED),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert coresys.resolution.issues == expected_issues
    assert coresys.resolution.suggestions == expected_suggestions


@pytest.mark.parametrize(
    ("value", "error"),
    [
        pytest.param(
            "/dev/missing", AppConfigurationDeviceMissingError, id="device_missing"
        ),
        pytest.param(1, AppConfigurationInvalidError, id="invalid_options"),
    ],
)
async def test_write_options_error(
    coresys: CoreSys,
    install_app_ssh: App,
    value: str | int,
    error: type[AppConfigurationInvalidError],
) -> None:
    """Test write options tells a missing device apart from other invalid options."""
    schema = AppOptions(
        coresys, {"device": "device"}, install_app_ssh.name, TEST_ADDON_SLUG
    )
    with (
        patch.object(App, "schema", new=PropertyMock(return_value=schema)),
        patch.object(App, "options", new=PropertyMock(return_value={"device": value})),
        pytest.raises(AppConfigurationInvalidError) as exc_info,
    ):
        await install_app_ssh.write_options()

    assert type(exc_info.value) is error


def _no_user_action(app: App) -> None:
    """Leave the app alone."""


def _stop_app(app: App) -> None:
    """Mark the app as stopped by the user."""
    app._manual_stop = True  # pylint: disable=protected-access


def _disable_watchdog(app: App) -> None:
    """Turn off the app's watchdog."""
    app.watchdog = False


def _uninstall_app(app: App) -> None:
    """Remove the app as uninstall does."""
    app.sys_apps.local.pop(app.slug)
    app.sys_apps.data.system.pop(app.slug)
    app.sys_apps.data.user.pop(app.slug)


@pytest.mark.parametrize(
    (
        "container_states",
        "user_action_during_start",
        "user_action_during_sleep",
        "expected_starts",
        "expected_sleeps",
        "gave_up",
        "expected_resolution",
    ),
    [
        pytest.param(
            [
                ContainerState.FAILED,
                *[ContainerState.UNKNOWN] * (WATCHDOG_MAX_ATTEMPTS * 2),
            ],
            _no_user_action,
            _no_user_action,
            WATCHDOG_MAX_ATTEMPTS,
            _ALL_BACKOFF_SLEEPS,
            True,
            (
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
            ),
            id="container_removed",
        ),
        pytest.param(
            [
                ContainerState.FAILED,
                *[ContainerState.STOPPED] * (WATCHDOG_MAX_ATTEMPTS * 2),
            ],
            _no_user_action,
            _no_user_action,
            WATCHDOG_MAX_ATTEMPTS,
            _ALL_BACKOFF_SLEEPS,
            True,
            (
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
            ),
            id="container_created_not_started",
        ),
        pytest.param(
            [ContainerState.FAILED, *[ContainerState.UNKNOWN] * 3],
            _stop_app,
            _no_user_action,
            2,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="manual_stop",
        ),
        pytest.param(
            [ContainerState.FAILED, *[ContainerState.UNKNOWN] * 3],
            _disable_watchdog,
            _no_user_action,
            2,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="watchdog_disabled",
        ),
        pytest.param(
            [ContainerState.FAILED, *[ContainerState.UNKNOWN] * 3],
            _uninstall_app,
            _no_user_action,
            2,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="uninstall",
        ),
        pytest.param(
            [ContainerState.FAILED, ContainerState.RUNNING],
            _no_user_action,
            _no_user_action,
            1,
            [],
            False,
            ([], []),
            id="started_during_attempt",
        ),
        pytest.param(
            [ContainerState.FAILED, ContainerState.UNKNOWN, ContainerState.UNKNOWN],
            _no_user_action,
            _stop_app,
            1,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="manual_stop_during_backoff",
        ),
        pytest.param(
            [ContainerState.FAILED, ContainerState.UNKNOWN, ContainerState.UNKNOWN],
            _no_user_action,
            _disable_watchdog,
            1,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="watchdog_disabled_during_backoff",
        ),
        pytest.param(
            [ContainerState.FAILED, ContainerState.UNKNOWN, ContainerState.UNKNOWN],
            _no_user_action,
            _uninstall_app,
            1,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="uninstall_during_backoff",
        ),
        pytest.param(
            [ContainerState.FAILED, ContainerState.UNKNOWN, ContainerState.RUNNING],
            _no_user_action,
            _no_user_action,
            1,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="started_during_backoff",
        ),
    ],
)
async def test_watchdog_retries_after_failed_container_removed(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    container_states: list[ContainerState],
    user_action_during_start: Callable[[App], None],
    user_action_during_sleep: Callable[[App], None],
    expected_starts: int,
    expected_sleeps: list[Any],
    gave_up: bool,
    expected_resolution: tuple[list[Issue], list[Suggestion]],
) -> None:
    """Watchdog keeps retrying a failed app after removing its container."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    actions_during_start = iter(
        [
            _no_user_action,
            user_action_during_start,
            *[_no_user_action] * WATCHDOG_MAX_ATTEMPTS,
        ]
    )
    actions_during_sleep = iter(
        [user_action_during_sleep, *[_no_user_action] * WATCHDOG_MAX_ATTEMPTS]
    )

    def fail_start() -> None:
        next(actions_during_start)(install_app_ssh)
        raise AppsError("fail")

    async def fake_sleep(_delay: float) -> None:
        next(actions_during_sleep)(install_app_ssh)

    with (
        patch.object(App, "start", side_effect=fail_start) as start,
        patch.object(DockerApp, "current_state", side_effect=container_states),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep", side_effect=fake_sleep) as sleep,
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

        assert start.call_count == expected_starts
        assert sleep.await_args_list == expected_sleeps
        assert (
            f"failed all {WATCHDOG_MAX_ATTEMPTS} attempts" in caplog.text
        ) is gave_up
        assert (
            coresys.resolution.issues,
            coresys.resolution.suggestions,
        ) == expected_resolution


async def test_watchdog_retries_unhealthy(
    coresys: CoreSys, install_app_ssh: App, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the watchdog retries an unhealthy app in a single restart loop."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    # Stopping the running container fires its own event like docker would
    state = ContainerState.UNHEALTHY

    async def mock_stop(*args, **kwargs) -> None:
        nonlocal state
        state = ContainerState.STOPPED
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )

    with (
        patch.object(App, "start", side_effect=AppsError("fail")) as start,
        patch.object(DockerApp, "current_state", side_effect=lambda: state),
        patch.object(DockerApp, "stop", new=mock_stop),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.UNHEALTHY
        )

    assert start.call_count == WATCHDOG_MAX_ATTEMPTS
    assert sleep.await_args_list == _ALL_BACKOFF_SLEEPS
    assert install_app_ssh._manual_stop is False  # pylint: disable=protected-access
    assert f"failed all {WATCHDOG_MAX_ATTEMPTS} attempts" in caplog.text
    assert coresys.resolution.issues == [install_app_ssh.watchdog_restart_failed_issue]
    assert coresys.resolution.suggestions == [
        Suggestion(
            SuggestionType.EXECUTE_START,
            ContextType.ADDON,
            reference=install_app_ssh.slug,
        )
    ]


@pytest.mark.parametrize(
    (
        "trigger_state",
        "exit_code",
        "container_states",
        "expected_starts",
        "expected_sleeps",
        "gave_up",
        "expected_resolution",
    ),
    [
        pytest.param(
            ContainerState.FAILED,
            1,
            [
                ContainerState.FAILED,
                ContainerState.FAILED,
                ContainerState.FAILED,
                ContainerState.RUNNING,
            ],
            2,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="failed_recovers",
        ),
        pytest.param(
            ContainerState.UNHEALTHY,
            None,
            [
                ContainerState.UNHEALTHY,
                ContainerState.UNHEALTHY,
                ContainerState.UNHEALTHY,
                ContainerState.HEALTHY,
            ],
            2,
            [call(WATCHDOG_RETRY_SECONDS)],
            False,
            ([], []),
            id="unhealthy_recovers",
        ),
        pytest.param(
            ContainerState.FAILED,
            1,
            [ContainerState.FAILED] * (WATCHDOG_MAX_ATTEMPTS * 2),
            WATCHDOG_MAX_ATTEMPTS,
            _ALL_BACKOFF_SLEEPS,
            True,
            (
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
            ),
            id="failed_exhausts",
        ),
        pytest.param(
            ContainerState.UNHEALTHY,
            None,
            [ContainerState.UNHEALTHY] * (WATCHDOG_MAX_ATTEMPTS * 2),
            WATCHDOG_MAX_ATTEMPTS,
            _ALL_BACKOFF_SLEEPS,
            True,
            (
                [
                    Issue(
                        IssueType.WATCHDOG_RESTART_FAILED,
                        ContextType.ADDON,
                        reference=TEST_ADDON_SLUG,
                    )
                ],
                [],
            ),
            id="unhealthy_exhausts",
        ),
    ],
)
async def test_watchdog_restarts_again_if_not_running(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    trigger_state: ContainerState,
    exit_code: int | None,
    container_states: list[ContainerState],
    expected_starts: int,
    expected_sleeps: list[Any],
    gave_up: bool,
    expected_resolution: tuple[list[Issue], list[Suggestion]],
) -> None:
    """Test the watchdog backs off and retries if the app is down after a start."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)) as start,
        patch.object(DockerApp, "current_state", side_effect=container_states),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
        patch("supervisor.apps.app.async_capture_exception") as capture_exception,
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            trigger_state,
            exit_code=exit_code,
        )

    assert start.await_count == expected_starts
    assert sleep.await_args_list == expected_sleeps
    assert (
        f"still {trigger_state} after {WATCHDOG_MAX_ATTEMPTS} attempts" in caplog.text
    ) is gave_up
    # App startup/healthcheck failures are not Supervisor errors
    capture_exception.assert_not_called()
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]

    assert (
        coresys.resolution.issues,
        coresys.resolution.suggestions,
    ) == expected_resolution


async def test_watchdog_unhealthy_clears_stale_start_suggestion(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test giving up on unhealthy dismisses any existing execute_start suggestion."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)),
        patch.object(
            DockerApp,
            "current_state",
            return_value=ContainerState.UNHEALTHY,
        ),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
    ):
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.UNHEALTHY
        )

    assert coresys.resolution.issues == [install_app_ssh.watchdog_restart_failed_issue]
    assert coresys.resolution.suggestions == []


@pytest.mark.parametrize(
    (
        "trigger_state",
        "exit_code",
        "final_check",
        "rate_limit_logged",
        "expected_issues",
        "expected_suggestions",
    ),
    [
        pytest.param(
            ContainerState.FAILED,
            1,
            ContainerState.FAILED,
            True,
            [_WATCHDOG_FAILED_ISSUE],
            [_WATCHDOG_START_SUGGESTION],
            id="failed",
        ),
        pytest.param(
            ContainerState.UNHEALTHY,
            None,
            ContainerState.UNHEALTHY,
            True,
            [_WATCHDOG_FAILED_ISSUE],
            [],
            id="unhealthy",
        ),
        pytest.param(
            ContainerState.FAILED,
            1,
            DockerError("inspect failed"),
            True,
            [_WATCHDOG_FAILED_ISSUE],
            [_WATCHDOG_START_SUGGESTION],
            id="docker_error_failed",
        ),
        pytest.param(
            ContainerState.UNHEALTHY,
            None,
            DockerError("inspect failed"),
            True,
            [_WATCHDOG_FAILED_ISSUE],
            [],
            id="docker_error_unhealthy",
        ),
        pytest.param(
            ContainerState.FAILED,
            1,
            ContainerState.RUNNING,
            False,
            [],
            [],
            id="recovered_running",
        ),
        pytest.param(
            ContainerState.FAILED,
            1,
            ContainerState.HEALTHY,
            False,
            [],
            [],
            id="recovered_healthy",
        ),
        pytest.param(
            ContainerState.FAILED,
            1,
            ContainerState.STARTING,
            False,
            [],
            [],
            id="recovered_starting",
        ),
    ],
)
async def test_watchdog_rate_limit(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    trigger_state: ContainerState,
    exit_code: int | None,
    final_check: ContainerState | DockerError,
    rate_limit_logged: bool,
    expected_issues: list[Issue],
    expected_suggestions: list[Suggestion],
) -> None:
    """Test hitting the watchdog rate limit raises or skips the repair issue."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)

    async def mock_start(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        return done_task

    with (
        patch.object(App, "start", new=mock_start),
        patch.object(
            DockerApp,
            "current_state",
            side_effect=[
                *[trigger_state, ContainerState.RUNNING] * WATCHDOG_THROTTLE_MAX_CALLS,
                final_check,
            ],
        ),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
    ):
        for _ in range(WATCHDOG_THROTTLE_MAX_CALLS):
            await _fire_test_event(
                coresys,
                f"app_{TEST_ADDON_SLUG}",
                trigger_state,
                exit_code=exit_code,
            )

        assert coresys.resolution.issues == []

        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            trigger_state,
            exit_code=exit_code,
        )

    assert (
        f"Watchdog rate limit exceeded for app {install_app_ssh.name}" in caplog.text
    ) is rate_limit_logged
    assert coresys.resolution.issues == expected_issues
    assert coresys.resolution.suggestions == expected_suggestions


@pytest.mark.parametrize(
    ("initial_state", "initial_container_state", "container_state", "dismissed"),
    [
        pytest.param(
            AppState.ERROR,
            ContainerState.FAILED,
            ContainerState.RUNNING,
            True,
            id="running",
        ),
        pytest.param(
            AppState.STARTED,
            ContainerState.UNHEALTHY,
            ContainerState.HEALTHY,
            True,
            id="healthy",
        ),
        pytest.param(
            AppState.STARTED,
            ContainerState.UNHEALTHY,
            ContainerState.UNHEALTHY,
            False,
            id="unhealthy",
        ),
        pytest.param(
            AppState.ERROR,
            ContainerState.FAILED,
            ContainerState.STARTING,
            False,
            id="starting",
        ),
    ],
)
async def test_watchdog_restart_failed_issue_dismissed_on_state(
    coresys: CoreSys,
    install_app_ssh: App,
    initial_state: AppState,
    initial_container_state: ContainerState,
    container_state: ContainerState,
    dismissed: bool,
) -> None:
    """Test watchdog failed issue clears when the app is running and healthy."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    force_app_state(install_app_ssh, initial_state)
    install_app_ssh._container_state = initial_container_state  # pylint: disable=protected-access
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", container_state)

    assert (
        install_app_ssh.watchdog_restart_failed_issue not in coresys.resolution.issues
    ) is dismissed


async def test_watchdog_restart_failed_issue_dismissed_on_disable_watchdog(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test disabling the watchdog dismisses the watchdog failed issue."""
    install_app_ssh.watchdog = True
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    install_app_ssh.watchdog = False

    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


async def test_watchdog_final_attempt_error_skips_issue_if_recovered(
    coresys: CoreSys, install_app_ssh: App, caplog: pytest.LogCaptureFixture
) -> None:
    """Test final attempt error skips issue if app recovered during capture."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    states = [
        ContainerState.FAILED,
        *[ContainerState.UNKNOWN] * (WATCHDOG_MAX_ATTEMPTS * 2 - 2),
        ContainerState.RUNNING,
    ]
    with (
        patch.object(App, "start", side_effect=AppsError("fail")),
        patch.object(DockerApp, "current_state", side_effect=states),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]
    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


async def test_watchdog_final_attempt_error_rechecks_pending_event(
    coresys: CoreSys, install_app_ssh: App, caplog: pytest.LogCaptureFixture
) -> None:
    """Test final attempt error re-checks if a crash arrived during state check."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    async def return_state(state: ContainerState) -> ContainerState:
        return state

    async def return_running_with_pending_crash() -> ContainerState:
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )
        return ContainerState.RUNNING

    handlers = iter(
        [
            lambda: return_state(ContainerState.FAILED),
            *[
                lambda: return_state(ContainerState.UNKNOWN)
                for _ in range(WATCHDOG_MAX_ATTEMPTS * 2 - 2)
            ],
            return_running_with_pending_crash,
            lambda: return_state(ContainerState.FAILED),
        ]
    )

    async def mock_current_state() -> ContainerState:
        return await next(handlers)()

    with (
        patch.object(App, "start", side_effect=AppsError("fail")),
        patch.object(DockerApp, "current_state", side_effect=mock_current_state),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert (
        f"still {ContainerState.FAILED} after {WATCHDOG_MAX_ATTEMPTS} attempts"
        in caplog.text
    )
    assert coresys.resolution.issues == [_WATCHDOG_FAILED_ISSUE]
    assert coresys.resolution.suggestions == [_WATCHDOG_START_SUGGESTION]


async def test_watchdog_rate_limit_rechecks_pending_event(
    coresys: CoreSys, install_app_ssh: App, caplog: pytest.LogCaptureFixture
) -> None:
    """Test rate limit re-checks if a crash arrived during state check."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)

    async def mock_start(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        return done_task

    async def return_state(state: ContainerState) -> ContainerState:
        return state

    async def return_running_with_pending_crash() -> ContainerState:
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )
        return ContainerState.RUNNING

    handlers = iter(
        [
            *[
                handler
                for _ in range(WATCHDOG_THROTTLE_MAX_CALLS)
                for handler in (
                    lambda: return_state(ContainerState.FAILED),
                    lambda: return_state(ContainerState.RUNNING),
                )
            ],
            return_running_with_pending_crash,
            lambda: return_state(ContainerState.FAILED),
        ]
    )

    async def mock_current_state() -> ContainerState:
        return await next(handlers)()

    with (
        patch.object(App, "start", new=mock_start),
        patch.object(DockerApp, "current_state", side_effect=mock_current_state),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
    ):
        for _ in range(WATCHDOG_THROTTLE_MAX_CALLS):
            await _fire_test_event(
                coresys,
                f"app_{TEST_ADDON_SLUG}",
                ContainerState.FAILED,
                exit_code=1,
            )

        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert f"Watchdog rate limit exceeded for app {install_app_ssh.name}" in caplog.text
    assert coresys.resolution.issues == [_WATCHDOG_FAILED_ISSUE]
    assert coresys.resolution.suggestions == [_WATCHDOG_START_SUGGESTION]


@pytest.mark.parametrize(
    ("dismiss_watchdog_issue", "expected_issues", "expected_suggestions"),
    [
        pytest.param(True, [], [], id="explicit"),
        pytest.param(
            False,
            [_WATCHDOG_FAILED_ISSUE],
            [_WATCHDOG_START_SUGGESTION],
            id="internal",
        ),
    ],
)
async def test_watchdog_restart_failed_issue_on_stop(
    coresys: CoreSys,
    install_app_ssh: App,
    dismiss_watchdog_issue: bool,
    expected_issues: list[Issue],
    expected_suggestions: list[Suggestion],
) -> None:
    """Test stop dismisses the watchdog failed issue only when explicitly requested."""
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    with patch.object(DockerApp, "stop"):
        await install_app_ssh.stop(dismiss_watchdog_issue=dismiss_watchdog_issue)

    assert coresys.resolution.issues == expected_issues
    assert coresys.resolution.suggestions == expected_suggestions


async def test_watchdog_restart_failed_issue_preserved_on_stop_error(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test explicit stop keeps the watchdog failed issue if Docker stop fails."""
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    with (
        patch.object(DockerApp, "stop", side_effect=DockerError("boom")),
        pytest.raises(AppUnknownError),
    ):
        await install_app_ssh.stop(dismiss_watchdog_issue=True)

    assert coresys.resolution.issues == [install_app_ssh.watchdog_restart_failed_issue]
    assert coresys.resolution.suggestions == [_WATCHDOG_START_SUGGESTION]


async def test_watchdog_restart_failed_issue_preserved_on_restart_failure(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test failed restart preserves the watchdog failed issue."""
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    with (
        patch.object(DockerApp, "stop"),
        patch.object(
            App,
            "start",
            side_effect=AppConfigurationDeviceMissingError(
                app=TEST_ADDON_SLUG, validation_error="missing"
            ),
        ),
        pytest.raises(AppConfigurationDeviceMissingError),
    ):
        await install_app_ssh.restart()

    assert coresys.resolution.issues == [install_app_ssh.watchdog_restart_failed_issue]
    assert coresys.resolution.suggestions == [
        Suggestion(
            SuggestionType.EXECUTE_START,
            ContextType.ADDON,
            reference=install_app_ssh.slug,
        )
    ]


async def test_watchdog_restart_failed_issue_preserved_on_cold_backup(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test cold backup stop preserves the watchdog failed issue."""
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    with (
        patch.object(DockerApp, "is_running", return_value=True),
        patch.object(
            App, "backup_mode", new=PropertyMock(return_value=AppBackupMode.COLD)
        ),
        patch.object(DockerApp, "stop"),
    ):
        assert await install_app_ssh.begin_backup() is True

    assert coresys.resolution.issues == [_WATCHDOG_FAILED_ISSUE]
    assert coresys.resolution.suggestions == [_WATCHDOG_START_SUGGESTION]


@pytest.mark.parametrize(
    "action",
    [
        pytest.param(_stop_app, id="manual_stop"),
        pytest.param(_disable_watchdog, id="watchdog_disabled"),
        pytest.param(_uninstall_app, id="uninstall"),
    ],
)
async def test_watchdog_rate_limit_skips_issue_if_no_longer_wanted(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    action: Callable[[App], None],
) -> None:
    """Test rate limit skips issue if app is stopped/disabled/uninstalled during check."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)

    async def mock_start(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        return done_task

    def check_and_act() -> ContainerState:
        action(install_app_ssh)
        return ContainerState.FAILED

    handlers = iter(
        [
            *[
                handler
                for _ in range(WATCHDOG_THROTTLE_MAX_CALLS)
                for handler in (
                    lambda: ContainerState.FAILED,
                    lambda: ContainerState.RUNNING,
                )
            ],
            check_and_act,
        ]
    )

    async def mock_current_state() -> ContainerState:
        return next(handlers)()

    with (
        patch.object(App, "start", new=mock_start),
        patch.object(DockerApp, "current_state", side_effect=mock_current_state),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
    ):
        for _ in range(WATCHDOG_THROTTLE_MAX_CALLS):
            await _fire_test_event(
                coresys,
                f"app_{TEST_ADDON_SLUG}",
                ContainerState.FAILED,
                exit_code=1,
            )

        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert "Watchdog rate limit exceeded" not in caplog.text
    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


@pytest.mark.parametrize(
    "action",
    [
        pytest.param(_stop_app, id="manual_stop"),
        pytest.param(_disable_watchdog, id="watchdog_disabled"),
        pytest.param(_uninstall_app, id="uninstall"),
    ],
)
async def test_watchdog_final_attempt_error_skips_issue_if_no_longer_wanted(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    action: Callable[[App], None],
) -> None:
    """Test final attempt error skips issue if app stopped/disabled/uninstalled."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    def check_and_act() -> ContainerState:
        action(install_app_ssh)
        return ContainerState.UNKNOWN

    handlers = iter(
        [
            lambda: ContainerState.FAILED,
            *[
                lambda: ContainerState.UNKNOWN
                for _ in range(WATCHDOG_MAX_ATTEMPTS * 2 - 2)
            ],
            check_and_act,
        ]
    )

    async def mock_current_state() -> ContainerState:
        return next(handlers)()

    with (
        patch.object(App, "start", side_effect=AppsError("fail")),
        patch.object(DockerApp, "current_state", side_effect=mock_current_state),
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep"),
        patch("supervisor.apps.app.async_capture_exception"),
    ):
        caplog.clear()
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]
    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_watchdog_restart_failed_issue_dismissed_on_restore_stopped(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test restoring a stopped backup dismisses the watchdog failed issue."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_ssh.path_data.mkdir()
    install_app_ssh.watchdog = True
    await install_app_ssh.load()

    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    tarfile = SecureTarFile(get_fixture_path("backup_local_ssh_stopped.tar.gz"))
    with (
        patch.object(DockerApp, "stop"),
        patch.object(DockerApp, "is_running", return_value=False),
        patch.object(Ingress, "update_hass_panel"),
    ):
        await coresys.apps.restore(TEST_ADDON_SLUG, tarfile)

    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_watchdog_restart_failed_issue_dismissed_on_uninstall(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test uninstalling the app dismisses the watchdog failed issue."""
    coresys.resolution.add_issue(
        install_app_ssh.watchdog_restart_failed_issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )

    with (
        patch.object(DockerApp, "remove"),
        patch.object(App, "uninstall_apparmor"),
        patch.object(App, "unload"),
        patch.object(coresys.apps.data, "uninstall"),
    ):
        await install_app_ssh.uninstall(remove_config=False)

    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


@pytest.mark.parametrize(
    ("checks", "expected_starts", "expected_sleeps"),
    [
        pytest.param(
            [
                (ContainerState.FAILED, ()),
                (ContainerState.RUNNING, (ContainerState.FAILED,)),
                (ContainerState.FAILED, ()),
                (ContainerState.FAILED, ()),
                (ContainerState.RUNNING, ()),
            ],
            2,
            [call(WATCHDOG_RETRY_SECONDS)],
            id="crashed_during_check",
        ),
        pytest.param(
            [
                (ContainerState.FAILED, ()),
                (ContainerState.RUNNING, (ContainerState.STOPPED,)),
                (ContainerState.RUNNING, ()),
            ],
            1,
            [],
            id="stale_event_while_running",
        ),
    ],
)
async def test_watchdog_rechecks_state_on_racing_event(
    coresys: CoreSys,
    install_app_ssh: App,
    checks: list[tuple[ContainerState, tuple[ContainerState, ...]]],
    expected_starts: int,
    expected_sleeps: list[Any],
) -> None:
    """Test the watchdog re-checks state when an event arrives during current_state."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True
    install_app_ssh._manual_stop = False  # pylint: disable=protected-access

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    check_iter = iter(checks)

    async def mock_current_state() -> ContainerState:
        state, racing_events = next(check_iter)
        for racing_state in racing_events:
            await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", racing_state)
        return state

    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)) as start,
        patch.object(
            DockerApp, "current_state", side_effect=mock_current_state
        ) as current_state,
        patch.object(DockerApp, "stop"),
        patch("supervisor.apps.app.asyncio.sleep") as sleep,
    ):
        await _fire_test_event(
            coresys,
            f"app_{TEST_ADDON_SLUG}",
            ContainerState.FAILED,
            exit_code=1,
        )

    assert current_state.await_count == len(checks)
    assert start.await_count == expected_starts
    assert sleep.await_args_list == expected_sleeps


async def test_watchdog_on_stop(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test app watchdog restarts app on stop if not manual."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    install_app_ssh.watchdog = True

    # Watchdog does ``await (await self.start())`` because App.start
    # returns an asyncio.Task; the mock must mirror that shape.
    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)) as start,
        patch.object(
            DockerApp,
            "current_state",
            return_value=ContainerState.STOPPED,
        ) as current_state,
        patch.object(DockerApp, "stop"),
    ):
        # Do not restart when app stopped by user
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        await install_app_ssh.stop()
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )
        start.assert_not_called()

        # Do restart app if it stops and user didn't do it
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        current_state.side_effect = [ContainerState.STOPPED, ContainerState.RUNNING]
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )
        start.assert_called_once()


@pytest.mark.parametrize(
    "stop",
    [
        pytest.param(App.stop, id="app"),
        pytest.param(lambda app: app.instance.stop(), id="container"),
    ],
)
@pytest.mark.parametrize(
    ("event_state", "expected_state"),
    [
        pytest.param(ContainerState.STOPPED, AppState.STOPPED, id="stopped"),
        pytest.param(ContainerState.FAILED, AppState.ERROR, id="failed"),
    ],
)
async def test_stop_stopping_until_container_stops(
    coresys: CoreSys,
    install_app_ssh: App,
    stop: Callable[[App], Awaitable[None]],
    event_state: ContainerState,
    expected_state: AppState,
) -> None:
    """Test app is stopping during the stop request until docker reports it stopped."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()
    force_app_state(install_app_ssh, AppState.STARTED)
    state_during_stop: list[AppState] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        state_during_stop.append(install_app_ssh.state)
        # Health checks while shutting down do not end stopping
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.UNHEALTHY
        )
        state_during_stop.append(install_app_ssh.state)

    with (
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        patch.object(App, "watchdog_container"),
    ):
        await stop(install_app_ssh)
        assert state_during_stop == [AppState.STOPPING, AppState.STOPPING]

        # Docker can answer the stop request before its die event arrives
        assert install_app_ssh.state == AppState.STOPPING
        await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", event_state)
        assert install_app_ssh.state == expected_state

        # Next start is not mistaken for stopping
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING
        )
        assert install_app_ssh.state == AppState.STARTED


async def test_stop_container_stopped_during_stop_request(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test docker reporting the container stopped ends stopping right away."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()
    force_app_state(install_app_ssh, AppState.STARTED)
    state_during_stop: list[AppState] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )
        state_during_stop.append(install_app_ssh.state)

    with (
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        patch.object(App, "watchdog_container"),
    ):
        await install_app_ssh.stop()

    assert state_during_stop == [AppState.STOPPED]
    assert install_app_ssh.state == AppState.STOPPED


async def test_stop_not_stopping_when_not_running(install_app_ssh: App) -> None:
    """Test stopping an app which is not running does not enter stopping."""
    force_app_state(install_app_ssh, AppState.STOPPED)
    state_during_stop: list[AppState] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        state_during_stop.append(install_app_ssh.state)

    with patch.object(DockerInterface, "stop", side_effect=mock_stop):
        await install_app_ssh.stop()

    assert state_during_stop == [AppState.STOPPED]
    assert install_app_ssh.state == AppState.STOPPED


@pytest.mark.parametrize(
    ("stop", "error"),
    [
        pytest.param(App.stop, AppUnknownError, id="app"),
        pytest.param(lambda app: app.instance.stop(), DockerError, id="container"),
    ],
)
@pytest.mark.parametrize(
    "running_state",
    [
        pytest.param(AppState.STARTED, id="started"),
        pytest.param(AppState.STARTUP, id="startup"),
    ],
)
async def test_stop_failed_error(
    install_app_ssh: App,
    stop: Callable[[App], Awaitable[None]],
    error: type[Exception],
    running_state: AppState,
) -> None:
    """Test a failed stop request leaves stopping for error."""
    force_app_state(install_app_ssh, running_state)
    state_during_stop: list[AppState] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        state_during_stop.append(install_app_ssh.state)
        raise DockerError

    with (
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        pytest.raises(error),
    ):
        await stop(install_app_ssh)

    assert state_during_stop == [AppState.STOPPING]
    assert install_app_ssh.state == AppState.ERROR


@pytest.mark.parametrize(
    "running_state",
    [
        pytest.param(AppState.STARTED, id="started"),
        pytest.param(AppState.STARTUP, id="startup"),
    ],
)
async def test_stopping_raw_state(
    coresys: CoreSys, install_app_ssh: App, running_state: AppState
) -> None:
    """Test raw state follows the container while the app is stopping."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()
    force_app_state(install_app_ssh, running_state)
    states_during_stop: list[tuple[AppState, AppState]] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        states_during_stop.append((install_app_ssh.state, install_app_ssh.raw_state))
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY
        )
        states_during_stop.append((install_app_ssh.state, install_app_ssh.raw_state))

    with (
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        patch.object(App, "watchdog_container"),
    ):
        await install_app_ssh.stop()
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )

    assert states_during_stop == [
        (AppState.STOPPING, running_state),
        (AppState.STOPPING, AppState.STARTED),
    ]
    assert install_app_ssh.state == AppState.STOPPED
    assert install_app_ssh.raw_state == AppState.STOPPED


@pytest.mark.parametrize(
    ("websocket_v2_enabled", "expected_sent"),
    [
        pytest.param(False, [[], [AppState.STARTED], [AppState.STOPPED]], id="v1"),
        pytest.param(True, [[AppState.STOPPING], [], [AppState.STOPPED]], id="v2"),
    ],
)
async def test_stopping_state_event_compatibility(
    coresys: CoreSys,
    install_app_ssh: App,
    ha_ws_client: AsyncMock,
    websocket_v2_enabled: bool,
    expected_sent: list[list[AppState]],
) -> None:
    """Test Home Assistant only gets the stopping state with WS v2 enabled."""
    install_app_ssh.sys_config.set_feature_flag(
        FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, websocket_v2_enabled
    )
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()
    force_app_state(install_app_ssh, AppState.STARTUP)
    sent: list[list[AppState]] = []
    last_state = AppState.STARTUP

    async def collect_sent() -> None:
        nonlocal last_state
        await asyncio.sleep(0)
        # V2 events also carry operation changes, only state changes matter here
        states: list[AppState] = []
        for call_ in ha_ws_client.async_send_command.call_args_list:
            data = call_.args[0].get("data", {})
            if data.get("event") in ("addon", "app") and data["state"] != last_state:
                last_state = data["state"]
                states.append(last_state)
        sent.append(states)
        ha_ws_client.async_send_command.reset_mock()

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        await collect_sent()
        # Health check passing while stopping still completes startup for v1
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.HEALTHY
        )
        await collect_sent()

    await asyncio.sleep(0)
    ha_ws_client.async_send_command.reset_mock()
    with (
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        patch.object(App, "watchdog_container"),
    ):
        await install_app_ssh.stop()
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )
        await collect_sent()

    assert sent == expected_sent


@pytest.mark.usefixtures("mock_amd64_arch_supported", "test_repository")
async def test_listener_attached_on_install(coresys: CoreSys):
    """Test events listener attached on app install."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.docker.containers.get.side_effect = aiodocker.DockerError(
        500, {"message": "fail"}
    )
    with (
        patch("pathlib.Path.is_dir", return_value=True),
        patch(
            "supervisor.apps.app.App.need_build",
            new=PropertyMock(return_value=False),
        ),
        patch(
            "supervisor.apps.model.AppModel.with_ingress",
            new=PropertyMock(return_value=False),
        ),
    ):
        await coresys.apps.install(TEST_ADDON_SLUG)

    # Normally this would be defaulted to False on start of the app but test skips that
    coresys.apps.get_local_only(TEST_ADDON_SLUG).watchdog = False

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
    assert coresys.apps.get(TEST_ADDON_SLUG).state == AppState.STARTED


@pytest.mark.parametrize(
    ("boot_timedelta", "restart_count"), [(timedelta(), 1), (timedelta(days=1), 0)]
)
@pytest.mark.usefixtures("test_repository")
async def test_watchdog_during_attach(
    coresys: CoreSys,
    boot_timedelta: timedelta,
    restart_count: int,
):
    """Test host reboot treated as manual stop but not supervisor restart."""
    store = coresys.apps.store[TEST_ADDON_SLUG]
    await coresys.apps.data.install(store)

    # Watchdog does ``await (await self.start())`` because App.start
    # returns an asyncio.Task; the mock must mirror that shape.
    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)) as start,
        patch.object(HwHelper, "last_boot", return_value=utcnow()),
        patch.object(DockerApp, "attach"),
        patch.object(DockerApp, "stop"),
        patch.object(
            DockerApp,
            "current_state",
            return_value=ContainerState.STOPPED,
        ) as current_state,
    ):
        coresys.config.last_boot = (
            await coresys.hardware.helper.last_boot() + boot_timedelta
        )
        app = App(coresys, store.slug)
        coresys.apps.local[app.slug] = app
        app.watchdog = True

        await app.load()
        current_state.side_effect = [ContainerState.STOPPED, ContainerState.RUNNING]
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )

        assert start.call_count == restart_count


@pytest.mark.parametrize(
    ("boot_timedelta", "boot_id", "restart_count"),
    [
        pytest.param(timedelta(seconds=3), "a", 1, id="clock_stepped_since_boot"),
        pytest.param(timedelta(), "b", 0, id="host_reboot_same_btime"),
    ],
)
@pytest.mark.usefixtures("test_repository")
async def test_watchdog_during_attach_boot_id(
    coresys: CoreSys,
    boot_timedelta: timedelta,
    boot_id: str,
    restart_count: int,
):
    """Test the boot ID, not the boot time, decides if the host rebooted."""
    store = coresys.apps.store[TEST_ADDON_SLUG]
    await coresys.apps.data.install(store)

    done_task = asyncio.get_running_loop().create_future()
    done_task.set_result(None)
    with (
        patch.object(App, "start", AsyncMock(return_value=done_task)) as start,
        patch.object(HwHelper, "last_boot", return_value=utcnow()),
        patch.object(HwHelper, "boot_id", return_value=boot_id),
        patch.object(DockerApp, "attach"),
        patch.object(DockerApp, "stop"),
        patch.object(
            DockerApp,
            "current_state",
            return_value=ContainerState.STOPPED,
        ) as current_state,
    ):
        coresys.config.last_boot = (
            await coresys.hardware.helper.last_boot() + boot_timedelta
        )
        coresys.config.last_boot_id = "a"
        app = App(coresys, store.slug)
        coresys.apps.local[app.slug] = app
        app.watchdog = True

        await app.load()
        current_state.side_effect = [ContainerState.STOPPED, ContainerState.RUNNING]
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )

        assert start.call_count == restart_count


@pytest.mark.usefixtures("install_app_ssh")
async def test_install_update_fails_if_out_of_date(coresys: CoreSys):
    """Test install or update of app fails when supervisor or plugin is out of date."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with patch.object(
        type(coresys.supervisor), "need_update", new=PropertyMock(return_value=True)
    ):
        with pytest.raises(AppsJobError):
            await coresys.apps.install(TEST_ADDON_SLUG)
        with pytest.raises(AppsJobError):
            await coresys.apps.update(TEST_ADDON_SLUG)

    with (
        patch.object(
            type(coresys.plugins.audio),
            "need_update",
            new=PropertyMock(return_value=True),
        ),
        patch.object(
            type(coresys.plugins.audio), "update", side_effect=AudioUpdateError
        ),
    ):
        with pytest.raises(AppsJobError):
            await coresys.apps.install(TEST_ADDON_SLUG)
        with pytest.raises(AppsJobError):
            await coresys.apps.update(TEST_ADDON_SLUG)


async def test_listeners_removed_on_uninstall(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test app listeners are removed on uninstall."""
    with patch.object(DockerApp, "attach"):
        await install_app_ssh.load()

    assert install_app_ssh.loaded is True
    # pylint: disable=protected-access
    listeners = install_app_ssh._listeners
    for listener in listeners:
        assert (
            listener in coresys.bus._listeners[BusEvent.DOCKER_CONTAINER_STATE_CHANGE]
        )

    with (
        patch.object(App, "persist", new=PropertyMock(return_value=MagicMock())),
        patch.object(Ingress, "update_hass_panel"),
    ):
        await coresys.apps.uninstall(TEST_ADDON_SLUG)

    for listener in listeners:
        assert (
            listener
            not in coresys.bus._listeners[BusEvent.DOCKER_CONTAINER_STATE_CHANGE]
        )


@pytest.mark.parametrize(
    ("config", "state", "expected"),
    [
        pytest.param({}, {}, AppState.STARTED, id="no-healthcheck"),
        pytest.param(
            {"Healthcheck": "exists"},
            {"Health": {"Status": "starting"}},
            AppState.STARTUP,
            id="health-starting",
        ),
        pytest.param(
            {"Healthcheck": "exists"},
            {"Health": {"Status": "healthy"}},
            AppState.STARTED,
            id="health-healthy",
        ),
        pytest.param(
            {"Healthcheck": "exists"},
            {"Health": {"Status": "unhealthy"}},
            AppState.STARTED,
            id="health-unhealthy",
        ),
    ],
)
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_load_settles_state_from_running_container(
    install_app_ssh: App,
    container: DockerContainer,
    config: dict[str, Any],
    state: dict[str, Any],
    expected: AppState,
) -> None:
    """Test load derives the state from a running container, not the default."""
    container.show.return_value["Config"] = config
    container.show.return_value["State"] |= {"Status": "running", "Running": True}
    container.show.return_value["State"] |= state
    await install_app_ssh.load()
    # State is settled synchronously from current_state(), so it reflects the
    # running container immediately rather than the image-only STOPPED default.
    assert install_app_ssh.state == expected


@pytest.mark.parametrize("state", [ContainerState.HEALTHY, ContainerState.UNHEALTHY])
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_running_healthcheck_starting_waits(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    state: ContainerState,
) -> None:
    """Test start on a container in its healthcheck start period waits for health."""
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    container.show.return_value["State"] |= {
        "Status": "running",
        "Running": True,
        "Health": {"Status": "starting"},
    }
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STARTUP

    start_task = await install_app_ssh.start()
    await asyncio.sleep(0)

    assert not start_task.done()
    assert install_app_ssh.state == AppState.STARTUP

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", state)

    assert start_task.done()
    assert install_app_ssh.state == AppState.STARTED


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test starting an app without healthcheck."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STOPPED

    start_task = await install_app_ssh.start()
    assert start_task

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
    await start_task
    assert install_app_ssh.state == AppState.STARTED


@pytest.mark.parametrize("state", [ContainerState.HEALTHY, ContainerState.UNHEALTHY])
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_wait_healthcheck(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    state: ContainerState,
) -> None:
    """Test starting an app with a healthcheck waits for health status."""
    install_app_ssh.path_data.mkdir()
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STOPPED

    start_task = await install_app_ssh.start()
    assert start_task

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)

    assert not start_task.done()
    assert install_app_ssh.state == AppState.STARTUP

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STARTING)

    assert not start_task.done()
    assert install_app_ssh.state == AppState.STARTUP

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", state)

    assert start_task.done()
    assert install_app_ssh.state == AppState.STARTED


@pytest.mark.usefixtures("coresys", "tmp_supervisor_data", "path_extern")
async def test_start_timeout(
    install_app_ssh: App, caplog: pytest.LogCaptureFixture
) -> None:
    """Test starting an app times out while waiting."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STOPPED

    start_task = await install_app_ssh.start()
    assert start_task

    caplog.clear()
    with patch(
        "supervisor.apps.app.asyncio.wait_for", side_effect=asyncio.TimeoutError
    ):
        await start_task

    assert "Timeout while waiting for app Terminal & SSH to start" in caplog.text


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        pytest.param({}, True, id="default"),
        pytest.param({"supervisor_api_tcp": True}, True, id="tcp"),
        pytest.param({"supervisor_api_tcp": False}, False, id="socket"),
    ],
)
def test_supervisor_api_tcp(
    install_app_ssh: App, config: dict[str, bool], expected: bool
) -> None:
    """Test apps call the Supervisor API over TCP unless they opt out."""
    install_app_ssh.data.update(config)

    assert install_app_ssh.supervisor_api_tcp is expected


@pytest.mark.parametrize(
    "config",
    [
        pytest.param({}, id="default"),
        pytest.param({"supervisor_api_tcp": False}, id="socket"),
    ],
)
def test_supervisor_api_tcp_long_slug(
    install_app_ssh: App, config: dict[str, bool]
) -> None:
    """Test an app whose slug is over the cap gets no socket and stays on TCP."""
    install_app_ssh.data.update(config)

    with patch("supervisor.apps.model.SLUG_MAX_LENGTH", 5):
        assert install_app_ssh.slug_too_long_for_socket is True
        assert install_app_ssh.supervisor_api_tcp is True


@pytest.mark.parametrize(
    ("homeassistant_api", "expected"),
    [
        pytest.param(True, HomeAssistantAPIRole.ADMIN, id="core-api"),
        pytest.param(False, None, id="no-core-api"),
    ],
)
def test_homeassistant_api_role(
    install_app_ssh: App, homeassistant_api: bool, expected: HomeAssistantAPIRole | None
) -> None:
    """Test apps with Core API access are Core admins."""
    install_app_ssh.data["homeassistant_api"] = homeassistant_api

    assert install_app_ssh.homeassistant_api_role is expected


@pytest.mark.parametrize(
    ("config", "core_min_version", "expected"),
    [
        pytest.param({}, "2027.1.0", True, id="default"),
        pytest.param({"homeassistant_api": False}, "2027.1.0", False, id="no-core-api"),
        pytest.param({"homeassistant_api_proxy": True}, "2027.1.0", True, id="proxy"),
        pytest.param(
            {"homeassistant_api_proxy": False, "homeassistant": "2027.1.0"},
            "TBD",
            True,
            id="core-unreleased",
        ),
        pytest.param(
            {"homeassistant_api_proxy": False},
            "2027.1.0",
            True,
            id="no-requirement",
        ),
        pytest.param(
            {"homeassistant_api_proxy": False, "homeassistant": "2026.12.0"},
            "2027.1.0",
            True,
            id="requirement-too-low",
        ),
        pytest.param(
            {"homeassistant_api_proxy": False, "homeassistant": "2027.1.0"},
            "2027.1.0",
            False,
            id="off-proxy",
        ),
    ],
)
def test_homeassistant_api_proxy(
    install_app_ssh: App,
    config: dict[str, Any],
    core_min_version: str,
    expected: bool,
) -> None:
    """Test apps leave the proxy only with a Core that binds their socket."""
    install_app_ssh.data.update(
        config
        | {
            key: AwesomeVersion(value)
            for key, value in config.items()
            if key == "homeassistant"
        }
    )

    with patch(
        "supervisor.homeassistant.const.CORE_APP_SOCKET_MIN_VERSION",
        AwesomeVersion(core_min_version),
    ):
        assert install_app_ssh.homeassistant_api_proxy is expected


async def _start(coresys: CoreSys, app: App) -> asyncio.Task | None:
    """Start the app."""
    return await app.start()


async def _restart(coresys: CoreSys, app: App) -> asyncio.Task | None:
    """Restart the app."""
    return await app.restart()


async def _restore(coresys: CoreSys, app: App) -> asyncio.Task | None:
    """Restore the app from a backup of it running."""
    tarfile = SecureTarFile(get_fixture_path("backup_local_ssh_running.tar.gz"))
    with patch.object(DockerApp, "is_running", return_value=False):
        return await coresys.apps.restore(app.slug, tarfile)


@pytest.mark.parametrize(
    ("start", "core_dir"),
    [
        pytest.param(_start, True, id="start"),
        pytest.param(_restart, True, id="restart"),
        # The backed up config has no Core API access
        pytest.param(_restore, False, id="restore"),
    ],
)
@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mock_aarch64_arch_supported"
)
async def test_start_prepares_supervisor_socket(
    coresys: CoreSys,
    install_app_ssh: App,
    start: Callable[[CoreSys, App], Any],
    core_dir: bool,
) -> None:
    """Test the socket folders exist and the socket listens before the container runs."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    socket_path = install_app_ssh.path_run_supervisor / "supervisor.sock"
    state_at_run: list[tuple[bool, bool, list[Any]]] = []

    async def _run(*args, **kwargs) -> MagicMock:
        state_at_run.append(
            (
                await coresys.run_in_executor(
                    install_app_ssh.path_run_supervisor.is_dir
                ),
                await coresys.run_in_executor(install_app_ssh.path_run_core.is_dir),
                coresys.api.sockets.register.await_args_list.copy(),
            )
        )
        return MagicMock()

    with patch.object(DockerAPI, "run", side_effect=_run):
        await start(coresys, install_app_ssh)

    assert state_at_run == [(True, core_dir, [call(install_app_ssh, socket_path)])]


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_without_core_api(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test an app without Core API access gets no Core socket folder."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    install_app_ssh.data["homeassistant_api"] = False

    with patch.object(DockerAPI, "run"):
        await install_app_ssh.start()

    assert install_app_ssh.path_run_supervisor.is_dir()
    assert not install_app_ssh.path_run_core.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_socket_already_registered(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test a start does not register the socket again."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    socket_path = install_app_ssh.path_run_supervisor / "supervisor.sock"

    with patch.object(
        SocketRegistry,
        "paths",
        new=PropertyMock(return_value=[socket_path.as_posix()]),
    ):
        await install_app_ssh.start()

    coresys.api.sockets.register.assert_not_awaited()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_socket_dirs_error(install_app_ssh: App) -> None:
    """Test the start fails when the socket folder can't be created."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    with (
        patch.object(App, "ensure_run_dirs", side_effect=OSError("full")),
        patch.object(DockerAPI, "run") as run,
        pytest.raises(AppSocketDirsError),
    ):
        await install_app_ssh.start()

    run.assert_not_called()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_socket_listen_error(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test the start fails as an app error when Supervisor can't listen."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    coresys.api.sockets.register.side_effect = APISocketListenError(path="test")

    with (
        patch.object(DockerAPI, "run") as run,
        pytest.raises(AppSocketListenError),
    ):
        await install_app_ssh.start()

    run.assert_not_called()


@pytest.mark.parametrize(
    ("homeassistant_api", "expectation", "run_calls"),
    [
        pytest.param(False, nullcontext(), 1, id="no-core-api"),
        pytest.param(
            True,
            pytest.raises(AppSlugTooLongForCoreSocketError),
            0,
            id="core-api",
        ),
    ],
)
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_long_slug(
    coresys: CoreSys,
    install_app_ssh: App,
    homeassistant_api: bool,
    expectation: AbstractContextManager,
    run_calls: int,
) -> None:
    """Test an app whose slug is over the cap starts without sockets.

    Its Supervisor API falls back to TCP, its Core API has no fallback.
    """
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    install_app_ssh.data["homeassistant_api"] = homeassistant_api

    with (
        expectation,
        patch("supervisor.apps.model.SLUG_MAX_LENGTH", 5),
        patch.object(DockerAPI, "run") as run,
    ):
        await install_app_ssh.start()

    assert run.call_count == run_calls
    coresys.api.sockets.register.assert_not_awaited()
    assert not install_app_ssh.path_run_supervisor.exists()
    assert not install_app_ssh.path_run_core.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_prepare_sockets_concurrent(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test concurrent preparations register the socket once."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    registered: list[str] = []

    async def register(_principal: App, path: Path) -> None:
        await asyncio.sleep(0)
        registered.append(path.as_posix())

    coresys.api.sockets.register.side_effect = register
    # Both preparations reach the registry check without yielding to a thread
    with (
        patch.object(coresys, "run_in_executor", AsyncMock()),
        patch.object(
            SocketRegistry,
            "paths",
            new=PropertyMock(side_effect=lambda: list(registered)),
        ),
    ):
        await asyncio.gather(
            install_app_ssh.prepare_sockets(), install_app_ssh.prepare_sockets()
        )

    coresys.api.sockets.register.assert_awaited_once()


@pytest.mark.parametrize(
    ("config", "has_token"),
    [
        pytest.param({}, True, id="default"),
        pytest.param({"supervisor_api_tcp": True}, True, id="tcp"),
        pytest.param({"supervisor_api_tcp": False}, False, id="socket"),
    ],
)
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_start_access_token(
    install_app_ssh: App, config: dict[str, bool], has_token: bool
) -> None:
    """Test the token is rotated, or dropped for an app off the TCP API."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    install_app_ssh.data.update(config)
    install_app_ssh.persist["access_token"] = "old_token"

    await install_app_ssh.start()

    assert ("access_token" in install_app_ssh.persist) is has_token
    assert install_app_ssh.supervisor_token != "old_token"


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_uninstall_removes_supervisor_socket(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test uninstall stops listening before removing the container, then the folder."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    await coresys.run_in_executor(install_app_ssh.ensure_run_dirs)
    socket_path = install_app_ssh.path_run_supervisor / "supervisor.sock"
    unregistered_at_remove: list[list[Any]] = []

    async def _remove(*args, **kwargs) -> None:
        unregistered_at_remove.append(
            coresys.api.sockets.unregister.await_args_list.copy()
        )

    with (
        patch.object(DockerApp, "remove", side_effect=_remove),
        patch.object(Ingress, "update_hass_panel"),
    ):
        await coresys.apps.uninstall(TEST_ADDON_SLUG)

    assert unregistered_at_remove == [[call(socket_path)]]
    assert not install_app_ssh.path_run_supervisor.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_uninstall_core_socket(
    coresys: CoreSys, install_app_ssh: App, ha_ws_client: AsyncMock
) -> None:
    """Test uninstall tells Core and keeps the folder Core may still listen in."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    await coresys.run_in_executor(install_app_ssh.ensure_run_dirs)
    coresys.apps.check_core_sockets_changed()
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.reset_mock()

    with (
        patch.object(DockerApp, "remove"),
        patch.object(Ingress, "update_hass_panel"),
        patch.object(HomeAssistantAPI, "close_app_session") as close_app_session,
    ):
        await coresys.apps.uninstall(TEST_ADDON_SLUG)
        await asyncio.sleep(0)

    assert (
        call(
            {
                "type": WSType.SUPERVISOR_EVENT,
                "data": {"event": WSEvent.CORE_SOCKETS_CHANGED, "data": {}},
            }
        )
        in ha_ws_client.async_send_command.call_args_list
    )
    close_app_session.assert_awaited_once_with(TEST_ADDON_SLUG)
    assert install_app_ssh.path_run_core.is_dir()


@pytest.mark.parametrize(
    ("state", "closed"),
    [
        pytest.param(ContainerState.STOPPED, True, id="stopped"),
        pytest.param(ContainerState.FAILED, True, id="failed"),
        pytest.param(ContainerState.RUNNING, False, id="running"),
    ],
)
async def test_container_stop_closes_core_session(
    coresys: CoreSys, install_app_ssh: App, state: ContainerState, closed: bool
) -> None:
    """Test the app's session to Core is closed when its container stops."""
    with (
        patch.object(DockerApp, "attach"),
        patch.object(DockerApp, "current_state", return_value=ContainerState.UNKNOWN),
        patch.object(App, "watchdog_container"),
    ):
        await install_app_ssh.load()

    with patch.object(HomeAssistantAPI, "close_app_session") as close_app_session:
        await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", state)

    assert close_app_session.await_args_list == (
        [call(TEST_ADDON_SLUG)] if closed else []
    )


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_restart(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test restarting an app."""
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STOPPED

    start_task = await install_app_ssh.restart()
    assert start_task

    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
    await start_task
    assert install_app_ssh.state == AppState.STARTED


@pytest.mark.parametrize(
    ("docker_error", "expected_error"),
    [
        (DockerContainerNotFoundError(name="app_local_ssh"), AppNotRunningError),
        (DockerContainerNotRunningError(name="app_local_ssh"), AppNotRunningError),
        (DockerStatsTimeoutError(name="app_local_ssh"), AppStatsTimeoutError),
        (DockerAPIError(), AppUnknownError),
    ],
)
async def test_stats_failures(
    coresys: CoreSys,
    install_app_ssh: App,
    docker_error: DockerError,
    expected_error: type[AppsError],
) -> None:
    """Test container stats errors are translated to app-flavored errors."""
    with (
        patch.object(DockerAPI, "container_stats", AsyncMock(side_effect=docker_error)),
        pytest.raises(expected_error),
    ):
        await install_app_ssh.stats()


@pytest.mark.parametrize("status", ["running", "stopped"])
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    status: str,
) -> None:
    """Test backing up an app."""
    container.show.return_value["State"]["Status"] = status
    container.show.return_value["State"]["Running"] = status == "running"
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    archive = SecureTarArchive(coresys.config.path_tmp / "test.tar", "w")
    archive.open()
    tar_file = archive.create_tar("./test.tar.gz")
    assert await install_app_ssh.backup(tar_file) is None
    archive.close()


@pytest.mark.parametrize("status", ["running", "stopped"])
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_no_config(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    status: str,
) -> None:
    """Test backing up an app with deleted config directory."""
    container.show.return_value["State"]["Status"] = status
    container.show.return_value["State"]["Running"] = status == "running"

    install_app_ssh.data["map"].append({"type": "addon_config", "read_only": False})
    assert not install_app_ssh.path_config.exists()
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    archive = SecureTarArchive(coresys.config.path_tmp / "test.tar", "w")
    archive.open()
    tar_file = archive.create_tar("./test.tar.gz")
    assert await install_app_ssh.backup(tar_file) is None
    archive.close()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_with_pre_post_command(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
) -> None:
    """Test backing up an app with pre and post command."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    archive = SecureTarArchive(coresys.config.path_tmp / "test.tar", "w")
    archive.open()
    tar_file = archive.create_tar("./test.tar.gz")
    with (
        patch.object(App, "backup_pre", new=PropertyMock(return_value="backup_pre")),
        patch.object(App, "backup_post", new=PropertyMock(return_value="backup_post")),
    ):
        assert await install_app_ssh.backup(tar_file) is None
    archive.close()

    assert container.exec.call_count == 2
    assert container.exec.call_args_list[0].args[0] == "backup_pre"
    assert container.exec.call_args_list[1].args[0] == "backup_post"


@pytest.mark.parametrize(
    (
        "exec_side_effect",
        "exec_start_side_effect",
        "exec_inspect_side_effect",
        "exc_type_raised",
    ),
    [
        (
            aiodocker.DockerError(HTTPStatus.NOT_FOUND, {"message": "missing"}),
            None,
            [{"ExitCode": 1}],
            AppUnknownError,
        ),
        (
            aiodocker.DockerError(HTTPStatus.INTERNAL_SERVER_ERROR, {"message": "bad"}),
            None,
            [{"ExitCode": 1}],
            AppUnknownError,
        ),
        (
            None,
            aiodocker.DockerError(HTTPStatus.INTERNAL_SERVER_ERROR, {"message": "bad"}),
            [{"ExitCode": 1}],
            AppUnknownError,
        ),
        (
            None,
            None,
            aiodocker.DockerError(HTTPStatus.INTERNAL_SERVER_ERROR, {"message": "bad"}),
            AppUnknownError,
        ),
        (None, None, [{"ExitCode": 1}], AppPrePostBackupCommandReturnedError),
    ],
)
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_with_pre_command_error(
    coresys: CoreSys,
    install_app_ssh: App,
    exec_side_effect: aiodocker.DockerError | None,
    exec_start_side_effect: aiodocker.DockerError | None,
    exec_inspect_side_effect: aiodocker.DockerError | list[dict[str, Any]] | None,
    exc_type_raised: type[HassioError],
) -> None:
    """Test backing up an app with error running pre command."""
    coresys.docker.containers.get.return_value.exec.side_effect = exec_side_effect
    coresys.docker.containers.get.return_value.exec.return_value.start.side_effect = (
        exec_start_side_effect
    )
    coresys.docker.containers.get.return_value.exec.return_value.inspect.side_effect = (
        exec_inspect_side_effect
    )

    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    archive = SecureTarArchive(coresys.config.path_tmp / "test.tar", "w")
    archive.open()
    tar_file = archive.create_tar("./test.tar.gz")
    with (
        patch.object(DockerApp, "is_running", return_value=True),
        patch.object(App, "backup_pre", new=PropertyMock(return_value="backup_pre")),
        pytest.raises(exc_type_raised),
    ):
        assert await install_app_ssh.backup(tar_file) is None

    assert not tar_file.path.exists()
    archive.close()


@pytest.mark.parametrize("status", ["running", "stopped"])
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_cold_mode(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    status: str,
) -> None:
    """Test backing up an app in cold mode."""
    container.show.return_value["State"]["Status"] = status
    container.show.return_value["State"]["Running"] = status == "running"
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    archive = SecureTarArchive(coresys.config.path_tmp / "test.tar", "w")
    archive.open()
    tar_file = archive.create_tar("./test.tar.gz")
    with (
        patch.object(
            AppModel,
            "backup_mode",
            new=PropertyMock(return_value=AppBackupMode.COLD),
        ),
        patch.object(
            DockerApp, "is_running", side_effect=[status == "running", False, False]
        ),
    ):
        start_task = await install_app_ssh.backup(tar_file)
    archive.close()

    assert bool(start_task) is (status == "running")


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_cold_mode_with_watchdog(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
):
    """Test backing up an app in cold mode with watchdog active."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.watchdog = True
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    # Clear task queue, including the event fired for running container
    await asyncio.sleep(0)

    # Simulate stop firing the docker event for stopped container like it normally would
    async def mock_stop(*args, **kwargs):
        container.show.return_value["State"]["Status"] = "stopped"
        container.show.return_value["State"]["Running"] = False
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )

    # Patching out the normal end of backup process leaves the container in a stopped state
    # Watchdog should still not try to restart it though, it should remain this way
    archive = SecureTarArchive(coresys.config.path_tmp / "test.tar", "w")
    archive.open()
    tar_file = archive.create_tar("./test.tar.gz")
    with (
        patch.object(App, "start") as start,
        patch.object(App, "restart") as restart,
        patch.object(App, "end_backup"),
        patch.object(DockerApp, "stop", new=mock_stop),
        patch.object(
            AppModel,
            "backup_mode",
            new=PropertyMock(return_value=AppBackupMode.COLD),
        ),
    ):
        await install_app_ssh.backup(tar_file)
        await asyncio.sleep(0)
        start.assert_not_called()
        restart.assert_not_called()
    archive.close()


@pytest.mark.parametrize("status", ["running", "stopped"])
@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mock_aarch64_arch_supported"
)
async def test_restore(coresys: CoreSys, install_app_ssh: App, status: str) -> None:
    """Test restoring an app."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    tarfile = SecureTarFile(get_fixture_path(f"backup_local_ssh_{status}.tar.gz"))
    with patch.object(DockerApp, "is_running", return_value=False):
        start_task = await coresys.apps.restore(TEST_ADDON_SLUG, tarfile)

    assert bool(start_task) is (status == "running")


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mock_aarch64_arch_supported"
)
async def test_restore_while_running(
    coresys: CoreSys, install_app_ssh: App, container: DockerContainer
):
    """Test restore of a running app."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    tarfile = SecureTarFile(get_fixture_path("backup_local_ssh_stopped.tar.gz"))
    with (
        patch.object(DockerApp, "is_running", return_value=True),
        patch.object(Ingress, "update_hass_panel"),
    ):
        start_task = await coresys.apps.restore(TEST_ADDON_SLUG, tarfile)

    assert bool(start_task) is False
    container.stop.assert_called_once()


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mock_aarch64_arch_supported"
)
async def test_restore_while_running_with_watchdog(
    coresys: CoreSys, install_app_ssh: App, container: DockerContainer
):
    """Test restore of a running app with watchdog interference."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_ssh.path_data.mkdir()
    install_app_ssh.watchdog = True
    await install_app_ssh.load()

    # Simulate stop firing the docker event for stopped container like it normally would
    async def mock_stop(*args, **kwargs):
        container.show.return_value["State"]["Status"] = "stopped"
        container.show.return_value["State"]["Running"] = False
        await _fire_test_event(
            coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.STOPPED
        )

    # We restore a stopped backup so restore will not restart it
    # Watchdog will see it stop and should not attempt reanimation either
    tarfile = SecureTarFile(get_fixture_path("backup_local_ssh_stopped.tar.gz"))
    with (
        patch.object(App, "start") as start,
        patch.object(App, "restart") as restart,
        patch.object(DockerApp, "stop", new=mock_stop),
        patch.object(Ingress, "update_hass_panel"),
    ):
        await coresys.apps.restore(TEST_ADDON_SLUG, tarfile)
        await asyncio.sleep(0)
        start.assert_not_called()
        restart.assert_not_called()


@pytest.mark.parametrize(
    ("image_exists", "method"),
    [
        pytest.param(False, "install", id="image-missing"),
        pytest.param(True, "update", id="version-mismatch"),
    ],
)
@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mock_aarch64_arch_supported"
)
async def test_restore_pulls_image_for_app_arch(
    coresys: CoreSys,
    install_app_ssh: App,
    tmp_path: Path,
    image_exists: bool,
    method: str,
) -> None:
    """Test restore pulls the image for the app's arch without tagging latest."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()

    # Drop the bundled image so restore has to pull it from the registry
    backup_path = tmp_path / "backup.tar.gz"
    with (
        TarFile.open(get_fixture_path("backup_local_ssh_stopped.tar.gz")) as src,
        TarFile.open(backup_path, "w:gz") as dest,
    ):
        for member in src.getmembers():
            if member.name != "./image.tar":
                dest.addfile(member, src.extractfile(member))

    tarfile = SecureTarFile(backup_path)
    with (
        patch.object(DockerApp, "is_running", return_value=False),
        patch.object(DockerApp, "exists", new=AsyncMock(return_value=image_exists)),
        patch.object(
            DockerApp,
            "version",
            new=PropertyMock(return_value=AwesomeVersion("0.0.0")),
        ),
        patch.object(DockerApp, "cleanup", new=AsyncMock()),
        patch.object(DockerApp, method, new=AsyncMock()) as pull_mock,
    ):
        await coresys.apps.restore(TEST_ADDON_SLUG, tarfile)

    pull_mock.assert_called_once()
    assert len(pull_mock.call_args.args) == 2
    assert pull_mock.call_args.kwargs == {"arch": install_app_ssh.arch}


@pytest.mark.usefixtures("coresys")
async def test_start_when_running(
    install_app_ssh: App,
    container: DockerContainer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test starting an app without healthcheck."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STARTED

    caplog.clear()
    start_task = await install_app_ssh.start()
    assert start_task
    await start_task

    assert "local_ssh is already running" in caplog.text


@pytest.mark.usefixtures("test_repository", "mock_aarch64_arch_supported")
async def test_local_example_install(coresys: CoreSys, tmp_supervisor_data: Path):
    """Test install of an app."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    assert not (
        data_dir := tmp_supervisor_data / "apps" / "data" / "local_example"
    ).exists()

    with patch.object(DockerApp, "install") as install:
        await coresys.apps.install("local_example")
        install.assert_called_once()

    assert data_dir.is_dir()


@pytest.mark.parametrize(
    "slug",
    [pytest.param("ssh", id="lowercase"), pytest.param("SSH", id="uppercase")],
)
@pytest.mark.usefixtures("test_repository", "mock_amd64_arch_supported")
async def test_local_build_image_valid(coresys: CoreSys, slug: str):
    """Test locally built app image name is valid regardless of slug case."""
    store = coresys.apps.store[TEST_ADDON_SLUG]
    store.data[ATTR_SLUG] = slug
    assert store.need_build
    await coresys.apps.data.install(store)

    # save_data is mocked in tests.
    # The real one validates with this schema and discards the install data if the image is invalid.
    user_data = SCHEMA_APP_USER(coresys.apps.data.user[TEST_ADDON_SLUG])
    assert user_data[ATTR_IMAGE] == "local/amd64-addon-ssh"


@pytest.mark.usefixtures("test_repository", "tmp_supervisor_data")
async def test_app_install_auth_failure(coresys: CoreSys):
    """Test app install raises DockerRegistryAuthError on 401 with credentials."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    # Configure bad registry credentials
    coresys.docker.config._data["registries"] = {  # pylint: disable=protected-access
        "docker.io": {"username": "baduser", "password": "badpass"}
    }

    with (
        patch.object(
            DockerApp,
            "install",
            side_effect=DockerRegistryAuthError(registry="docker.io"),
        ),
        pytest.raises(DockerRegistryAuthError),
    ):
        await coresys.apps.install("local_example")

    # Verify app data was cleaned up
    assert "local_example" not in coresys.apps.local


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_app_update_auth_failure(coresys: CoreSys, install_app_example: App):
    """Test app update raises DockerRegistryAuthError on 401 with credentials."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with (
        patch.object(
            DockerApp,
            "update",
            side_effect=DockerRegistryAuthError(registry="docker.io"),
        ),
        pytest.raises(DockerRegistryAuthError),
    ):
        await install_app_example.update()


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_app_rebuild_auth_failure(coresys: CoreSys, install_app_example: App):
    """Test app rebuild raises DockerRegistryAuthError on 401 with credentials."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with (
        patch.object(DockerApp, "remove"),
        patch.object(
            DockerApp,
            "install",
            side_effect=DockerRegistryAuthError(registry="docker.io"),
        ),
        pytest.raises(DockerRegistryAuthError),
    ):
        await install_app_example.rebuild()


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_app_rebuild_unsupported_arch_keeps_image(
    coresys: CoreSys, install_app_example: App
) -> None:
    """Test rebuild fails before removing the image if no arch is supported."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    install_app_example.data["arch"] = ["armv7"]

    with (
        patch.object(DockerApp, "remove") as remove,
        patch.object(DockerApp, "install") as install,
        pytest.raises(AppNotSupportedArchitectureError),
    ):
        await install_app_example.rebuild()

    remove.assert_not_called()
    install.assert_not_called()


@pytest.mark.usefixtures("coresys", "path_extern")
async def test_local_example_start(tmp_supervisor_data: Path, install_app_example: App):
    """Test start of an app."""
    install_app_example.path_data.mkdir()
    await install_app_example.load()
    await asyncio.sleep(0)
    assert install_app_example.state == AppState.STOPPED

    assert not (
        app_config_dir := tmp_supervisor_data / "app_configs" / "local_example"
    ).exists()

    await install_app_example.start()

    assert app_config_dir.is_dir()


@pytest.mark.usefixtures("coresys", "tmp_supervisor_data")
async def test_local_example_ingress_port_set(install_app_example: App):
    """Test start of an app."""
    install_app_example.path_data.mkdir()
    await install_app_example.load()

    assert install_app_example.ingress_port != 0


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_ports_merge_config_defaults_with_user_overrides(install_app_ssh: App):
    """Test custom ports don't hide config-declared ports left unpublished."""
    app = install_app_ssh
    # Simulate a multi-port add-on (e.g. NGINX proxy) with optional ports
    app.data[ATTR_PORTS] = {"22/tcp": None, "443/tcp": 443, "443/udp": None}

    # Without user customization the config ports are returned as-is
    assert app.ports == {"22/tcp": None, "443/tcp": 443, "443/udp": None}

    # Publishing a single port must not drop the other config-declared ports,
    # otherwise they can no longer be enabled from the UI
    app.ports = {"443/tcp": 8443}
    assert app.ports == {"22/tcp": None, "443/tcp": 8443, "443/udp": None}


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_app_pulse_error(
    coresys: CoreSys, install_app_example: App, caplog: pytest.LogCaptureFixture
):
    """Test error writing pulse config for app."""
    with patch("supervisor.apps.app.Path.write_text", side_effect=(err := OSError())):
        err.errno = errno.EBUSY
        await install_app_example.write_pulse()

        assert "can't write pulse/client.config" in caplog.text
        assert coresys.core.healthy is True

        caplog.clear()
        err.errno = errno.EBADMSG
        await install_app_example.write_pulse()

        assert "can't write pulse/client.config" in caplog.text
        assert coresys.core.healthy is False


@pytest.mark.usefixtures("tmp_supervisor_data")
@pytest.mark.parametrize(
    ("error", "healthy"),
    [
        pytest.param(errno.EBADMSG, False, id="bad-message"),
        pytest.param(errno.EIO, True, id="other-oserror"),
    ],
)
async def test_long_description_oserror(
    coresys: CoreSys, install_app_example: App, error: int, healthy: bool
):
    """Test an unreadable README is treated as absent and checked for unhealthy."""
    with patch(
        "supervisor.apps.model.resolve_in_repository",
        side_effect=OSError(error, os.strerror(error)),
    ):
        assert await install_app_example.long_description() is None

    assert coresys.core.healthy is healthy


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_refresh_path_cache_bad_message(
    coresys: CoreSys, install_app_example: App
):
    """Test an unreadable asset is treated as absent and marks unhealthy on EBADMSG."""
    with patch(
        "supervisor.apps.model.resolve_in_repository",
        side_effect=OSError(errno.EBADMSG, os.strerror(errno.EBADMSG)),
    ):
        await install_app_example.refresh_path_cache()

    assert not install_app_example.with_icon
    assert UnhealthyReason.OSERROR_BAD_MESSAGE in coresys.resolution.unhealthy


@pytest.mark.usefixtures("coresys")
def test_auto_update_available(install_app_example: App):
    """Test auto update availability based on versions."""
    assert install_app_example.auto_update is False
    assert install_app_example.need_update is False
    assert install_app_example.auto_update_available is False

    with patch.object(
        App, "version", new=PropertyMock(return_value=AwesomeVersion("1.0"))
    ):
        assert install_app_example.need_update is True
        assert install_app_example.auto_update_available is False

        install_app_example.auto_update = True
        assert install_app_example.auto_update_available is True

    with patch.object(
        App, "version", new=PropertyMock(return_value=AwesomeVersion("0.9"))
    ):
        assert install_app_example.auto_update_available is False

    with patch.object(
        App, "version", new=PropertyMock(return_value=AwesomeVersion("test"))
    ):
        assert install_app_example.auto_update_available is False


@pytest.mark.usefixtures("coresys")
@pytest.mark.parametrize(
    ("installed", "latest", "expected"),
    [
        pytest.param([], ["1.1"], False, id="added_in_latest"),
        pytest.param([], ["1.2.0"], False, id="latest_is_breaking"),
        pytest.param(["1.0"], ["1.0", "1.2.0"], False, id="extended_in_latest"),
        pytest.param(["1.1"], [], True, id="removed_in_latest"),
    ],
)
def test_auto_update_available_uses_latest_breaking_versions(
    install_app_example: App,
    installed: list[str],
    latest: list[str],
    expected: bool,
):
    """Test breaking versions are read from the latest version, not the installed."""
    install_app_example.auto_update = True
    install_app_example.data[ATTR_BREAKING_VERSIONS] = [
        AwesomeVersion(version) for version in installed
    ]
    install_app_example.data_store[ATTR_BREAKING_VERSIONS] = [
        AwesomeVersion(version) for version in latest
    ]

    with patch.object(
        App, "version", new=PropertyMock(return_value=AwesomeVersion("1.0"))
    ):
        assert install_app_example.auto_update_available is expected


@pytest.mark.usefixtures("coresys")
def test_advanced_flag_ignored(install_app_example: App):
    """Ensure advanced flag in config is ignored."""
    install_app_example.data[ATTR_ADVANCED] = True

    assert install_app_example.advanced is False


async def test_paths_cache(coresys: CoreSys, install_app_ssh: App):
    """Test cache for key paths that may or may not exist."""
    assert not install_app_ssh.with_logo
    assert not install_app_ssh.with_icon
    assert not install_app_ssh.with_changelog
    assert not install_app_ssh.with_documentation

    with (
        patch(
            "supervisor.apps.model.AppModel.optional_repository_file",
            return_value=Path("icon.png"),
        ),
        patch("supervisor.store.repository.RepositoryLocal.update", return_value=True),
    ):
        await coresys.store.reload(coresys.store.get("local"))

        assert install_app_ssh.with_logo
        assert install_app_ssh.with_icon
        assert install_app_ssh.with_changelog
        assert install_app_ssh.with_documentation


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param("app/icon.png", "app/icon.png", id="plain-file"),
        pytest.param("app/logo.png", "shared/icon.png", id="in-repo-symlink"),
        pytest.param("app/banner.png", ".github/icon.png", id="dot-github-symlink"),
    ],
)
def test_resolve_in_repository(tmp_path: Path, path: str, expected: str):
    """Test repository confinement resolves in-repo files and symlinks."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "shared").mkdir()
    (repo / "shared" / "icon.png").write_bytes(b"x")
    (repo / "app" / "icon.png").write_bytes(b"x")
    (repo / "app" / "logo.png").symlink_to(Path("..", "shared", "icon.png"))
    (repo / ".github").mkdir()
    (repo / ".github" / "icon.png").write_bytes(b"x")
    (repo / "app" / "banner.png").symlink_to(Path("..", ".github", "icon.png"))

    assert resolve_in_repository(repo / path, repo) == repo / expected


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("missing.png", id="missing"),
        pytest.param("directory.png", id="directory"),
    ],
)
def test_resolve_in_repository_missing(tmp_path: Path, name: str):
    """Test a missing file or a non-regular file raises FileNotFoundError."""
    (tmp_path / "shared").mkdir()
    (tmp_path / "directory.png").symlink_to("shared")

    with pytest.raises(FileNotFoundError):
        resolve_in_repository(tmp_path / name, tmp_path)


def test_read_in_repository(tmp_path: Path):
    """Test reading a repository file follows in-repo symlinks."""
    (tmp_path / "icon.png").write_bytes(b"icon")
    (tmp_path / "logo.png").symlink_to("icon.png")

    assert read_in_repository(tmp_path / "logo.png", tmp_path) == b"icon"


def test_read_in_repository_swapped_after_resolve(tmp_path: Path):
    """Test the opened file is checked again if it changed after resolving."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "icon.png").write_bytes(b"icon")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")

    # Resolving sees the in-repo file, the open then hits the swapped-in one
    with (
        patch("supervisor.apps.model.resolve_in_repository", return_value=outside),
        pytest.raises(StoreRepositoryFileUnsafeError, match="outside repository"),
    ):
        read_in_repository(repo / "icon.png", repo)


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_repository_file_outside_registered_repository(store_app: AppStore):
    """Test files of an app located outside its registered repository are refused."""
    store_app.path_icon.write_bytes(b"icon")

    with pytest.raises(AppRepositoryFileUnsafeError):
        store_app.resolve_repository_file(store_app.path_icon)


@pytest.mark.parametrize(
    ("link_target", "match"),
    [
        pytest.param(
            lambda repo, link: repo.parent / "outside.png",
            "resolves outside repository",
            id="escape",
        ),
        pytest.param(
            lambda repo, link: repo / ".git" / "config",
            "resolves into .git",
            id="git-directory",
        ),
        pytest.param(lambda repo, link: link, "cannot be resolved", id="loop"),
        pytest.param(
            lambda repo, link: Path("a" * 300), "cannot be resolved", id="too-long"
        ),
    ],
)
def test_resolve_in_repository_refused(
    tmp_path: Path, link_target: Callable[[Path, Path], Path], match: str
):
    """Test repository confinement refuses symlinks that must not be read."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("url = https://user:token@example.com")
    (tmp_path / "outside.png").write_bytes(b"x")
    link = repo / "app" / "icon.png"
    link.symlink_to(link_target(repo, link))

    with pytest.raises(StoreRepositoryFileUnsafeError, match=match):
        resolve_in_repository(link, repo)


async def test_install_apparmor_missing_profile_removed(
    coresys: CoreSys, install_app_ssh: App
):
    """Test the local profile is removed when the app no longer ships one."""
    with (
        patch.object(App, "read_repository_file", return_value=None),
        patch.object(type(coresys.host.apparmor), "exists", return_value=True),
        patch.object(
            type(coresys.host.apparmor), "remove_profile", new=AsyncMock()
        ) as remove_profile,
    ):
        await install_app_ssh.install_apparmor()

    remove_profile.assert_called_once_with(install_app_ssh.slug)


async def test_install_apparmor_refused_profile_kept(
    coresys: CoreSys, install_app_ssh: App
):
    """Test a profile refused by repository confinement fails instead of being removed."""
    with (
        patch(
            "supervisor.apps.model.resolve_in_repository",
            side_effect=StoreRepositoryFileUnsafeError("escapes"),
        ),
        patch.object(type(coresys.host.apparmor), "exists", return_value=True),
        patch.object(
            type(coresys.host.apparmor), "remove_profile", new=AsyncMock()
        ) as remove_profile,
        pytest.raises(AppRepositoryFileUnsafeError),
    ):
        await install_app_ssh.install_apparmor()

    remove_profile.assert_not_called()


async def test_install_apparmor_bad_message(coresys: CoreSys, install_app_ssh: App):
    """Test install_apparmor raises AppFileReadError and marks unhealthy on EBADMSG."""
    with (
        patch.object(
            App,
            "read_repository_file",
            side_effect=OSError(errno.EBADMSG, os.strerror(errno.EBADMSG)),
        ),
        pytest.raises(AppFileReadError),
    ):
        await install_app_ssh.install_apparmor()

    assert UnhealthyReason.OSERROR_BAD_MESSAGE in coresys.resolution.unhealthy


@pytest.mark.usefixtures("test_repository", "tmp_supervisor_data")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            AppFileReadError(app="local_example", error="EIO"), id="read-error"
        ),
        pytest.param(HostAppArmorError(), id="apparmor-error"),
    ],
)
async def test_app_install_apparmor_failure(coresys: CoreSys, error: Exception):
    """Test app data is cleaned up when the AppArmor profile cannot be installed."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with (
        patch.object(App, "install_apparmor", side_effect=error),
        pytest.raises(type(error)),
    ):
        await coresys.apps.install("local_example")

    assert "local_example" not in coresys.apps.data.user
    assert "local_example" not in coresys.apps.local


@pytest.mark.usefixtures("mock_amd64_arch_supported")
async def test_app_loads_wrong_image(
    coresys: CoreSys, install_app_ssh: App, container: DockerContainer
):
    """Test app is loaded with incorrect image for architecture."""
    coresys.apps.data.save_data.reset_mock()
    install_app_ssh.persist["image"] = "local/aarch64-addon-ssh"
    assert install_app_ssh.image == "local/aarch64-addon-ssh"

    with (
        patch("pathlib.Path.is_file", return_value=True),
        patch.object(
            coresys.docker,
            "run_command",
            return_value=CommandReturn(0, ["Build successful"]),
        ) as mock_run_command,
        patch.object(
            type(coresys.config),
            "local_to_extern_path",
            return_value=PurePath("/addon/path/on/host"),
        ),
    ):
        await install_app_ssh.load()

    container.delete.assert_called_with(force=True, v=True)
    # one for removing the app, one for removing the app builder
    assert coresys.docker.images.delete.call_count == 2

    assert coresys.docker.images.delete.call_args_list[0] == call(
        "local/aarch64-addon-ssh:latest", force=True
    )
    assert coresys.docker.images.delete.call_args_list[1] == call(
        "local/aarch64-addon-ssh:9.2.1", force=True
    )
    mock_run_command.assert_called_once()
    assert mock_run_command.call_args.args[0] == "docker"
    assert mock_run_command.call_args.kwargs["tag"] == "1.0.0-cli"
    command = mock_run_command.call_args.kwargs["command"]
    assert is_in_list(
        ["--platform", "linux/amd64"],
        command,
    )
    assert is_in_list(
        ["--tag", "local/amd64-addon-ssh:9.2.1"],
        command,
    )
    assert install_app_ssh.image == "local/amd64-addon-ssh"
    coresys.apps.data.save_data.assert_called_once()


@pytest.mark.usefixtures("mock_amd64_arch_supported")
async def test_app_loads_missing_image_build(coresys: CoreSys, install_app_ssh: App):
    """Test build-required app surfaces a repair when image is missing on load."""
    coresys.docker.images.inspect.side_effect = aiodocker.DockerError(
        HTTPStatus.NOT_FOUND, {"message": "missing"}
    )

    with patch.object(
        coresys.docker,
        "run_command",
        return_value=CommandReturn(0, ["Build successful"]),
    ) as mock_run_command:
        await install_app_ssh.load()

    # Build-required apps must not run a build during load. A repair is
    # raised so the resolution autofix loop handles it off the critical path.
    mock_run_command.assert_not_called()
    issue = Issue(
        IssueType.MISSING_IMAGE, ContextType.ADDON, reference=install_app_ssh.slug
    )
    assert issue in coresys.resolution.issues
    suggestions = coresys.resolution.suggestions_for_issue(issue)
    assert any(s.type == SuggestionType.EXECUTE_REPAIR for s in suggestions)


async def test_app_loads_missing_image_build_detached(
    coresys: CoreSys, install_app_ssh: App
):
    """Test detached build app does not surface a (futile) rebuild repair."""
    slug = install_app_ssh.slug
    # Detach: drop the store representation so there is no source to build from.
    coresys.store.data.apps.pop(slug)
    coresys.apps.store.pop(slug, None)
    assert install_app_ssh.is_detached
    assert install_app_ssh.need_build

    coresys.docker.images.inspect.side_effect = aiodocker.DockerError(
        HTTPStatus.NOT_FOUND, {"message": "missing"}
    )

    with patch.object(
        coresys.docker,
        "run_command",
        return_value=CommandReturn(0, ["Build successful"]),
    ) as mock_run_command:
        await install_app_ssh.load()

    # No build attempted and no rebuild repair raised; removal is offered by
    # the detached-app check instead.
    mock_run_command.assert_not_called()
    issue = Issue(IssueType.MISSING_IMAGE, ContextType.ADDON, reference=slug)
    assert issue not in coresys.resolution.issues


@pytest.mark.usefixtures("mock_amd64_arch_supported")
async def test_app_loads_missing_image_pull(coresys: CoreSys, install_app_ssh: App):
    """Test pullable app installs the missing image during load."""
    install_app_ssh.data["image"] = "test/amd64-addon-ssh"
    coresys.docker.images.inspect.side_effect = aiodocker.DockerError(
        HTTPStatus.NOT_FOUND, {"message": "missing"}
    )

    with patch.object(DockerAPI, "pull_image") as mock_pull_image:
        await install_app_ssh.load()

    mock_pull_image.assert_called_once()
    issue = Issue(
        IssueType.MISSING_IMAGE, ContextType.ADDON, reference=install_app_ssh.slug
    )
    assert issue not in coresys.resolution.issues


@pytest.mark.usefixtures("container", "mock_amd64_arch_supported")
async def test_app_load_succeeds_with_docker_errors(
    coresys: CoreSys, install_app_ssh: App, caplog: pytest.LogCaptureFixture
):
    """Docker errors during load should not raise and fail setup."""
    issue = Issue(
        IssueType.MISSING_IMAGE, ContextType.ADDON, reference=install_app_ssh.slug
    )

    # Build-required app with missing image: repair issue raised, no exception
    coresys.docker.images.inspect.side_effect = aiodocker.DockerError(
        HTTPStatus.NOT_FOUND, {"message": "missing"}
    )
    caplog.clear()
    await install_app_ssh.load()
    assert issue in coresys.resolution.issues

    # Pull-based app where check_image's internal install fails: addon left
    # detached, no exception escapes to abort setup. The next load will hit
    # DockerNotFound and trigger the proper repair path.
    stored = coresys.resolution.get_issue_if_present(issue)
    coresys.resolution.dismiss_issue(stored)
    install_app_ssh.data["image"] = "test/amd64-addon-ssh"
    caplog.clear()
    with patch.object(
        DockerAPI,
        "pull_image",
        side_effect=aiodocker.DockerError(400, {"message": "error"}),
    ):
        await install_app_ssh.load()
    assert "Docker error loading app local_ssh, leaving detached" in caplog.text
    assert any(
        "Docker error loading app local_ssh" in r.message and r.levelname == "CRITICAL"
        for r in caplog.records
    )


@pytest.mark.usefixtures("coresys")
async def test_app_manual_only_boot(install_app_example: App):
    """Test an app with manual only boot mode."""
    assert install_app_example.boot_config == "manual_only"
    assert install_app_example.boot == "manual"

    # Users cannot change boot mode of an app with manual forced so changing boot isn't realistic
    # However boot mode can change on update and user may have set auto before, ensure it is ignored
    install_app_example.boot = "auto"
    assert install_app_example.boot == "manual"


@pytest.mark.parametrize(
    ("initial_state", "target_state", "issue", "suggestions"),
    [
        (
            AppState.ERROR,
            AppState.STARTED,
            BOOT_FAIL_ISSUE,
            [suggestion.type for suggestion in BOOT_FAIL_SUGGESTIONS],
        ),
        (
            AppState.STARTED,
            AppState.STOPPED,
            Issue(
                IssueType.DEVICE_ACCESS_MISSING,
                ContextType.ADDON,
                reference=TEST_ADDON_SLUG,
            ),
            [SuggestionType.EXECUTE_RESTART],
        ),
        (
            AppState.ERROR,
            AppState.STARTED,
            Issue(
                IssueType.APP_PORT_CONFLICT,
                ContextType.ADDON,
                reference=TEST_ADDON_SLUG,
                reference_extra={"port": 2222},
            ),
            [SuggestionType.CLEAR_PORT_CONFIG, SuggestionType.EXECUTE_START],
        ),
    ],
)
async def test_app_state_dismisses_issue(
    coresys: CoreSys,
    install_app_ssh: App,
    initial_state: AppState,
    target_state: AppState,
    issue: Issue,
    suggestions: list[SuggestionType],
):
    """Test an app state change dismisses the issues."""
    force_app_state(install_app_ssh, initial_state)
    coresys.resolution.add_issue(issue, suggestions)

    force_app_state(install_app_ssh, target_state)
    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


async def test_app_disable_boot_dismisses_boot_fail(
    coresys: CoreSys, install_app_ssh: App
):
    """Test a disabling boot dismisses the boot fail issue."""
    install_app_ssh.boot = AppBoot.AUTO
    force_app_state(install_app_ssh, AppState.ERROR)
    coresys.resolution.add_issue(
        BOOT_FAIL_ISSUE, [suggestion.type for suggestion in BOOT_FAIL_SUGGESTIONS]
    )

    install_app_ssh.boot = AppBoot.MANUAL
    assert coresys.resolution.issues == []
    assert coresys.resolution.suggestions == []


@pytest.mark.parametrize(
    ("docker_message", "port"),
    [
        (
            "failed to set up container networking: driver failed programming external connectivity on endpoint app_local_ssh (ea4d0fdaa72cf86f2c9199a04208e3eaf0c5a0d6fd34b3c7f4fab2daadb1f3a9): failed to bind host port for 0.0.0.0:2222:172.30.33.4:22/tcp: address already in use",
            2222,
        ),
        (
            "failed to set up container networking: driver failed programming external connectivity on endpoint app_local_ssh (ea4d0fdaa72cf86f2c9199a04208e3eaf0c5a0d6fd34b3c7f4fab2daadb1f3a9): Bind for 0.0.0.0:2222 failed: port is already allocated",
            2222,
        ),
        (
            "failed to set up container networking: driver failed programming external connectivity on endpoint app_local_ssh (ea4d0fdaa72cf86f2c9199a04208e3eaf0c5a0d6fd34b3c7f4fab2daadb1f3a9): failed to bind host port 0.0.0.0:2222/tcp: address already in use",
            2222,
        ),
    ],
)
@pytest.mark.usefixtures(
    "container", "mock_amd64_arch_supported", "path_extern", "tmp_supervisor_data"
)
async def test_app_start_port_conflict_error(
    coresys: CoreSys,
    install_app_ssh: App,
    caplog: pytest.LogCaptureFixture,
    docker_message: str,
    port: int,
):
    """Test port conflict error when trying to start app."""
    install_app_ssh.data["image"] = "test/amd64-addon-ssh"
    install_app_ssh.persist["network"] = {"22/tcp": port}
    coresys.docker.containers.create.return_value.start.side_effect = (
        aiodocker.DockerError(HTTPStatus.INTERNAL_SERVER_ERROR, docker_message)
    )
    await install_app_ssh.load()

    caplog.clear()
    with (
        patch.object(App, "write_options"),
        pytest.raises(
            AppPortConflict,
            check=lambda exc: exc.extra_fields == {"name": "local_ssh", "port": port},
        ),
    ):
        await install_app_ssh.start()

    assert (
        f"Cannot start container app_local_ssh because port {port} is already in use"
        in caplog.text
    )

    assert any(
        issue.type == IssueType.APP_PORT_CONFLICT
        and issue.context == ContextType.ADDON
        and issue.reference == install_app_ssh.slug
        and issue.reference_extra == {"port": port}
        for issue in coresys.resolution.issues
    )
    assert any(
        suggestion.type == SuggestionType.CLEAR_PORT_CONFIG
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": port}
        for suggestion in coresys.resolution.suggestions
    )
    assert any(
        suggestion.type == SuggestionType.EXECUTE_START
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": port}
        for suggestion in coresys.resolution.suggestions
    )


@pytest.mark.usefixtures(
    "container", "mock_amd64_arch_supported", "path_extern", "tmp_supervisor_data"
)
async def test_app_restart_port_conflict_creates_issue(
    coresys: CoreSys,
    install_app_ssh: App,
):
    """Test restart path creates conflict issue and suggestion when port is explicit."""
    port = 2222
    docker_message = (
        "failed to set up container networking: driver failed programming external "
        "connectivity on endpoint app_local_ssh: failed to bind host port for "
        "0.0.0.0:2222:172.30.33.4:22/tcp: address already in use"
    )
    install_app_ssh.data["image"] = "test/amd64-addon-ssh"
    install_app_ssh.persist["network"] = {"22/tcp": port}
    coresys.docker.containers.create.return_value.start.side_effect = (
        aiodocker.DockerError(HTTPStatus.INTERNAL_SERVER_ERROR, docker_message)
    )
    await install_app_ssh.load()

    with (
        patch.object(App, "stop", AsyncMock()),
        patch.object(App, "write_options"),
        pytest.raises(
            AppPortConflict,
            check=lambda exc: exc.extra_fields == {"name": "local_ssh", "port": port},
        ),
    ):
        await install_app_ssh.restart()

    assert any(
        issue.type == IssueType.APP_PORT_CONFLICT
        and issue.context == ContextType.ADDON
        and issue.reference == install_app_ssh.slug
        and issue.reference_extra == {"port": port}
        for issue in coresys.resolution.issues
    )
    assert any(
        suggestion.type == SuggestionType.CLEAR_PORT_CONFIG
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": port}
        for suggestion in coresys.resolution.suggestions
    )
    assert any(
        suggestion.type == SuggestionType.EXECUTE_START
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": port}
        for suggestion in coresys.resolution.suggestions
    )


@pytest.mark.usefixtures(
    "container", "mock_amd64_arch_supported", "path_extern", "tmp_supervisor_data"
)
async def test_app_start_port_conflict_without_configured_ports(
    coresys: CoreSys,
    install_app_ssh: App,
):
    """Test port conflict during start with no configured ports suggests start only."""
    port = 1234
    docker_message = (
        "failed to set up container networking: driver failed programming external "
        "connectivity on endpoint app_local_ssh: failed to bind host port for "
        "0.0.0.0:1234:172.30.33.4:1234/tcp: address already in use"
    )
    install_app_ssh.data["image"] = "test/amd64-addon-ssh"
    install_app_ssh.data.pop(ATTR_PORTS, None)
    install_app_ssh.persist.pop("network", None)
    coresys.docker.containers.create.return_value.start.side_effect = (
        aiodocker.DockerError(HTTPStatus.INTERNAL_SERVER_ERROR, docker_message)
    )
    await install_app_ssh.load()

    with (
        patch.object(App, "write_options"),
        pytest.raises(
            AppPortConflict,
            check=lambda exc: exc.extra_fields == {"name": "local_ssh", "port": port},
        ),
    ):
        await install_app_ssh.start()

    assert any(
        issue.type == IssueType.APP_PORT_CONFLICT
        and issue.context == ContextType.ADDON
        and issue.reference == install_app_ssh.slug
        and issue.reference_extra == {"port": port}
        for issue in coresys.resolution.issues
    )
    assert any(
        suggestion.type == SuggestionType.EXECUTE_START
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": port}
        for suggestion in coresys.resolution.suggestions
    )
    assert not any(
        suggestion.type == SuggestionType.CLEAR_PORT_CONFIG
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": port}
        for suggestion in coresys.resolution.suggestions
    )


async def test_create_port_conflict_issue_non_user_port_suggestion(
    coresys: CoreSys, install_app_ssh: App
):
    """Test port conflict on non-user-mapped default port suggests clear+start."""
    install_app_ssh.data[ATTR_PORTS] = {"80/tcp": 80, "22/tcp": None}
    install_app_ssh.persist.pop("network", None)

    install_app_ssh.create_port_conflict_issue(80)

    assert any(
        issue.type == IssueType.APP_PORT_CONFLICT
        and issue.context == ContextType.ADDON
        and issue.reference == install_app_ssh.slug
        and issue.reference_extra == {"port": 80}
        for issue in coresys.resolution.issues
    )
    assert any(
        suggestion.type == SuggestionType.EXECUTE_START
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": 80}
        for suggestion in coresys.resolution.suggestions
    )
    assert any(
        suggestion.type == SuggestionType.CLEAR_PORT_CONFIG
        and suggestion.context == ContextType.ADDON
        and suggestion.reference == install_app_ssh.slug
        and suggestion.reference_extra == {"port": 80}
        for suggestion in coresys.resolution.suggestions
    )


async def test_path_location_derived_from_store(coresys: CoreSys, install_app_ssh: App):
    """Test source location comes from the store, not the install snapshot."""
    slug = install_app_ssh.slug
    store_location = coresys.store.data.apps[slug][ATTR_LOCATION]

    # location is no longer persisted; a stale value in the snapshot is ignored.
    install_app_ssh.data[ATTR_LOCATION] = "/data/addons/git/stale/ssh"
    assert install_app_ssh.path_location == Path(store_location)


async def test_path_location_detached_raises(coresys: CoreSys, install_app_ssh: App):
    """Test a detached app has no resolvable source location."""
    slug = install_app_ssh.slug

    # Simulate a removed/unloaded repository: drop the store representation.
    coresys.store.data.apps.pop(slug)
    coresys.apps.store.pop(slug, None)
    assert install_app_ssh.is_detached

    with pytest.raises(RuntimeError):
        _ = install_app_ssh.path_location

    # Asset accessors report absence instead of crashing.
    assert install_app_ssh.with_icon is False
    assert install_app_ssh.with_logo is False
    assert install_app_ssh.with_changelog is False
    assert install_app_ssh.with_documentation is False
    assert await install_app_ssh.long_description() is None


def _app_statuses(ha_ws_client: AsyncMock) -> list[dict[str, Any]]:
    """Return the app status events sent to Home Assistant."""
    return [
        sent.args[0]["data"]
        for sent in ha_ws_client.async_send_command.call_args_list
        if sent.args[0].get("data", {}).get("event") == "app"
    ]


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_operation_reports_outermost_job(
    coresys: CoreSys, install_app_ssh: App, ha_ws_client: AsyncMock
) -> None:
    """Test a restart is reported as restarting, not as stopping and starting."""
    coresys.config.set_feature_flag(FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, True)
    install_app_ssh.path_data.mkdir()
    await install_app_ssh.load()
    await coresys.block_till_done()
    ha_ws_client.async_send_command.reset_mock()

    start_task = await install_app_ssh.restart()
    await _fire_test_event(coresys, f"app_{TEST_ADDON_SLUG}", ContainerState.RUNNING)
    await start_task
    await coresys.block_till_done()

    operations = [status["operation"] for status in _app_statuses(ha_ws_client)]
    assert {operation["name"] for operation in operations if operation} == {
        AppOperation.RESTARTING
    }
    assert [
        operation for operation in operations if operation and operation["done"]
    ] == [
        {
            "name": AppOperation.RESTARTING,
            "initiator": AppOperationInitiator.API,
            "job_id": ANY,
            "progress": 100,
            "done": True,
            "errors": [],
        }
    ]
    assert operations[-1] is None
    assert install_app_ssh.operation is None


async def test_operation_failure_reports_errors(
    coresys: CoreSys, install_app_ssh: App, ha_ws_client: AsyncMock
) -> None:
    """Test the event ending a failed operation carries its errors."""
    coresys.config.set_feature_flag(FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, True)

    with (
        patch.object(DockerInterface, "stop", side_effect=DockerError),
        pytest.raises(AppUnknownError),
    ):
        await install_app_ssh.stop()
    await coresys.block_till_done()

    operations = [status["operation"] for status in _app_statuses(ha_ws_client)]
    assert operations[-2]["name"] == AppOperation.STOPPING
    assert operations[-2]["done"] is True
    assert [error["type"] for error in operations[-2]["errors"]] == ["AppUnknownError"]
    assert operations[-1] is None


@pytest.mark.parametrize(
    ("root_job", "initiator"),
    [
        pytest.param("app_manager_boot", AppOperationInitiator.BOOT, id="boot"),
        pytest.param(
            "app_restart_after_problem", AppOperationInitiator.WATCHDOG, id="watchdog"
        ),
        pytest.param(
            "backup_manager_partial_backup", AppOperationInitiator.BACKUP, id="backup"
        ),
        pytest.param(
            "backup_manager_full_restore", AppOperationInitiator.RESTORE, id="restore"
        ),
        pytest.param("other_job", AppOperationInitiator.SUPERVISOR, id="other"),
    ],
)
async def test_operation_initiator_from_root_job(
    coresys: CoreSys,
    install_app_ssh: App,
    root_job: str,
    initiator: AppOperationInitiator,
) -> None:
    """Test the initiator of an operation is found from its root job."""
    operations: list[dict[str, Any] | None] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        operations.append(install_app_ssh.operation)

    with (
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        coresys.jobs.new_job(root_job).start(),
    ):
        await install_app_ssh.stop()

    assert operations == [
        {
            "name": AppOperation.STOPPING,
            "initiator": initiator,
            "job_id": ANY,
            "progress": None,
            "done": False,
            "errors": [],
        }
    ]


async def test_operation_progress(
    coresys: CoreSys, install_app_ssh: App, ha_ws_client: AsyncMock
) -> None:
    """Test progress is null until the operation's job reports some, then a number."""
    coresys.config.set_feature_flag(FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, True)
    update_job = coresys.jobs.new_job("app_manager_update", reference=TEST_ADDON_SLUG)

    with patch.object(DockerInterface, "stop"), update_job.start():
        await install_app_ssh.stop()
        update_job.progress = 50
        # A reset after progress was reported, like a retried image pull
        update_job.progress = 0
        update_job.progress = 50
        await coresys.block_till_done()

        assert install_app_ssh.operation == {
            "name": AppOperation.UPDATING,
            "initiator": AppOperationInitiator.API,
            "job_id": update_job.uuid,
            "progress": 50,
            "done": False,
            "errors": [],
        }

    await coresys.block_till_done()
    progress = [
        status["operation"]["progress"]
        for status in _app_statuses(ha_ws_client)
        if status["operation"]
    ]
    assert progress == [None, 50, 0, 50, 100]
    assert install_app_ssh.operation is None


async def test_rejected_operation_not_reported(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test an operation rejected by the app's lock does not replace the current one."""
    operations: list[dict[str, Any] | None] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        with pytest.raises(AppsJobError):
            await coresys.create_task(install_app_ssh.restart())
        operations.append(install_app_ssh.operation)

    with patch.object(DockerInterface, "stop", side_effect=mock_stop):
        await install_app_ssh.stop()

    assert [operation["name"] for operation in operations] == [AppOperation.STOPPING]


async def test_status_published_on_settings_change(
    coresys: CoreSys, install_app_ssh: App, ha_ws_client: AsyncMock
) -> None:
    """Test saving changed settings sends the app's status once."""
    coresys.config.set_feature_flag(FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, True)
    install_app_ssh.watchdog = False
    await install_app_ssh.save_persist()
    await coresys.block_till_done()
    ha_ws_client.async_send_command.reset_mock()

    install_app_ssh.watchdog = True
    await install_app_ssh.save_persist()
    await install_app_ssh.save_persist()
    await coresys.block_till_done()

    statuses = _app_statuses(ha_ws_client)
    assert [status["watchdog"] for status in statuses] == [True]
    assert statuses[0] == {"event": "app"} | install_app_ssh.status


async def test_status_not_published_without_websocket_v2(
    coresys: CoreSys, install_app_ssh: App, ha_ws_client: AsyncMock
) -> None:
    """Test the app's status is only sent to Home Assistant with WS v2 enabled."""
    install_app_ssh.watchdog = True
    await install_app_ssh.save_persist()
    with patch.object(DockerInterface, "stop"):
        await install_app_ssh.stop()
    await coresys.block_till_done()

    assert not [
        sent
        for sent in ha_ws_client.async_send_command.call_args_list
        if sent.args[0].get("data", {}).get("event") in ("app", "addon")
        and "operation" in sent.args[0]["data"]
    ]
