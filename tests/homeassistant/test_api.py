"""Test Home Assistant API."""

import asyncio
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path, PurePath
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import aiodocker
from aiodocker.containers import DockerContainer
import aiohttp
from awesomeversion import AwesomeVersion
import pytest

from supervisor.apps.app import App
from supervisor.const import SERVER_SOFTWARE, WEBSESSION_MAX_HEADER_SIZE
from supervisor.coresys import CoreSys
from supervisor.docker.const import ContainerState
from supervisor.docker.monitor import DockerContainerStateEvent
from supervisor.exceptions import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantWSConnectionError,
)
from supervisor.homeassistant.api import APIState, CoreHTTPConfig, HomeAssistantAPI
from supervisor.homeassistant.const import LANDINGPAGE

from tests.common import MockResponse

# --- get_config / get_core_state ---


async def test_get_config_success(coresys: CoreSys):
    """Test get_config returns valid config dictionary."""
    expected_config = {
        "latitude": 32.87336,
        "longitude": -117.22743,
        "elevation": 0,
        "unit_system": {
            "length": "km",
            "mass": "g",
            "temperature": "°C",
            "volume": "L",
        },
        "location_name": "Home",
        "time_zone": "America/Los_Angeles",
        "components": ["frontend", "config"],
        "version": "2025.8.0",
    }

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value=expected_config)

    @asynccontextmanager
    async def mock_make_request(*_args, **_kwargs):
        yield mock_response

    with patch.object(
        type(coresys.homeassistant.api), "make_request", new=mock_make_request
    ):
        assert await coresys.homeassistant.api.get_config() == expected_config


@pytest.mark.parametrize(
    ("method", "bad_response", "match"),
    [
        ("get_config", None, "No config received"),
        ("get_config", ["not", "a", "dict"], "No config received"),
        ("get_core_state", None, "No state received"),
    ],
)
async def test_get_json_validation(
    coresys: CoreSys, method: str, bad_response, match: str
):
    """Test get_config/get_core_state raise on invalid responses."""
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value=bad_response)

    @asynccontextmanager
    async def mock_make_request(*_args, **_kwargs):
        yield mock_response

    with (
        patch.object(
            type(coresys.homeassistant.api), "make_request", new=mock_make_request
        ),
        pytest.raises(HomeAssistantAPIError, match=match),
    ):
        await getattr(coresys.homeassistant.api, method)()


async def test_get_config_api_error(coresys: CoreSys):
    """Test get_config propagates API errors."""
    mock_response = MagicMock(status=500)

    @asynccontextmanager
    async def mock_make_request(*_args, **_kwargs):
        yield mock_response

    with (
        patch.object(
            type(coresys.homeassistant.api), "make_request", new=mock_make_request
        ),
        pytest.raises(HomeAssistantAPIError, match="500"),
    ):
        await coresys.homeassistant.api.get_config()


SOCKET_ENV = "SUPERVISOR_CORE_API_SOCKET=/run/supervisor"


def core_container_metadata(
    env: list[str], container_id: str = "abc123"
) -> dict[str, Any]:
    """Return inspect metadata of a Core container."""
    return {"Id": container_id, "Config": {"Env": env}}


# --- supports_unix_socket / use_unix_socket ---


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2026.4.0", True),
        ("2026.5.1", True),
        ("2026.6.0", True),
        ("2024.1.0", False),
        (LANDINGPAGE, False),
    ],
)
async def test_supports_unix_socket(coresys: CoreSys, version: str, expected: bool):
    """Test supports_unix_socket based on Core version."""
    coresys.homeassistant.version = AwesomeVersion(version)
    assert coresys.homeassistant.api.supports_unix_socket is expected


@pytest.mark.parametrize(
    ("version", "env", "expected"),
    [
        pytest.param("2024.1.0", [], None, id="unsupported-version"),
        pytest.param(
            "2024.1.0",
            ["SUPERVISOR_CORE_API_SOCKET=/run/supervisor/core.sock"],
            None,
            id="unsupported-version-with-env",
        ),
        pytest.param(
            "2026.4.0",
            ["SUPERVISOR_CORE_API_SOCKET=/run/supervisor/core.sock"],
            PurePath("core.sock"),
            id="default-path",
        ),
        pytest.param(
            "2026.4.0",
            ["TZ=UTC", "SUPERVISOR_CORE_API_SOCKET=/run/supervisor/core/core.sock"],
            PurePath("core/core.sock"),
            id="non-default-path",
        ),
        pytest.param(
            "2026.4.0",
            ["SUPERVISOR_CORE_API_SOCKET=/somewhere/else/core.sock"],
            PurePath("core.sock"),
            id="unmapped-path-fallback",
        ),
        pytest.param("2026.4.0", ["TZ=UTC", "SUPERVISOR_TOKEN=abc"], None, id="no-env"),
    ],
)
async def test_core_socket_path(
    coresys: CoreSys, version: str, env: list[str], expected: PurePath | None
):
    """Test Core socket path and use_unix_socket based on version and container env."""
    coresys.homeassistant.version = AwesomeVersion(version)
    await coresys.homeassistant.api.bind_container(core_container_metadata(env))
    assert coresys.homeassistant.api.core_socket_path == (
        expected and coresys.config.path_run / expected
    )
    assert coresys.homeassistant.api.use_unix_socket is (expected is not None)


