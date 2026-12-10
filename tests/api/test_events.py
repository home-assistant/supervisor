"""Test the Supervisor event stream API."""

from typing import Any

from aiohttp.test_utils import TestClient
import pytest

from supervisor.apps.app import App
from supervisor.const import CoreState, FeatureFlag
from supervisor.coresys import CoreSys
from supervisor.homeassistant.const import WSEvent
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue

from tests.const import TEST_ADDON_SLUG


async def test_events_not_in_v1(api_client: TestClient):
    """Test the event stream is not part of the v1 API."""
    resp = await api_client.get("/events")
    assert resp.status == 404


@pytest.mark.parametrize("api_client_v2", [TEST_ADDON_SLUG], indirect=True)
@pytest.mark.usefixtures("install_app_ssh")
async def test_events_only_for_core(api_client_v2: TestClient, coresys: CoreSys):
    """Test an app is refused the event stream and never listens for events."""
    await coresys.core.set_state(CoreState.RUNNING)

    resp = await api_client_v2.get("/v2/events")

    assert resp.status == 401
    assert not coresys.bus._listeners.get("supervisor_event")  # pylint: disable=protected-access


@pytest.mark.parametrize(
    "websocket_v2_api",
    [pytest.param(False, id="legacy_core"), pytest.param(True, id="v2_core")],
)
async def test_events_app_status(
    api_client_v2: TestClient,
    coresys: CoreSys,
    install_app_ssh: App,
    websocket_v2_api: bool,
):
    """Test the event stream sends the app status however Core gets its events."""
    coresys.config.set_feature_flag(
        FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, websocket_v2_api
    )
    await coresys.core.set_state(CoreState.RUNNING)

    async with api_client_v2.ws_connect("/v2/events") as ws:
        install_app_ssh.watchdog = True
        install_app_ssh.publish_status()

        message = await ws.receive_json(timeout=1)

    assert message == {"event": "app"} | install_app_ssh.status
    assert message["watchdog"] is True


async def test_events_job_has_current_name(api_client_v2: TestClient, coresys: CoreSys):
    """Test the event stream sends jobs without the legacy name mapping."""
    await coresys.core.set_state(CoreState.RUNNING)

    async with api_client_v2.ws_connect("/v2/events") as ws:
        job = coresys.jobs.new_job("app_manager_update", reference="local_ssh")
        job.progress = 50

        message = await ws.receive_json(timeout=1)

    assert message["event"] == "job"
    assert message["data"]["name"] == "app_manager_update"
    assert message["data"]["reference"] == "local_ssh"
    assert message["data"]["progress"] == 50


async def test_events_issue_has_current_type(
    api_client_v2: TestClient, coresys: CoreSys
):
    """Test the event stream sends issues without the legacy type mapping."""
    await coresys.core.set_state(CoreState.RUNNING)

    async with api_client_v2.ws_connect("/v2/events") as ws:
        coresys.resolution.add_issue(
            Issue(IssueType.DEPRECATED_APP, ContextType.ADDON, reference="local_ssh")
        )

        message = await ws.receive_json(timeout=1)

    assert message["event"] == "issue_changed"
    assert message["data"]["type"] == "deprecated_app"
    assert message["data"]["suggestions"] == []


async def test_events_keeps_order_and_stops_after_disconnect(
    api_client_v2: TestClient, coresys: CoreSys
):
    """Test events arrive in order and a closed client no longer listens."""
    await coresys.core.set_state(CoreState.RUNNING)
    websocket = coresys.homeassistant.websocket
    received: list[dict[str, Any]] = []

    async with api_client_v2.ws_connect("/v2/events") as ws:
        for number in range(3):
            websocket.supervisor_event(WSEvent.STORE_RELOADED, {"number": number})
        received.extend([await ws.receive_json(timeout=1) for _ in range(3)])

    assert received == [
        {"event": "store_reloaded", "data": {"number": number}} for number in range(3)
    ]

    # The handler removes its listener once it sees the close
    await api_client_v2.get("/v2/supervisor/ping")
    assert not coresys.bus._listeners.get("supervisor_event")  # pylint: disable=protected-access
