"""Test network API."""

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient
from dbus_fast import Variant
import pytest

from supervisor.const import DOCKER_IPV4_NETWORK_MASK, DOCKER_NETWORK
from supervisor.coresys import CoreSys
from supervisor.dbus.const import DeviceType
from supervisor.dbus.network.interface import NetworkInterface
from supervisor.host.configuration import Interface, WifiConfig
from supervisor.host.const import AuthMethod, WifiMode

from tests.common import API_RECORD_DIR_ENV
from tests.const import (
    TEST_INTERFACE_ETH_MAC,
    TEST_INTERFACE_ETH_NAME,
    TEST_INTERFACE_WLAN_NAME,
)
from tests.dbus_service_mocks.base import DBusServiceMock
from tests.dbus_service_mocks.network_connection_settings import (
    ConnectionSettings as ConnectionSettingsService,
)
from tests.dbus_service_mocks.network_manager import (
    NetworkManager as NetworkManagerService,
)
from tests.dbus_service_mocks.network_settings import Settings as SettingsService


async def test_api_network_info(api_client: TestClient, coresys: CoreSys):
    """Test network manager api."""
    resp = await api_client.get("/network/info")
    result = await resp.json()
    assert TEST_INTERFACE_ETH_NAME in (
        inet["interface"] for inet in result["data"]["interfaces"]
    )
    assert TEST_INTERFACE_WLAN_NAME in (
        inet["interface"] for inet in result["data"]["interfaces"]
    )

    for interface in result["data"]["interfaces"]:
        if interface["interface"] == TEST_INTERFACE_ETH_NAME:
            assert interface["primary"]
            assert interface["ipv4"]["gateway"] == "192.168.2.1"
            assert interface["mac"] == "AA:BB:CC:DD:EE:FF"
        if interface["interface"] == TEST_INTERFACE_WLAN_NAME:
            assert not interface["primary"]
            assert interface["mac"] == "FF:EE:DD:CC:BB:AA"
            assert interface["ipv4"] == {
                "address": [],
                "gateway": None,
                "route_metric": None,
                "method": "disabled",
                "nameservers": [],
                "ready": False,
            }
            assert interface["ipv6"] == {
                "addr_gen_mode": "default",
                "address": [],
                "gateway": None,
                "route_metric": None,
                "ip6_privacy": "default",
                "method": "disabled",
                "nameservers": [],
                "ready": False,
            }

    assert result["data"]["docker"]["interface"] == DOCKER_NETWORK
    assert result["data"]["docker"]["address"] == str(DOCKER_IPV4_NETWORK_MASK)
    assert result["data"]["docker"]["dns"] == str(coresys.docker.network.dns)
    assert result["data"]["docker"]["gateway"] == str(coresys.docker.network.gateway)


@pytest.mark.parametrize(
    "interface_id", ["default", TEST_INTERFACE_ETH_NAME, TEST_INTERFACE_ETH_MAC]
)
async def test_api_network_interface_info(api_client: TestClient, interface_id: str):
    """Test network manager api."""
    resp = await api_client.get(f"/network/interface/{interface_id}/info")
    result = await resp.json()
    assert result["data"]["ipv4"]["address"][-1] == "192.168.2.148/24"
    assert result["data"]["ipv4"]["gateway"] == "192.168.2.1"
    assert result["data"]["ipv4"]["nameservers"] == ["192.168.2.2"]
    assert result["data"]["ipv4"]["ready"] is True
    assert (
        result["data"]["ipv6"]["address"][0] == "2a03:169:3df5:0:6be9:2588:b26a:a679/64"
    )
    assert result["data"]["ipv6"]["address"][1] == "2a03:169:3df5::2f1/128"
    assert result["data"]["ipv6"]["gateway"] == "fe80::da58:d7ff:fe00:9c69"
    assert result["data"]["ipv6"]["nameservers"] == [
        "2001:1620:2777:1::10",
        "2001:1620:2777:2::20",
    ]
    assert result["data"]["ipv6"]["ready"] is True
    assert result["data"]["interface"] == TEST_INTERFACE_ETH_NAME
    assert result["data"]["mdns"] == "announce"
    assert result["data"]["llmnr"] == "announce"