async def test_core_socket_path_without_container(coresys: CoreSys):
    """Test there is no connection mode once the Core container is removed."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    await api.bind_container(core_container_metadata([f"{SOCKET_ENV}/core.sock"]))
    await api.bind_container(None)

    with pytest.raises(HomeAssistantAPIError, match="Core container is not running"):
        _ = api.use_unix_socket


async def test_unix_session_uses_core_socket_path(coresys: CoreSys):
    """Test the Unix session connects to the path from the Core container env."""
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    await coresys.homeassistant.api.bind_container(
        core_container_metadata([f"{SOCKET_ENV}/core/core.sock"])
    )
    session = coresys.homeassistant.api.session
    try:
        assert isinstance(session.connector, aiohttp.UnixConnector)
        assert session.connector.path == str(
            coresys.config.path_run / "core" / "core.sock"
        )
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert session.headers[aiohttp.hdrs.USER_AGENT] == SERVER_SOFTWARE
        # pylint: disable-next=protected-access
        assert session._max_field_size == WEBSESSION_MAX_HEADER_SIZE
        # pylint: disable-next=protected-access
        assert session._max_line_size == WEBSESSION_MAX_HEADER_SIZE
    finally:
        await coresys.homeassistant.api.close()


async def test_unix_session_follows_replaced_container(coresys: CoreSys):
    """Test a new Core container with another socket path gets a new session."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    await api.bind_container(
        core_container_metadata([f"{SOCKET_ENV}/core.sock"], container_id="old")
    )
    old_session = api.session

    await api.bind_container(
        core_container_metadata([f"{SOCKET_ENV}/core/core.sock"], container_id="new")
    )
    try:
        assert old_session.closed
        assert api.session.connector.path == str(
            coresys.config.path_run / "core" / "core.sock"
        )
    finally:
        await api.close()


async def test_unix_session_requested_during_close(coresys: CoreSys):
    """Test a session requested while the old one closes stays tracked."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    await api.bind_container(
        core_container_metadata([f"{SOCKET_ENV}/core.sock"], container_id="old")
    )
    old_session = api.session
    close_old_session = old_session.close
    sessions: list[aiohttp.ClientSession] = []

    async def close_with_concurrent_request() -> None:
        await close_old_session()
        sessions.append(api.session)

    with patch.object(old_session, "close", side_effect=close_with_concurrent_request):
        await api.bind_container(
            core_container_metadata(
                [f"{SOCKET_ENV}/core/core.sock"], container_id="new"
            )
        )

    assert api.session is sessions[0]
    await api.close()
    assert sessions[0].closed


async def test_unix_session_kept_for_same_container(coresys: CoreSys):
    """Test attaching the bound Core container again keeps its session."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    metadata = core_container_metadata([f"{SOCKET_ENV}/core/core.sock"])
    await api.bind_container(metadata)
    session = api.session

    await api.bind_container(metadata)
    try:
        assert api.session is session
        assert not session.closed
    finally:
        await api.close()


# --- api_url / ws_url ---


@pytest.mark.parametrize(
    ("use_unix", "expected_api_url", "expected_ws_url"),
    [
        (True, "http://localhost", "ws://localhost/api/websocket"),
        (False, "http://172.30.32.1", "ws://172.30.32.1/api/websocket"),
    ],
)
async def test_api_and_ws_urls(
    coresys: CoreSys, use_unix: bool, expected_api_url: str, expected_ws_url: str
):
    """Test api_url and ws_url for Unix socket and TCP transports."""
    with patch.object(type(coresys.homeassistant.api), "use_unix_socket", use_unix):
        assert coresys.homeassistant.api.api_url == expected_api_url
        assert coresys.homeassistant.api.ws_url == expected_ws_url


