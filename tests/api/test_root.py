"""Test Supervisor API."""

# pylint: disable=protected-access
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient
import pytest

from supervisor.api.const import ATTR_AVAILABLE_UPDATES
from supervisor.coresys import CoreSys

from tests.const import TEST_ADDON_SLUG


async def test_api_info(api_client):
    """Test docker info api."""
    resp = await api_client.get("/info")
    result = await resp.json()

    assert result["data"]["supervisor"] == "9999.9.9.dev9999"
    assert result["data"]["docker"] == "1.0.0"
    assert result["data"]["supported"] is True
    assert result["data"]["channel"] == "stable"
    assert result["data"]["logging"] == "info"
    assert result["data"]["timezone"] == "Etc/UTC"


async def test_api_available_updates(
    install_app_ssh,
    api_client,
    coresys: CoreSys,
):
    """Test available_updates."""
    installed_app = coresys.apps.get(TEST_ADDON_SLUG)
    installed_app.persist["version"] = "1.2.3"

    async def available_updates():
        return (await (await api_client.get("/available_updates")).json())["data"][
            ATTR_AVAILABLE_UPDATES
        ]

    updates = await available_updates()
    assert len(updates) == 1
    assert updates[-1] == {
        "icon": None,
        "name": "Terminal & SSH",
        "panel_path": "/update-available/local_ssh",
        "update_type": "addon",
        "version_latest": "9.2.1",
    }

    coresys.updater._data["hassos_unrestricted"] = "321"
    coresys.os._version = "123"
    updates = await available_updates()
    assert len(updates) == 2
    assert updates[0] == {
        "panel_path": "/update-available/os",
        "update_type": "os",
        "version_latest": "321",
    }

    coresys.updater._data["homeassistant"] = "321"
    coresys.homeassistant.version = "123"
    updates = await available_updates()
    assert len(updates) == 3
    assert updates[0] == {
        "panel_path": "/update-available/core",
        "update_type": "core",
        "version_latest": "321",
    }


async def test_api_refresh_updates(api_client, coresys: CoreSys):
    """Test docker info api."""

    coresys.updater.reload = AsyncMock()
    coresys.store.reload = AsyncMock()

    resp = await api_client.post("/refresh_updates")
    assert resp.status == 200

    assert coresys.updater.reload.called
    assert coresys.store.reload.called


@pytest.mark.parametrize(
    ("body", "auto_update_supervisor"),
    [
        pytest.param(None, True, id="no-body"),
        pytest.param({"auto_update_supervisor": True}, True, id="auto-update"),
        pytest.param({"auto_update_supervisor": False}, False, id="no-auto-update"),
    ],
)
async def test_api_reload_updates_auto_update_supervisor(
    coresys: CoreSys,
    api_client: TestClient,
    body: dict[str, bool] | None,
    auto_update_supervisor: bool,
) -> None:
    """Test reload updates passes on whether to auto update Supervisor."""
    with patch.object(type(coresys.updater), "reload") as reload:
        resp = await api_client.post("/reload_updates", json=body)

    assert resp.status == 200
    reload.assert_awaited_once_with(auto_update_supervisor=auto_update_supervisor)


async def test_api_reload_updates(
    coresys: CoreSys,
    api_client: TestClient,
):
    """Test reload updates."""
    with (
        patch(
            "supervisor.updater.Updater.fetch_data", AsyncMock(return_value=None)
        ) as fetch_data,
    ):
        resp = await api_client.post("/reload_updates")

        fetch_data.assert_called_once_with()

    assert resp.status == 200