@pytest.mark.parametrize(
    "interface_id", [TEST_INTERFACE_ETH_NAME, TEST_INTERFACE_ETH_MAC]
)
async def test_api_network_interface_update_mac_or_name(
    api_client: TestClient,
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    interface_id: str,
):
    """Test network manager API update with name or MAC address."""
    network_manager_service.CheckConnectivity.calls.clear()
    connection_settings_service.Update.calls.clear()
    assert coresys.dbus.network.get(interface_id).settings.ipv4.method == "auto"

    resp = await api_client.post(
        f"/network/interface/{interface_id}/update",
        json={
            "ipv4": {
                "method": "static",
                "nameservers": ["1.1.1.1"],
                "address": ["192.168.2.148/24"],
                "gateway": "192.168.1.1",
            }
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert network_manager_service.CheckConnectivity.calls == [()]
    assert len(connection_settings_service.Update.calls) == 1

    await connection_settings_service.ping()
    assert (
        coresys.dbus.network.get(TEST_INTERFACE_ETH_NAME).settings.ipv4.method
        == "manual"
    )


async def test_api_network_interface_update_ethernet(
    api_client: TestClient,
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
):
    """Test network manager API update with name or MAC address."""
    network_manager_service.CheckConnectivity.calls.clear()
    connection_settings_service.Update.calls.clear()

    # Full static configuration (represents frontend static config)
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={
            "ipv4": {
                "method": "static",
                "nameservers": ["1.1.1.1"],
                "address": ["192.168.2.148/24"],
                "gateway": "192.168.2.1",
            }
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert network_manager_service.CheckConnectivity.calls == [()]
    assert len(connection_settings_service.Update.calls) == 1
    settings = connection_settings_service.Update.calls[0][0]

    assert "ipv4" in settings
    assert settings["ipv4"]["method"] == Variant("s", "manual")
    assert settings["ipv4"]["address-data"] == Variant(
        "aa{sv}",
        [{"address": Variant("s", "192.168.2.148"), "prefix": Variant("u", 24)}],
    )
    assert settings["ipv4"]["dns"] == Variant("au", [16843009])
    assert settings["ipv4"]["gateway"] == Variant("s", "192.168.2.1")

    # Partial static configuration, clears other settings (e.g. by CLI)
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={
            "ipv4": {
                "method": "static",
                "address": ["192.168.2.149/24"],
            }
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert len(connection_settings_service.Update.calls) == 2
    settings = connection_settings_service.Update.calls[1][0]

    assert "ipv4" in settings
    assert settings["ipv4"]["method"] == Variant("s", "manual")
    assert settings["ipv4"]["address-data"] == Variant(
        "aa{sv}",
        [{"address": Variant("s", "192.168.2.149"), "prefix": Variant("u", 24)}],
    )
    assert "dns" not in settings["ipv4"]
    assert "gateway" not in settings["ipv4"]

    # Auto configuration, clears all settings (represents frontend auto config)
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={
            "ipv4": {
                "method": "auto",
                "nameservers": ["8.8.8.8"],
            }
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert len(connection_settings_service.Update.calls) == 3
    settings = connection_settings_service.Update.calls[2][0]

    # Validate network update to auto clears address, DNS and gateway settings
    assert "ipv4" in settings
    assert settings["ipv4"]["method"] == Variant("s", "auto")
    assert "address-data" not in settings["ipv4"]
    assert "addresses" not in settings["ipv4"]
    assert "dns-data" not in settings["ipv4"]
    assert settings["ipv4"]["dns"] == Variant("au", [134744072])
    assert "gateway" not in settings["ipv4"]

    # Update route metric
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={
            "ipv4": {
                "route_metric": 100,
            }
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert len(connection_settings_service.Update.calls) == 4
    settings = connection_settings_service.Update.calls[3][0]

    assert "ipv4" in settings
    assert "route-metric" in settings["ipv4"]
    assert settings["ipv4"]["route-metric"] == Variant("i", 100)


async def test_api_network_interface_update_wifi(
    api_client: TestClient,
):
    """Test network interface WiFi API."""
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_WLAN_NAME}/update",
        json={
            "enabled": True,
            "ipv4": {
                "method": "static",
                "nameservers": ["1.1.1.1"],
                "address": ["192.168.2.148/24"],
                "gateway": "192.168.1.1",
            },
            "wifi": {"ssid": "MY_TEST", "auth": "wpa-psk", "psk": "myWifiPassword"},
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"


async def test_api_network_interface_update_wifi_error(
    api_client: TestClient,
):
    """Test network interface WiFi API error handling."""
    # Simulate frontend WiFi interface edit where the user did not select
    # a WiFi SSID.
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_WLAN_NAME}/update",
        json={
            "enabled": True,
            "ipv4": {
                "method": "auto",
            },
            "ipv6": {
                "method": "auto",
            },
        },
    )
    result = await resp.json()
    assert result["result"] == "error"
    assert (
        result["message"]
        == "Can't create config and activate wlan0. Check Supervisor logs for details"
    )
    assert result["error_key"] == "host_network_create_config_error"


async def test_api_network_interface_update_mdns(
    api_client: TestClient,
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
):
    """Test network manager API update with mDNS/LLMNR mode."""
    network_manager_service.CheckConnectivity.calls.clear()
    connection_settings_service.Update.calls.clear()

    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={
            "mdns": "resolve",
            "llmnr": "off",
        },
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert len(connection_settings_service.Update.calls) == 1
    settings = connection_settings_service.Update.calls[0][0]

    assert "connection" in settings
    assert settings["connection"]["mdns"] == Variant("i", 1)
    assert settings["connection"]["llmnr"] == Variant("i", 0)


async def test_api_network_interface_update_remove(
    api_client: TestClient,
):
    """Test network manager api."""
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={"enabled": False},
    )
    result = await resp.json()
    assert result["result"] == "ok"


async def test_api_network_interface_info_invalid(
    api_client: TestClient,
):
    """Test network manager api."""
    resp = await api_client.get("/network/interface/invalid/info")
    result = await resp.json()

    assert result["message"]
    assert result["result"] == "error"


async def test_api_network_interface_update_invalid(
    api_client: TestClient,
):
    """Test network manager api."""
    resp = await api_client.post("/network/interface/invalid/update", json={})
    result = await resp.json()
    assert result["message"] == "Interface invalid does not exist"

    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update", json={}
    )
    result = await resp.json()
    assert result["message"] == "You need to supply at least one option to update"

    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={"ipv4": {"nameservers": "1.1.1.1"}},
    )
    result = await resp.json()
    assert (
        result["message"]
        == "expected a list for dictionary value @ data['ipv4']['nameservers']. Got '1.1.1.1'"
    )

    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={"ipv4": {"gateway": "invalid"}},
    )
    result = await resp.json()
    assert (
        result["message"]
        == "expected IPv4Address for dictionary value @ data['ipv4']['gateway']. Got 'invalid'"
    )

    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={"ipv6": {"gateway": "invalid"}},
    )
    result = await resp.json()
    assert (
        result["message"]
        == "expected IPv6Address for dictionary value @ data['ipv6']['gateway']. Got 'invalid'"
    )