@pytest.mark.parametrize(
    ("port", "ssl", "expected_api_url", "expected_ws_url"),
    [
        (80, False, "http://172.30.32.1", "ws://172.30.32.1/api/websocket"),
        (443, True, "https://172.30.32.1", "wss://172.30.32.1/api/websocket"),
        (
            8123,
            False,
            "http://172.30.32.1:8123",
            "ws://172.30.32.1:8123/api/websocket",
        ),
        (
            8123,
            True,
            "https://172.30.32.1:8123",
            "wss://172.30.32.1:8123/api/websocket",
        ),
        (80, True, "https://172.30.32.1:80", "wss://172.30.32.1:80/api/websocket"),
    ],
)
async def test_url_omits_default_scheme_port(
    coresys: CoreSys,
    port: int,
    ssl: bool,
    expected_api_url: str,
    expected_ws_url: str,
):
    """Test the port is only part of the url when the scheme doesn't imply it."""
    coresys.homeassistant.api_port = port
    coresys.homeassistant.api_ssl = ssl

    assert coresys.homeassistant.api_url == expected_api_url
    assert coresys.homeassistant.ws_url == expected_ws_url


# --- connection lifecycle ---


@pytest.fixture
def real_get_api_state(coresys: CoreSys):
    """Restore real get_api_state (coresys fixture mocks it)."""
    api = coresys.homeassistant.api
    api.get_api_state = type(api).get_api_state.__get__(api)
    return api


async def test_connected_log_after_container_restart(
    coresys: CoreSys,
    real_get_api_state: HomeAssistantAPI,
    caplog: pytest.LogCaptureFixture,
):
    """Test 'Connected to Core' log reappears after container stop and reconnect."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2025.8.0")
    api.get_core_state = AsyncMock(
        return_value={"state": "RUNNING", "recorder_state": {}}
    )

    # First connection logs
    with patch.object(type(api), "use_unix_socket", False):
        await api.get_api_state()
    assert "Connected to Core via TCP" in caplog.text

    # Container stops
    caplog.clear()
    await api.container_state_changed(
        DockerContainerStateEvent(
            name="homeassistant",
            state=ContainerState.STOPPED,
            id="abc123",
            time=1234567890,
        )
    )

    # Reconnect logs again
    with patch.object(type(api), "use_unix_socket", False):
        await api.get_api_state()
    assert "Connected to Core via TCP" in caplog.text


async def test_container_state_changed_ignores_other_containers(
    coresys: CoreSys,
    real_get_api_state: HomeAssistantAPI,
    caplog: pytest.LogCaptureFixture,
):
    """Test container_state_changed ignores events from other containers."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2025.8.0")
    api.get_core_state = AsyncMock(
        return_value={"state": "RUNNING", "recorder_state": {}}
    )

    # First connection
    with patch.object(type(api), "use_unix_socket", False):
        await api.get_api_state()
    assert "Connected to Core via TCP" in caplog.text

    # Other container stops — should not reset
    caplog.clear()
    await api.container_state_changed(
        DockerContainerStateEvent(
            name="app_local_ssh",
            state=ContainerState.STOPPED,
            id="abc123",
            time=1234567890,
        )
    )

    with patch.object(type(api), "use_unix_socket", False):
        await api.get_api_state()
    # Should NOT log again since connection state wasn't reset
    assert "Connected to Core" not in caplog.text


@pytest.mark.parametrize(
    ("name", "state", "expected"),
    [
        pytest.param("homeassistant", ContainerState.STOPPED, False, id="stopped"),
        pytest.param("homeassistant", ContainerState.FAILED, False, id="failed"),
        pytest.param("homeassistant", ContainerState.HEALTHY, True, id="healthy"),
        pytest.param("app_local_ssh", ContainerState.STOPPED, True, id="other"),
    ],
)
async def test_core_used_supervisor_socket_reset(
    coresys: CoreSys, name: str, state: ContainerState, expected: bool
):
    """Test Core's socket use is forgotten once its container stops."""
    api = coresys.homeassistant.api
    api.core_used_supervisor_socket = True

    await api.container_state_changed(
        DockerContainerStateEvent(name=name, state=state, id="abc123", time=1)
    )

    assert api.core_used_supervisor_socket is expected


async def test_bind_container_keeps_core_used_supervisor_socket(coresys: CoreSys):
    """Test binding keeps socket use Core showed before its container was bound."""
    api = coresys.homeassistant.api
    api.core_used_supervisor_socket = True

    await api.bind_container(core_container_metadata([]))

    assert api.core_used_supervisor_socket is True


# --- get_api_state / check_api_state ---