async def test_api_network_wireless_scan(
    api_client: TestClient,
):
    """Test network manager api."""
    with patch("asyncio.sleep", return_value=AsyncMock()):
        resp = await api_client.get(
            f"/network/interface/{TEST_INTERFACE_WLAN_NAME}/accesspoints"
        )
    result = await resp.json()

    assert [ap["ssid"] for ap in result["data"]["accesspoints"]] == [
        "UPC4814466",
        "VQ@35(55720",
    ]
    assert [ap["signal"] for ap in result["data"]["accesspoints"]] == [47, 63]


async def test_api_network_reload(
    api_client_with_prefix: tuple[TestClient, str],
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
):
    """Test network manager reload api."""
    api_client, prefix = api_client_with_prefix
    network_manager_service.CheckConnectivity.calls.clear()
    resp = await api_client.post(f"{prefix}/network/reload")
    result = await resp.json()

    assert result["result"] == "ok"
    # Check that we forced NM to do an immediate connectivity check
    assert network_manager_service.CheckConnectivity.calls == [()]


@pytest.mark.parametrize(
    "vlan",
    [
        pytest.param(1, id="vlan"),
        pytest.param(0, id="priority-tagging"),
    ],
)
async def test_api_network_vlan(
    api_client: TestClient,
    coresys: CoreSys,
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    vlan: int,
):
    """Test creating a vlan."""
    settings_service: SettingsService = network_manager_services["network_settings"]
    settings_service.AddConnection.calls.clear()
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/vlan/{vlan}",
        json={"ipv4": {"method": "auto"}, "llmnr": "off"},
    )
    result = await resp.json()
    assert result["result"] == "ok"
    assert len(settings_service.AddConnection.calls) == 1

    connection = settings_service.AddConnection.calls[0][0]
    assert "uuid" in connection["connection"]
    assert connection["connection"] == {
        "id": Variant("s", f"Supervisor eth0.{vlan}"),
        "type": Variant("s", "vlan"),
        "mdns": Variant("i", -1),  # Default mode
        "llmnr": Variant("i", 0),
        "autoconnect": Variant("b", True),
        "uuid": connection["connection"]["uuid"],
    }
    assert connection["ipv4"] == {"method": Variant("s", "auto")}
    assert connection["ipv6"] == {"method": Variant("s", "auto")}
    assert connection["vlan"] == {
        "id": Variant("u", vlan),
        "flags": Variant("u", 1),
        "parent": Variant("s", "0c23631e-2118-355c-bbb0-8943229cb0d6"),
    }

    # Check if trying to recreate an existing VLAN raises an exception
    result = await resp.json()
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/vlan/10",
        json={"ipv4": {"method": "auto"}},
    )
    result = await resp.json()
    assert result["result"] == "error"
    assert len(settings_service.AddConnection.calls) == 1


@pytest.mark.parametrize(
    "vlan",
    [
        pytest.param("abc", id="not-a-number"),
        pytest.param("1.5", id="float"),
        pytest.param("4095", id="reserved-4095"),
        pytest.param("-1", id="negative"),
    ],
)
async def test_api_network_vlan_invalid_id(
    api_client: TestClient,
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    vlan: str,
):
    """Test creating a vlan with an invalid id returns a client error."""
    settings_service: SettingsService = network_manager_services["network_settings"]
    settings_service.AddConnection.calls.clear()
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/vlan/{vlan}",
        json={"ipv4": {"method": "auto"}},
    )
    assert resp.status == 400
    body = await resp.json()
    assert body["message"] == f"Invalid VLAN ID {vlan}, must be between 0 and 4094"
    assert settings_service.AddConnection.calls == []


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("get", "/network/interface/bad/info"),
        ("post", "/network/interface/bad/update"),
        ("get", "/network/interface/bad/accesspoints"),
        ("post", "/network/interface/bad/vlan/1"),
    ],
)
async def test_network_interface_not_found(
    api_client: TestClient, method: str, url: str
):
    """Test network interface not found error."""
    resp = await api_client.request(method, url)
    assert resp.status == 404
    body = await resp.json()
    assert body["message"] == "Interface bad does not exist"


@pytest.mark.parametrize(
    ("update", "expected_ssid"),
    [
        pytest.param(
            {"enabled": True, "ipv4": {"method": "auto"}},
            b"Caf\xe9",
            id="ipv4_only_keeps_ssid",
        ),
        pytest.param(
            {"enabled": True, "wifi": {"ssid": "Caf�"}},
            b"Caf\xe9",
            id="echoed_ssid_keeps_ssid",
        ),
        pytest.param(
            {"enabled": True, "wifi": {"ssid": "Café"}},
            "Café".encode(),
            id="new_ssid_as_utf8",
        ),
    ],
)
async def test_api_network_interface_update_non_utf8_ssid(
    api_client: TestClient,
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    update: dict[str, Any],
    expected_ssid: bytes,
):
    """Test a stored non-UTF-8 SSID is only replaced when a new one is supplied."""
    network_manager_service.AddAndActivateConnection.calls.clear()
    resolved = await coresys.host.network.get_with_config(TEST_INTERFACE_WLAN_NAME)
    resolved.interface.wifi = WifiConfig(
        WifiMode.INFRASTRUCTURE, b"Caf\xe9", AuthMethod.OPEN, None, None
    )

    with (
        patch.object(coresys.host.network, "get", return_value=resolved.interface),
        patch.object(
            coresys.host.network, "get_with_config", AsyncMock(return_value=resolved)
        ),
    ):
        resp = await api_client.post(
            f"/network/interface/{TEST_INTERFACE_WLAN_NAME}/update", json=update
        )
    result = await resp.json()
    assert result["result"] == "ok", result

    assert len(network_manager_service.AddAndActivateConnection.calls) == 1
    settings = network_manager_service.AddAndActivateConnection.calls[0][0]
    assert settings["802-11-wireless"]["ssid"] == Variant("ay", expected_ssid)


@pytest.fixture(name="unsupported_auth_wifi")
def fixture_unsupported_auth_wifi() -> Generator[None]:
    """Report a stored wifi profile with an unsupported auth method."""

    def map_nm_wifi(inet: NetworkInterface, _: Any) -> WifiConfig | None:
        if inet.type != DeviceType.WIRELESS:
            return None
        return WifiConfig(
            mode=WifiMode.INFRASTRUCTURE,
            ssid=b"EnterpriseNetwork",
            auth=AuthMethod.UNSUPPORTED,
            psk=None,
            signal=80,
        )

    with patch.object(Interface, "_map_nm_wifi", side_effect=map_nm_wifi):
        yield