@pytest.mark.parametrize(
    ("version", "core_state_response", "expected_state", "expected_check"),
    [
        (LANDINGPAGE, None, None, False),
        (None, None, None, False),
        (
            "2025.8.0",
            {"state": "RUNNING", "recorder_state": {}},
            APIState("RUNNING", False),
            True,
        ),
        (
            "2025.8.0",
            {"state": "NOT_RUNNING", "recorder_state": {}},
            APIState("NOT_RUNNING", False),
            False,
        ),
        (
            "2025.8.0",
            HomeAssistantAPIError("Connection failed"),
            None,
            False,
        ),
    ],
)
async def test_get_api_state(
    coresys: CoreSys,
    real_get_api_state: HomeAssistantAPI,
    version: str | None,
    core_state_response: dict | Exception | None,
    expected_state: APIState | None,
    expected_check: bool,
):
    """Test get_api_state and check_api_state for various scenarios."""
    coresys.homeassistant.version = (
        AwesomeVersion(version) if version and version != LANDINGPAGE else version
    )
    if isinstance(core_state_response, Exception):
        coresys.homeassistant.api.get_core_state = AsyncMock(
            side_effect=core_state_response
        )
    elif core_state_response is not None:
        coresys.homeassistant.api.get_core_state = AsyncMock(
            return_value=core_state_response
        )

    with patch.object(type(coresys.homeassistant.api), "use_unix_socket", False):
        assert await coresys.homeassistant.api.get_api_state() == expected_state
        assert await coresys.homeassistant.api.check_api_state() is expected_check


# --- get_http_config ---

TEST_HTTP_CONFIG = {
    "port": 80,
    "ssl": False,
    "ssl_peer_certificate": False,
    "server_host": ["0.0.0.0", "::"],
}


async def test_get_http_config(coresys: CoreSys):
    """Test get_http_config parses the endpoint response."""
    coresys.homeassistant.version = AwesomeVersion("2026.8.0")
    api = coresys.homeassistant.api
    with (
        patch.object(type(api), "use_unix_socket", True),
        patch.object(api, "_get_json", return_value=TEST_HTTP_CONFIG),
    ):
        assert await api.get_http_config() == CoreHTTPConfig(
            port=80,
            ssl=False,
            ssl_peer_certificate=False,
            server_host=["0.0.0.0", "::"],
        )


@pytest.mark.parametrize(
    ("use_unix_socket", "version", "response"),
    [
        # TCP fallback: the endpoint is socket-only.
        (False, "2026.8.0", TEST_HTTP_CONFIG),
        # Core version without the endpoint.
        (True, "2026.7.0", TEST_HTTP_CONFIG),
        # Endpoint request fails.
        (True, "2026.8.0", HomeAssistantAPIError("Core API return 404")),
        # Malformed responses.
        (True, "2026.8.0", {"port": 80}),
        (True, "2026.8.0", {**TEST_HTTP_CONFIG, "port": "no-number"}),
        (True, "2026.8.0", {**TEST_HTTP_CONFIG, "server_host": 42}),
    ],
)
async def test_get_http_config_unavailable(
    coresys: CoreSys,
    use_unix_socket: bool,
    version: str,
    response: dict | Exception,
):
    """Test get_http_config returns None when the config cannot be fetched."""
    coresys.homeassistant.version = AwesomeVersion(version)
    api = coresys.homeassistant.api
    get_json = (
        AsyncMock(side_effect=response)
        if isinstance(response, Exception)
        else AsyncMock(return_value=response)
    )
    with (
        patch.object(type(api), "use_unix_socket", use_unix_socket),
        patch.object(api, "_get_json", get_json),
    ):
        assert await api.get_http_config() is None


async def test_http_config_pulled_on_connect(
    coresys: CoreSys, real_get_api_state: HomeAssistantAPI
):
    """Test connection parameters refresh from Core's HTTP config on connect."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.8.0")
    api.get_core_state = AsyncMock(
        return_value={"state": "RUNNING", "recorder_state": {}}
    )
    coresys.homeassistant.save_data = AsyncMock()
    coresys.homeassistant.api_port = 8123

    assert coresys.homeassistant.http_server_host is None

    with (
        patch.object(type(api), "core_socket_path", Path("/run/os/core.sock")),
        patch.object(api, "_get_json", return_value=TEST_HTTP_CONFIG) as get_json,
    ):
        await api.get_api_state()
        assert coresys.homeassistant.api_port == 80
        assert coresys.homeassistant.api_ssl is False
        assert coresys.homeassistant.http_server_host == ["0.0.0.0", "::"]
        coresys.homeassistant.save_data.assert_awaited_once()

        # Already connected: no pull on subsequent checks.
        get_json.reset_mock()
        await api.get_api_state()
        get_json.assert_not_awaited()

    # Container restart resets the connection; the config is pulled again.
    await api.container_state_changed(
        DockerContainerStateEvent(
            name="homeassistant",
            state=ContainerState.STOPPED,
            id="abc123",
            time=1234567890,
        )
    )
    with (
        patch.object(type(api), "core_socket_path", Path("/run/os/core.sock")),
        patch.object(api, "_get_json", return_value=TEST_HTTP_CONFIG) as get_json,
    ):
        await api.get_api_state()
        get_json.assert_awaited_once_with("api/core/http_config")


async def test_http_config_unchanged_not_saved(
    coresys: CoreSys, real_get_api_state: HomeAssistantAPI
):
    """Test unchanged connection parameters are not saved to disk."""
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.8.0")
    api.get_core_state = AsyncMock(
        return_value={"state": "RUNNING", "recorder_state": {}}
    )
    coresys.homeassistant.save_data = AsyncMock()

    config = {**TEST_HTTP_CONFIG, "server_host": ["172.30.32.1"]}
    with (
        patch.object(type(api), "core_socket_path", Path("/run/os/core.sock")),
        patch.object(api, "_get_json", return_value=config),
    ):
        await api.get_api_state()

    coresys.homeassistant.save_data.assert_not_awaited()
    # The bind hosts are still updated for the frontend reachability check.
    assert coresys.homeassistant.http_server_host == ["172.30.32.1"]


async def test_http_config_reset_when_unavailable(
    coresys: CoreSys, real_get_api_state: HomeAssistantAPI
):
    """Test bind hosts reset when the HTTP config cannot be fetched.

    After a downgrade to a Core without the endpoint, reachability decisions
    must not use the previous Core's binds.
    """
    api = coresys.homeassistant.api
    coresys.homeassistant.version = AwesomeVersion("2026.8.0")
    api.get_core_state = AsyncMock(
        return_value={"state": "RUNNING", "recorder_state": {}}
    )
    coresys.homeassistant.http_server_host = ["172.30.32.1"]

    with patch.object(type(api), "use_unix_socket", False):
        await api.get_api_state()

    assert coresys.homeassistant.http_server_host is None


def core_state_event(state: ContainerState) -> DockerContainerStateEvent:
    """Return a container state event for the Core container."""
    return DockerContainerStateEvent(
        name="homeassistant", state=state, id="abc123", time=1234567890
    )


CONTAINER_STATE_CASES = [
    pytest.param([], None, id="unknown"),
    pytest.param([ContainerState.RUNNING], None, id="running"),
    pytest.param([ContainerState.STARTING], None, id="starting"),
    pytest.param(
        [ContainerState.STOPPED], "Core container is not running", id="stopped"
    ),
    pytest.param([ContainerState.FAILED], "Core container is not running", id="failed"),
    pytest.param(
        [ContainerState.STOPPED, ContainerState.RUNNING], None, id="restarted"
    ),
]


# --- make_request ---


@pytest.mark.usefixtures("websession")
async def test_make_request_does_not_inspect_container(coresys: CoreSys):
    """Test a request is sent without inspecting the Core container first."""
    api = coresys.homeassistant.api
    is_running = AsyncMock(return_value=False)
    coresys.homeassistant.core.instance.is_running = is_running
    coresys.websession.request = MagicMock(
        side_effect=lambda *_args, **_kwargs: MockResponse(status=200)
    )

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock),
    ):
        async with api.make_request("get", "api/test") as resp:
            assert resp.status == 200

    is_running.assert_not_awaited()


async def test_make_request_binds_unbound_container(
    coresys: CoreSys, container: DockerContainer
):
    """Test a request looks for a Core container a failed attach missed."""
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    api = coresys.homeassistant.api
    container.show.return_value |= {
        "Id": "abc123",
        "Config": {"Env": [f"{SOCKET_ENV}/core/core.sock"]},
    }

    with patch.object(
        aiohttp.ClientSession,
        "request",
        side_effect=lambda *_args, **_kwargs: MockResponse(status=200),
    ):
        try:
            async with api.make_request("get", "api/test") as resp:
                assert resp.status == 200
        finally:
            await api.close()

    container.show.assert_awaited_once()
    assert api.core_socket_path == coresys.config.path_run / "core" / "core.sock"


@pytest.mark.parametrize(
    "inspect",
    [
        pytest.param(TimeoutError, id="fails"),
        pytest.param(asyncio.Event().wait, id="stalls"),
    ],
)
async def test_make_request_without_container_inspect_fails(
    coresys: CoreSys, container: DockerContainer, inspect: Any
):
    """Test a request reports a missing Core container if the inspect fails."""
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    container.show.side_effect = inspect

    with (
        patch("supervisor.homeassistant.api.CONTAINER_LOOKUP_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantAPIError, match="Core container is not running"),
    ):
        async with coresys.homeassistant.api.make_request("get", "api/test"):
            pass


@pytest.mark.parametrize(("events", "not_running"), CONTAINER_STATE_CASES)
@pytest.mark.usefixtures("websession")
async def test_make_request_connection_error(
    coresys: CoreSys, events: list[ContainerState], not_running: str | None
):
    """Test a failed request names a stopped Core container as the cause."""
    api = coresys.homeassistant.api
    is_running = AsyncMock(return_value=False)
    coresys.homeassistant.core.instance.is_running = is_running
    coresys.websession.request = MagicMock(
        side_effect=aiohttp.ClientConnectionError("connection refused")
    )
    for state in events:
        await api.container_state_changed(core_state_event(state))

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock),
        pytest.raises(HomeAssistantAPIError, match=not_running or "connection refused"),
    ):
        async with api.make_request("get", "api/test"):
            pass

    is_running.assert_not_awaited()


@pytest.mark.usefixtures("websession")
async def test_make_request_tcp_with_token_fetch(coresys: CoreSys):
    """Test make_request fetches token via /auth/token and makes the request."""
    api = coresys.homeassistant.api

    # Mock /auth/token POST
    token_resp = MockResponse()
    token_resp.json = AsyncMock(
        return_value={"access_token": "test_token", "expires_in": 1800}
    )
    coresys.websession.post = MagicMock(return_value=token_resp)

    # Mock the actual API request
    api_resp = MagicMock(status=200)

    @asynccontextmanager
    async def mock_request(*_args, **_kwargs):
        yield api_resp

    coresys.websession.request = mock_request

    with patch.object(type(api), "use_unix_socket", False):
        async with api.make_request("get", "api/test") as resp:
            assert resp.status == 200

    # Verify token was fetched
    coresys.websession.post.assert_called_once()


@pytest.mark.usefixtures("websession")
async def test_make_request_sends_path_pre_encoded(coresys: CoreSys):
    """Test make_request sends the path byte-for-byte, without re-decoding.

    yarl normalizes percent-encoded unreserved characters (%5F -> _) unless the
    URL is marked as already encoded. The proxy relies on the bytes it checked
    being the bytes that reach Core.
    """
    api = coresys.homeassistant.api
    api_resp = MagicMock(status=200)

    @asynccontextmanager
    async def mock_request(*_args, **_kwargs):
        yield api_resp

    request_mock = MagicMock(side_effect=mock_request)
    coresys.websession.request = request_mock

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock),
    ):
        async with api.make_request("get", "api/hassio%5Fauth/a%2Fb") as resp:
            assert resp.status == 200

    url = request_mock.call_args.args[1]
    assert url.raw_path == "/api/hassio%5Fauth/a%2Fb"
    assert str(url) == "http://172.30.32.1/api/hassio%5Fauth/a%2Fb"


@pytest.mark.usefixtures("websession")
async def test_make_request_tcp_timeout(coresys: CoreSys):
    """Test make_request wraps TimeoutError."""
    api = coresys.homeassistant.api
    coresys.websession.request = MagicMock(side_effect=TimeoutError("timed out"))

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock),
        pytest.raises(HomeAssistantAPIError, match="timed out"),
    ):
        async with api.make_request("get", "api/test"):
            pass


@pytest.mark.usefixtures("websession")
async def test_make_request_tcp_401_refreshes_token_once(coresys: CoreSys):
    """Test a 401 over TCP drops the token and retries once."""
    api = coresys.homeassistant.api
    api._access_token = "stale"  # pylint: disable=protected-access
    coresys.websession.request = MagicMock(
        side_effect=[MockResponse(status=401), MockResponse(status=200)]
    )

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock) as ensure,
    ):
        async with api.make_request("get", "api/test") as resp:
            assert resp.status == 200

    assert coresys.websession.request.call_count == 2
    assert ensure.await_count == 2


@pytest.mark.usefixtures("websession")
async def test_make_request_tcp_401_after_refresh_raises(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test a 401 with a freshly refreshed token raises HomeAssistantAuthError."""
    api = coresys.homeassistant.api
    coresys.websession.request = MagicMock(
        side_effect=[MockResponse(status=401), MockResponse(status=401)]
    )

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock),
        pytest.raises(HomeAssistantAuthError),
    ):
        async with api.make_request("get", "api/test"):
            pass

    assert coresys.websession.request.call_count == 2
    assert (
        "Home Assistant rejected Supervisor credentials on api/test "
        "after token refresh" in caplog.text
    )