@pytest.mark.parametrize(
    "user_agent",
    [
        pytest.param("AioHASupervisor/0.11.0", id="old_client_library"),
        pytest.param("AioHASupervisor/0.11.0 Python/3.14", id="client_library_suffix"),
    ],
)
@pytest.mark.usefixtures("unsupported_auth_wifi")
async def test_api_network_info_hides_unknown_wifi_auth_from_old_client(
    api_client: TestClient, user_agent: str
):
    """Test wifi with an auth method old client libraries cannot parse is hidden."""
    headers = {"User-Agent": user_agent}

    resp = await api_client.get("/network/info", headers=headers)
    result = await resp.json()
    interfaces = {inet["interface"]: inet for inet in result["data"]["interfaces"]}
    assert interfaces[TEST_INTERFACE_WLAN_NAME]["wifi"] is None

    resp = await api_client.get(
        f"/network/interface/{TEST_INTERFACE_WLAN_NAME}/info", headers=headers
    )
    result = await resp.json()
    assert result["data"]["wifi"] is None


@pytest.mark.parametrize(
    "request_kwargs",
    [
        pytest.param(
            {"headers": {"User-Agent": "AioHASupervisor/0.12.0"}}, id="client_library"
        ),
        pytest.param(
            {"headers": {"User-Agent": "AioHASupervisor/0.0.0"}},
            id="dev_client_library",
        ),
        pytest.param(
            {"headers": {"User-Agent": "AioHASupervisor/wat"}}, id="invalid_version"
        ),
        pytest.param(
            {"headers": {"User-Agent": "HomeAssistant/2026.10.0"}}, id="other_client"
        ),
        pytest.param({"skip_auto_headers": ["User-Agent"]}, id="no_user_agent"),
    ],
)
@pytest.mark.usefixtures("unsupported_auth_wifi")
async def test_api_network_info_unknown_wifi_auth(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    request_kwargs: dict[str, Any],
):
    """Test wifi with an auth method unknown to old client libraries is reported."""
    # Released client libraries cannot parse these responses and never get
    # them, keep them out of the records replayed by their compat check.
    monkeypatch.delenv(API_RECORD_DIR_ENV, raising=False)

    resp = await api_client.get("/network/info", **request_kwargs)
    result = await resp.json()
    interfaces = {inet["interface"]: inet for inet in result["data"]["interfaces"]}
    assert interfaces[TEST_INTERFACE_WLAN_NAME]["wifi"]["auth"] == "unsupported"

    resp = await api_client.get(
        f"/network/interface/{TEST_INTERFACE_WLAN_NAME}/info", **request_kwargs
    )
    result = await resp.json()
    assert result["data"]["wifi"] == {
        "mode": "infrastructure",
        "auth": "unsupported",
        "ssid": "EnterpriseNetwork",
        "signal": 80,
    }


async def test_api_network_interface_info_unsupported_method(
    api_client: TestClient,
    coresys: CoreSys,
    connection_settings_service: ConnectionSettingsService,
):
    """Test v1 reports a method Supervisor can't write as disabled, as before."""
    connection_settings_service.settings["ipv4"]["method"] = Variant("s", "shared")
    await coresys.dbus.network.get(TEST_INTERFACE_ETH_NAME).settings.reload()
    await coresys.host.network.update()

    resp = await api_client.get(f"/network/interface/{TEST_INTERFACE_ETH_NAME}/info")
    result = await resp.json()
    assert result["data"]["ipv4"]["method"] == "disabled"
    assert "supervisor_managed" not in result["data"]


async def test_api_network_interface_update_unsupported_method_rejected(
    api_client: TestClient,
):
    """Test v1 refuses to write the unsupported method."""
    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={"ipv4": {"method": "unsupported"}},
    )
    assert resp.status == 400
    result = await resp.json()
    assert "method unsupported is read-only and cannot be set" in result["message"]


async def test_api_network_interface_update_keeps_unsupported_method(
    api_client: TestClient,
    coresys: CoreSys,
    connection_settings_service: ConnectionSettingsService,
):
    """Test a v1 update of one family leaves the other's unsupported method alone."""
    connection_settings_service.settings["ipv4"]["method"] = Variant("s", "shared")
    await coresys.dbus.network.get(TEST_INTERFACE_ETH_NAME).settings.reload()
    await coresys.host.network.update()
    connection_settings_service.Update.calls.clear()

    resp = await api_client.post(
        f"/network/interface/{TEST_INTERFACE_ETH_NAME}/update",
        json={"ipv6": {"method": "auto"}},
    )
    assert resp.status == 200, await resp.text()

    assert len(connection_settings_service.Update.calls) == 1
    assert connection_settings_service.settings["ipv4"]["method"] == Variant(
        "s", "shared"
    )