@pytest.mark.usefixtures("websession")
async def test_make_request_unix_socket_401_raises(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test a 401 over the Unix socket raises HomeAssistantAuthError right away."""
    api = coresys.homeassistant.api
    session = MagicMock()
    session.request = MagicMock(return_value=MockResponse(status=401))

    with (
        patch.object(type(api), "use_unix_socket", True),
        patch.object(
            type(api), "session", new_callable=PropertyMock, return_value=session
        ),
        pytest.raises(HomeAssistantAuthError),
    ):
        async with api.make_request("get", "api/test"):
            pass

    session.request.assert_called_once()
    assert "Home Assistant rejected Supervisor credentials on api/test" in caplog.text


# --- connect_websocket ---


async def test_connect_websocket_without_container(
    coresys: CoreSys, container: DockerContainer
):
    """Test connect_websocket reports a missing Core container as connection error."""
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    container.show.side_effect = aiodocker.DockerError(
        HTTPStatus.NOT_FOUND, {"message": "No such container"}
    )

    with pytest.raises(
        HomeAssistantWSConnectionError, match="Core container is not running"
    ):
        await coresys.homeassistant.api.connect_websocket()


async def test_connect_websocket_binds_unbound_container(
    coresys: CoreSys, container: DockerContainer
):
    """Test connect_websocket looks for a Core container a failed attach missed."""
    coresys.homeassistant.version = AwesomeVersion("2026.4.0")
    api = coresys.homeassistant.api
    container.show.return_value |= {
        "Id": "abc123",
        "Config": {"Env": [f"{SOCKET_ENV}/core/core.sock"]},
    }
    mock_ws_client = MagicMock()

    with patch(
        "supervisor.homeassistant.api.WSClient.connect",
        new_callable=AsyncMock,
        return_value=mock_ws_client,
    ) as mock_connect:
        try:
            assert await api.connect_websocket() is mock_ws_client
        finally:
            await api.close()

    mock_connect.assert_called_once()
    assert api.core_socket_path == coresys.config.path_run / "core" / "core.sock"


async def test_connect_websocket_unix(coresys: CoreSys):
    """Test connect_websocket uses WSClient.connect for Unix socket."""
    mock_ws_client = MagicMock()
    with (
        patch.object(
            type(coresys.homeassistant.api),
            "core_socket_path",
            Path("/run/os/core/core.sock"),
        ),
        patch(
            "supervisor.homeassistant.api.WSClient.connect",
            new_callable=AsyncMock,
            return_value=mock_ws_client,
        ) as mock_connect,
    ):
        try:
            result = await coresys.homeassistant.api.connect_websocket()
        finally:
            await coresys.homeassistant.api.close()

    assert result is mock_ws_client
    mock_connect.assert_called_once()


@pytest.mark.parametrize(
    ("use_unix_socket", "connect"),
    [
        pytest.param(True, "connect", id="unix"),
        pytest.param(False, "connect_with_auth", id="tcp"),
    ],
)
@pytest.mark.parametrize(("events", "not_running"), CONTAINER_STATE_CASES)
@pytest.mark.usefixtures("websession")
async def test_connect_websocket_connection_error(
    coresys: CoreSys,
    use_unix_socket: bool,
    connect: str,
    events: list[ContainerState],
    not_running: str | None,
):
    """Test a failed WebSocket connect names a stopped Core container as the cause."""
    api = coresys.homeassistant.api
    for state in events:
        await api.container_state_changed(core_state_event(state))

    with (
        patch.object(type(api), "use_unix_socket", use_unix_socket),
        patch.object(api, "_ensure_access_token", new_callable=AsyncMock),
        patch.object(api, "_access_token", "token"),
        patch(
            f"supervisor.homeassistant.api.WSClient.{connect}",
            new_callable=AsyncMock,
            side_effect=HomeAssistantWSConnectionError("Can't connect"),
        ),
        pytest.raises(
            HomeAssistantWSConnectionError, match=not_running or "Can't connect"
        ),
    ):
        await api.connect_websocket()


@pytest.mark.parametrize(("events", "not_running"), CONTAINER_STATE_CASES)
@pytest.mark.usefixtures("websession")
async def test_connect_websocket_tcp_token_fetch_error(
    coresys: CoreSys, events: list[ContainerState], not_running: str | None
):
    """Test a failed token fetch before a TCP connect raises a connection error."""
    api = coresys.homeassistant.api
    coresys.websession.post = MagicMock(
        side_effect=aiohttp.ClientConnectionError("connection refused")
    )
    for state in events:
        await api.container_state_changed(core_state_event(state))

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch(
            "supervisor.homeassistant.api.WSClient.connect_with_auth",
            new_callable=AsyncMock,
        ) as mock_connect,
        pytest.raises(
            HomeAssistantWSConnectionError, match=not_running or "connection refused"
        ),
    ):
        await api.connect_websocket()

    mock_connect.assert_not_called()


@pytest.mark.usefixtures("websession")
async def test_connect_websocket_tcp(coresys: CoreSys):
    """Test connect_websocket fetches token and connects with auth for TCP."""
    api = coresys.homeassistant.api
    mock_ws_client = MagicMock()

    # Mock the /auth/token endpoint to return a valid token
    token_resp = MockResponse()
    token_resp.json = AsyncMock(
        return_value={"access_token": "fresh_token", "expires_in": 1800}
    )
    coresys.websession.post = MagicMock(return_value=token_resp)

    with (
        patch.object(type(api), "use_unix_socket", False),
        patch(
            "supervisor.homeassistant.api.WSClient.connect_with_auth",
            new_callable=AsyncMock,
            return_value=mock_ws_client,
        ) as mock_connect,
    ):
        result = await api.connect_websocket()

    assert result is mock_ws_client
    # Verify token was fetched
    coresys.websession.post.assert_called_once()
    # Verify connect_with_auth was called with the fresh token
    mock_connect.assert_called_once()
    assert mock_connect.call_args.args[2] == "fresh_token"


# --- session_for_app ---


@pytest.mark.parametrize(
    ("core_version", "min_version"),
    [
        pytest.param("2027.1.0", "TBD", id="core-unreleased"),
        pytest.param("2026.12.0", "2027.1.0", id="core-too-old"),
        pytest.param("landingpage", "2027.1.0", id="landingpage"),
    ],
)
def test_session_for_app_supervisor_own(
    coresys: CoreSys,
    install_app_ssh: App,
    core_version: str,
    min_version: str,
):
    """Test apps' requests use Supervisor's own session below the version gate."""
    coresys.homeassistant.version = AwesomeVersion(core_version)

    with patch(
        "supervisor.homeassistant.const.CORE_APP_SOCKET_MIN_VERSION",
        AwesomeVersion(min_version),
    ):
        assert coresys.homeassistant.api.session_for_app(install_app_ssh) is None


@pytest.mark.parametrize(
    "homeassistant_api",
    [
        pytest.param(True, id="core-api"),
        # Access revoked after the proxy checked it, e.g. by a restore
        pytest.param(False, id="core-api-revoked"),
    ],
)
@pytest.mark.usefixtures("tmp_run_dir")
async def test_session_for_app(
    coresys: CoreSys, install_app_ssh: App, homeassistant_api: bool
):
    """Test an app's requests use a session on its own socket once Core binds it."""
    coresys.homeassistant.version = AwesomeVersion("2027.1.0")
    install_app_ssh.data["homeassistant_api"] = homeassistant_api
    api = coresys.homeassistant.api

    with patch(
        "supervisor.homeassistant.const.CORE_APP_SOCKET_MIN_VERSION",
        AwesomeVersion("2027.1.0"),
    ):
        session = api.session_for_app(install_app_ssh)
        try:
            assert isinstance(session.connector, aiohttp.UnixConnector)
            assert session.connector.path == str(
                coresys.config.path_run / "core" / "apps" / "local_ssh" / "core.sock"
            )
            assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
            assert session.headers[aiohttp.hdrs.USER_AGENT] == SERVER_SOFTWARE
            # pylint: disable-next=protected-access
            assert session._max_field_size == WEBSESSION_MAX_HEADER_SIZE
            # pylint: disable-next=protected-access
            assert session._max_line_size == WEBSESSION_MAX_HEADER_SIZE
            assert api.session_for_app(install_app_ssh) is session
        finally:
            await api.close()

    assert session.closed


@pytest.mark.usefixtures("tmp_run_dir")
async def test_app_session_requested_during_close(
    coresys: CoreSys, install_app_ssh: App
):
    """Test an app session requested while the sessions close stays tracked."""
    coresys.homeassistant.version = AwesomeVersion("2027.1.0")
    api = coresys.homeassistant.api
    await api.bind_container(core_container_metadata([f"{SOCKET_ENV}/core.sock"]))
    unix_session = api.session
    close_unix_session = unix_session.close
    sessions: list[aiohttp.ClientSession | None] = []

    async def close_with_concurrent_request() -> None:
        await close_unix_session()
        sessions.append(api.session_for_app(install_app_ssh))

    with (
        patch(
            "supervisor.homeassistant.const.CORE_APP_SOCKET_MIN_VERSION",
            AwesomeVersion("2027.1.0"),
        ),
        patch.object(unix_session, "close", side_effect=close_with_concurrent_request),
    ):
        old_session = api.session_for_app(install_app_ssh)
        await api.bind_container(None)
        new_session = api.session_for_app(install_app_ssh)

    assert old_session.closed
    assert new_session is sessions[0]
    assert not new_session.closed
    await api.close()
    assert new_session.closed


@pytest.mark.parametrize(
    ("state", "closed"),
    [
        pytest.param(ContainerState.STOPPED, True, id="stopped"),
        pytest.param(ContainerState.FAILED, True, id="failed"),
        pytest.param(ContainerState.RUNNING, False, id="running"),
    ],
)
@pytest.mark.usefixtures("tmp_run_dir")
async def test_app_sessions_closed_with_core(
    coresys: CoreSys, install_app_ssh: App, state: ContainerState, closed: bool
):
    """Test apps' sessions to Core are closed when Core stops."""
    coresys.homeassistant.version = AwesomeVersion("2027.1.0")
    api = coresys.homeassistant.api
    with patch(
        "supervisor.homeassistant.const.CORE_APP_SOCKET_MIN_VERSION",
        AwesomeVersion("2027.1.0"),
    ):
        session = api.session_for_app(install_app_ssh)

    try:
        await api.container_state_changed(core_state_event(state))
        assert session.closed is closed
    finally:
        await api.close()
