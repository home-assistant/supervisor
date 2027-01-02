"""Test network manager."""

import asyncio
from collections.abc import AsyncGenerator
from ipaddress import IPv4Address, IPv6Address
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from dbus_fast import DBusError, Variant
import pytest

from supervisor.const import CoreState
from supervisor.coresys import CoreSys
from supervisor.dbus.const import ConnectionState, InterfaceMethod
from supervisor.dbus.network.connection import NetworkConnection
from supervisor.dbus.network.setting import (
    CONF_ATTR_802_WIRELESS_SECURITY,
    CONF_ATTR_802_WIRELESS_SECURITY_PSK,
)
from supervisor.dbus.network.setting.generate import get_connection_from_interface
from supervisor.exceptions import (
    DBusNotConnectedError,
    HassioError,
    HostNetworkActivationFailedError,
    HostNetworkError,
    HostNetworkUpdateConfigError,
    HostNetworkWifiSsidInvalidError,
    HostNetworkWifiSsidUnresolvedError,
    HostNotSupportedError,
)
from supervisor.homeassistant.const import WSEvent, WSType
from supervisor.host.configuration import Interface, WifiConfig
from supervisor.host.const import AuthMethod, MulticastDnsMode, WifiMode

from tests.dbus_service_mocks.base import DBusServiceMock
from tests.dbus_service_mocks.network_active_connection import (
    ActiveConnection as ActiveConnectionService,
)
from tests.dbus_service_mocks.network_connection_settings import (
    SETTINGS_1_FIXTURE,
    ConnectionSettings as ConnectionSettingsService,
)
from tests.dbus_service_mocks.network_device import Device as DeviceService
from tests.dbus_service_mocks.network_device_wireless import (
    DeviceWireless as DeviceWirelessService,
)
from tests.dbus_service_mocks.network_dns_manager import DnsManager as DnsManagerService
from tests.dbus_service_mocks.network_manager import (
    NetworkManager as NetworkManagerService,
)


@pytest.fixture(name="wireless_service")
async def fixture_wireless_service(
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
) -> DeviceWirelessService:
    """Return mock device wireless service."""
    return network_manager_services["network_device_wireless"]


@pytest.fixture(name="device_eth0_service")
async def fixture_device_eth0_service(
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
) -> DeviceService:
    """Return mock device eth0 service."""
    return network_manager_services["network_device"][
        "/org/freedesktop/NetworkManager/Devices/1"
    ]


@pytest.fixture(name="device_wlan0_service")
async def fixture_device_wlan0_service(
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
) -> DeviceService:
    """Return mock device wlan0 service."""
    return network_manager_services["network_device"][
        "/org/freedesktop/NetworkManager/Devices/3"
    ]


@pytest.fixture(name="activated_connections")
async def fixture_activated_connections(
    coresys: CoreSys,
) -> AsyncGenerator[list[NetworkConnection]]:
    """Record active connections returned by NetworkManager activation calls."""
    activated: list[NetworkConnection] = []
    network = coresys.dbus.network
    activate_connection = network.activate_connection
    add_and_activate_connection = network.add_and_activate_connection

    async def _activate_connection(*args: Any) -> NetworkConnection:
        con = await activate_connection(*args)
        activated.append(con)
        return con

    async def _add_and_activate_connection(*args: Any) -> tuple[Any, NetworkConnection]:
        settings, con = await add_and_activate_connection(*args)
        activated.append(con)
        return settings, con

    with (
        patch.object(network, "activate_connection", new=_activate_connection),
        patch.object(
            network, "add_and_activate_connection", new=_add_and_activate_connection
        ),
    ):
        yield activated


def _assert_connection_shut_down(con: NetworkConnection) -> None:
    """Assert an activated connection and its child objects are shut down."""
    assert con.is_shutdown
    assert not con.is_connected
    assert con.settings.is_shutdown
    assert con.ipv4.is_shutdown
    assert con.ipv6.is_shutdown


async def test_load(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test network manager load."""
    network_manager_service.ActivateConnection.calls.clear()
    network_manager_service.CheckConnectivity.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    await coresys.host.network.load()

    assert coresys.host.network.connectivity is True

    assert len(coresys.host.network.dns_servers) == 1
    assert str(coresys.host.network.dns_servers[0]) == "192.168.30.1"

    assert len(coresys.host.network.interfaces) == 3
    name_dict = {intr.name: intr for intr in coresys.host.network.interfaces}
    assert "eth0" in name_dict
    assert name_dict["eth0"].mac == "AA:BB:CC:DD:EE:FF"
    assert name_dict["eth0"].enabled is True
    assert name_dict["eth0"].ipv4.gateway == IPv4Address("192.168.2.1")
    assert name_dict["eth0"].ipv4.ready is True
    assert name_dict["eth0"].ipv4setting.method == InterfaceMethod.AUTO
    assert name_dict["eth0"].ipv4setting.address == []
    assert name_dict["eth0"].ipv4setting.gateway is None
    assert name_dict["eth0"].ipv4setting.nameservers == [IPv4Address("192.168.2.1")]
    assert name_dict["eth0"].ipv6.gateway == IPv6Address("fe80::da58:d7ff:fe00:9c69")
    assert name_dict["eth0"].ipv6.ready is True
    assert name_dict["eth0"].ipv6setting.method == InterfaceMethod.AUTO
    assert name_dict["eth0"].ipv6setting.address == []
    assert name_dict["eth0"].ipv6setting.gateway is None
    assert name_dict["eth0"].ipv6setting.nameservers == [
        IPv6Address("2001:4860:4860::8888")
    ]
    assert "wlan0" in name_dict
    assert name_dict["wlan0"].enabled is False

    assert connection_settings_service.settings["ipv4"]["method"].value == "auto"
    assert connection_settings_service.settings["ipv4"]["address-data"] == Variant(
        "aa{sv}", []
    )
    assert "gateway" not in connection_settings_service.settings["ipv4"]
    assert connection_settings_service.settings["ipv4"]["dns"] == Variant(
        "au", [16951488]
    )
    assert connection_settings_service.settings["ipv6"]["method"].value == "auto"
    assert connection_settings_service.settings["ipv6"]["address-data"] == Variant(
        "aa{sv}", []
    )
    assert "gateway" not in connection_settings_service.settings["ipv6"]
    assert connection_settings_service.settings["ipv6"]["dns"] == Variant(
        "aay", [bytearray(b" \x01H`H`\x00\x00\x00\x00\x00\x00\x00\x00\x88\x88")]
    )
    assert "eth0.10" in name_dict
    assert name_dict["eth0.10"].enabled is True

    # The profiles changed (Supervisor defaults applied) with the connections
    # active, so the settings are reapplied in place without re-activation
    assert len(device_eth0_service.Reapply.calls) == 2
    assert (
        "/org/freedesktop/NetworkManager/Devices/1",
        {},
        0,
        0,
    ) in device_eth0_service.Reapply.calls
    assert (
        "/org/freedesktop/NetworkManager/Devices/38",
        {},
        0,
        0,
    ) in device_eth0_service.Reapply.calls
    assert network_manager_service.ActivateConnection.calls == []
    assert network_manager_service.CheckConnectivity.calls == []


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(ConnectionState.ACTIVATED, id="activated"),
        pytest.param(ConnectionState.ACTIVATING, id="activating"),
    ],
)
async def test_load_unchanged_settings_skips_activation(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    active_connection_service: ActiveConnectionService,
    device_eth0_service: DeviceService,
    state: ConnectionState,
):
    """Test load does not touch connections when settings are unchanged."""
    # First load updates the profiles to Supervisor defaults and applies them
    await coresys.host.network.load()

    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    active_connection_service.emit_properties_changed({"State": state})
    await active_connection_service.ping()

    # Profiles now match what Supervisor generates, nothing to apply
    await coresys.host.network.load()
    assert network_manager_service.ActivateConnection.calls == []
    assert device_eth0_service.Reapply.calls == []


async def test_load_outdated_settings_reapplies(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test load applies an out of date profile in place."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    # Simulate a profile predating a change of Supervisor defaults
    connection_settings_service.settings["connection"]["id"] = Variant(
        "s", "Wired connection 1"
    )
    await coresys.dbus.network.get("eth0").settings.reload()

    await coresys.host.network.load()
    assert device_eth0_service.Reapply.calls == [
        ("/org/freedesktop/NetworkManager/Devices/1", {}, 0, 0)
    ]
    assert network_manager_service.ActivateConnection.calls == []


@pytest.mark.parametrize(
    ("sections", "auth"),
    [
        pytest.param({}, AuthMethod.OPEN, id="open"),
        pytest.param(
            {
                "802-11-wireless-security": {
                    "auth-alg": Variant("s", "open"),
                    "key-mgmt": Variant("s", "none"),
                }
            },
            AuthMethod.WEP,
            id="wep",
        ),
        pytest.param(
            {
                "802-11-wireless-security": {
                    "auth-alg": Variant("s", "open"),
                    "key-mgmt": Variant("s", "wpa-psk"),
                }
            },
            AuthMethod.WPA_PSK,
            id="wpa-psk",
        ),
        pytest.param(
            {"802-11-wireless-security": {"key-mgmt": Variant("s", "sae")}},
            AuthMethod.SAE,
            id="sae",
        ),
    ],
)
async def test_load_wifi_profile_keeps_security(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    device_wlan0_service: DeviceService,
    active_wifi_settings_service: ConnectionSettingsService,
    sections: dict[str, dict[str, Variant]],
    auth: AuthMethod,
):
    """Test load updates an active wifi profile without touching its security."""
    active_wifi_settings_service.settings |= sections
    await coresys.dbus.network.get("wlan0").update()
    network_manager_service.ActivateConnection.calls.clear()
    device_wlan0_service.Reapply.calls.clear()
    active_wifi_settings_service.Update.calls.clear()

    await coresys.host.network.load()

    # The calls of all profiles are tracked together, pick the wifi one
    wifi_updates = [
        settings
        for (settings,) in active_wifi_settings_service.Update.calls
        if settings["connection"]["type"].value == "802-11-wireless"
    ]
    assert len(wifi_updates) == 1
    # A section without secrets makes NetworkManager keep the stored ones
    assert wifi_updates[0].get("802-11-wireless-security") == sections.get(
        "802-11-wireless-security"
    )
    assert coresys.host.network.get("wlan0").wifi.auth == auth

    # The profile changed (Supervisor defaults applied) with the connection
    # active, so the settings are reapplied in place without re-activation
    assert (
        "/org/freedesktop/NetworkManager/Devices/3",
        {},
        0,
        0,
    ) in device_wlan0_service.Reapply.calls
    assert network_manager_service.ActivateConnection.calls == []


async def test_load_skips_wifi_profile_not_supervisor_managed(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    device_wlan0_service: DeviceService,
    active_wifi_settings_service: ConnectionSettingsService,
):
    """Test load leaves a wifi profile alone whose auth Supervisor can't write."""
    active_wifi_settings_service.settings |= {
        "802-11-wireless-security": {"key-mgmt": Variant("s", "wpa-eap")}
    }
    await coresys.dbus.network.get("wlan0").update()
    network_manager_service.ActivateConnection.calls.clear()
    device_wlan0_service.Reapply.calls.clear()
    active_wifi_settings_service.Update.calls.clear()

    await coresys.host.network.load()

    # The calls of all profiles are tracked together, pick the wifi one
    wifi_updates = [
        settings
        for (settings,) in active_wifi_settings_service.Update.calls
        if settings["connection"]["type"].value == "802-11-wireless"
    ]
    assert wifi_updates == []
    assert (
        "/org/freedesktop/NetworkManager/Devices/3",
        {},
        0,
        0,
    ) not in device_wlan0_service.Reapply.calls
    assert network_manager_service.ActivateConnection.calls == []


async def test_load_skips_profile_not_supervisor_managed(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test load leaves a profile alone that Supervisor can't write back."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    # Outdated, so it would be reapplied if Supervisor managed it
    connection_settings_service.settings["connection"]["id"] = Variant(
        "s", "Wired connection 1"
    )
    connection_settings_service.settings["ipv4"]["method"] = Variant("s", "shared")
    await coresys.dbus.network.get("eth0").settings.reload()

    await coresys.host.network.load()
    assert device_eth0_service.Reapply.calls == []
    assert network_manager_service.ActivateConnection.calls == []
    assert connection_settings_service.settings["ipv4"]["method"] == Variant(
        "s", "shared"
    )


def _import_profile(service: ConnectionSettingsService, *, marked: bool) -> None:
    """Turn eth0's profile into one imported from a CONFIG folder."""
    del service.settings["connection"]["interface-name"]
    service.settings["connection"]["id"] = Variant("s", "my-network")
    if marked:
        service.settings["user"] = {
            "data": Variant("a{ss}", {"io.home-assistant.import": "supervisor"})
        }


async def test_load_imports_active_profile_marked_for_import(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test load imports an active marked profile, then updates it like its own."""
    _import_profile(connection_settings_service, marked=True)
    await coresys.dbus.network.get("eth0").settings.reload()
    network_manager_service.ActivateConnection.calls.clear()
    # NetworkManager can't reapply a new device binding in place
    device_eth0_service.reapply_error = DBusError(
        "org.freedesktop.NetworkManager.Device.IncompatibleConnection",
        "Can't reapply changes to 'match' setting",
    )

    await coresys.host.network.load()

    settings = connection_settings_service.settings
    assert settings["connection"]["id"] == Variant("s", "Supervisor eth0")
    assert settings["match"]["path"] == Variant("as", ["platform-ff3f0000.ethernet"])
    assert settings["user"] == {"data": Variant("a{ss}", {})}
    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) in network_manager_service.ActivateConnection.calls


async def test_load_import_fails(
    coresys: CoreSys,
    device_eth0_service: DeviceService,
    caplog: pytest.LogCaptureFixture,
):
    """Test load still updates the interfaces when importing profiles fails."""
    device_eth0_service.Reapply.calls.clear()

    with patch.object(
        type(coresys.dbus.network),
        "import_marked_connections",
        side_effect=DBusNotConnectedError(),
    ):
        await coresys.host.network.load()

    assert "Can't import network profiles" in caplog.text
    assert device_eth0_service.Reapply.calls


async def test_load_leaves_unmarked_unbound_profile_alone(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test load doesn't touch a profile bound to no device without the marker."""
    _import_profile(connection_settings_service, marked=False)
    await coresys.dbus.network.get("eth0").settings.reload()
    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    await coresys.host.network.load()

    settings = connection_settings_service.settings
    assert settings["connection"]["id"] == Variant("s", "my-network")
    assert "match" not in settings
    assert not [
        call
        for call in device_eth0_service.Reapply.calls
        if call[0] == "/org/freedesktop/NetworkManager/Devices/1"
    ]
    assert network_manager_service.ActivateConnection.calls == []


async def test_load_reapply_fails_activates(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test load re-activates when changed settings can't be reapplied in place."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()

    # Simulate a profile predating a change of Supervisor defaults
    connection_settings_service.settings["connection"]["id"] = Variant(
        "s", "Wired connection 1"
    )
    await coresys.dbus.network.get("eth0").settings.reload()
    device_eth0_service.reapply_error = DBusError(
        "org.freedesktop.NetworkManager.Device.IncompatibleConnection",
        "Can't reapply any changes to '802-3-ethernet' setting",
    )

    await coresys.host.network.load()
    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) in network_manager_service.ActivateConnection.calls


async def test_apply_changes_reapplies_in_place(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    device_eth0_service: DeviceService,
):
    """Test user-initiated apply of changed settings reapplies in place."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    interface = coresys.host.network.get("eth0")
    interface.ipv4setting.nameservers = [IPv4Address("1.1.1.1")]
    await coresys.host.network.apply_changes(interface)

    assert device_eth0_service.Reapply.calls == [
        ("/org/freedesktop/NetworkManager/Devices/1", {}, 0, 0)
    ]
    assert network_manager_service.ActivateConnection.calls == []


async def test_apply_changes_unchanged_reactivates(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    device_eth0_service: DeviceService,
):
    """Test user-initiated apply of unchanged settings re-activates."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    await coresys.host.network.apply_changes(coresys.host.network.get("eth0"))

    assert device_eth0_service.Reapply.calls == []
    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) in network_manager_service.ActivateConnection.calls


async def test_apply_changes_with_psk_reactivates(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    device_eth0_service: DeviceService,
):
    """Test apply with a Wi-Fi PSK in the payload re-activates."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()
    device_eth0_service.Reapply.calls.clear()

    interface = coresys.host.network.get("eth0")
    interface.ipv4setting.nameservers = [IPv4Address("1.1.1.1")]

    def add_psk(*args, **kwargs):
        conn = get_connection_from_interface(*args, **kwargs)
        conn[CONF_ATTR_802_WIRELESS_SECURITY] = {
            CONF_ATTR_802_WIRELESS_SECURITY_PSK: Variant("s", "supersecret")
        }
        return conn

    with patch("supervisor.host.network.get_connection_from_interface", new=add_psk):
        await coresys.host.network.apply_changes(interface)

    assert device_eth0_service.Reapply.calls == []
    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) in network_manager_service.ActivateConnection.calls


async def test_apply_changes_activation_timeout(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    active_connection_service: ActiveConnectionService,
):
    """Test apply_changes times out instead of hanging if activation never completes."""
    await coresys.host.network.load()
    network_manager_service.ActivateConnection.calls.clear()

    # Simulate NetworkManager getting stuck activating and never reaching a
    # terminal state (ACTIVATED/DEACTIVATED), which would otherwise hang
    # apply_changes indefinitely (see `_wait_for_activation`). The fixture is
    # module-level shared state, so it must be restored afterwards to avoid
    # bleeding into other tests.
    original_state = active_connection_service.fixture.state
    active_connection_service.fixture.state = 1  # ACTIVATING
    try:
        with (
            patch("supervisor.host.network.CONNECTION_ACTIVATION_TIMEOUT", 0.1),
            pytest.raises(HostNetworkError, match="Timed out waiting"),
        ):
            await coresys.host.network.apply_changes(coresys.host.network.get("eth0"))
    finally:
        active_connection_service.fixture.state = original_state

    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) in network_manager_service.ActivateConnection.calls


async def test_load_with_disabled_methods(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
):
    """Test load does not disable methods of interfaces."""
    network_manager_service.ActivateConnection.calls.clear()

    disabled = {"method": Variant("s", "disabled")}
    connection_settings_service.settings = SETTINGS_1_FIXTURE | {
        "ipv4": disabled,
        "ipv6": disabled,
    }
    await coresys.dbus.network.get("eth0").settings.reload()

    await coresys.host.network.load()
    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) not in network_manager_service.ActivateConnection.calls


async def test_load_with_network_connection_issues(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    active_connection_service: ActiveConnectionService,
):
    """Test load does not update interfaces with network connection issues."""
    network_manager_service.ActivateConnection.calls.clear()

    active_connection_service.emit_properties_changed(
        {"StateFlags": 0x10, "Ip4Config": "/"}
    )
    await active_connection_service.ping()

    await coresys.host.network.load()
    await coresys.host.network.update()

    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) not in network_manager_service.ActivateConnection.calls
    assert len(coresys.host.network.interfaces) == 3
    name_dict = {intr.name: intr for intr in coresys.host.network.interfaces}
    assert "eth0" in name_dict
    assert name_dict["eth0"].enabled is True
    assert name_dict["eth0"].ipv4setting.method == InterfaceMethod.AUTO
    assert name_dict["eth0"].ipv6setting.method == InterfaceMethod.AUTO


async def test_scan_wifi(coresys: CoreSys):
    """Test scanning wifi."""
    with pytest.raises(HostNotSupportedError):
        await coresys.host.network.scan_wifi(coresys.host.network.get("eth0"))

    with patch("supervisor.host.network.asyncio.sleep"):
        aps = await coresys.host.network.scan_wifi(coresys.host.network.get("wlan0"))

    assert len(aps) == 2
    assert aps[0].mac == "E4:57:40:A9:D7:DE"
    assert aps[0].mode == WifiMode.INFRASTRUCTURE
    assert aps[1].mac == "18:4B:0D:23:A1:9C"
    assert aps[1].mode == WifiMode.INFRASTRUCTURE


async def test_scan_wifi_with_failures(
    coresys: CoreSys, wireless_service: DeviceWirelessService, caplog
):
    """Test scanning wifi with accesspoint processing failures."""
    wireless_service.all_access_points = [
        "/org/freedesktop/NetworkManager/AccessPoint/43099",
        "/org/freedesktop/NetworkManager/AccessPoint/43100",
        "/org/freedesktop/NetworkManager/AccessPoint/99999",
    ]

    with patch("supervisor.host.network.asyncio.sleep"):
        aps = await coresys.host.network.scan_wifi(coresys.host.network.get("wlan0"))

    assert len(aps) == 2
    assert "Can't process an AP" in caplog.text


async def test_scan_wifi_skips_ssidless_ap(coresys: CoreSys):
    """Test scanning skips access points that report no SSID."""
    wireless = coresys.dbus.network.get("wlan0").wireless
    accesspoints = [
        Mock(
            mode=2, ssid=b"Caf\xe9", mac="AA:BB", frequency=2412, strength=70, dbus=True
        ),
        Mock(mode=2, ssid=None, mac="CC:DD", frequency=2412, strength=70, dbus=True),
    ]

    with (
        patch("supervisor.host.network.asyncio.sleep"),
        patch.object(
            wireless, "get_all_accesspoints", AsyncMock(return_value=accesspoints)
        ),
    ):
        aps = await coresys.host.network.scan_wifi(coresys.host.network.get("wlan0"))

    assert len(aps) == 1
    assert aps[0].ssid == b"Caf\xe9"


async def test_host_connectivity_changed(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    ha_ws_client: AsyncMock,
):
    """Test host connectivity changed."""
    await coresys.host.load()
    assert coresys.host.network.connectivity is True

    network_manager_service.emit_properties_changed({"Connectivity": 1})
    await network_manager_service.ping()
    assert coresys.host.network.connectivity is False
    await asyncio.sleep(0)
    assert {
        "type": WSType.SUPERVISOR_EVENT,
        "data": {
            "event": WSEvent.SUPERVISOR_UPDATE,
            "update_key": "network",
            "data": {"host_internet": False},
        },
    } in [call.args[0] for call in ha_ws_client.async_send_command.call_args_list]

    ha_ws_client.async_send_command.reset_mock()
    network_manager_service.emit_properties_changed({}, ["Connectivity"])
    await network_manager_service.ping()
    await network_manager_service.ping()
    assert coresys.host.network.connectivity is True
    await asyncio.sleep(0)
    assert {
        "type": WSType.SUPERVISOR_EVENT,
        "data": {
            "event": WSEvent.SUPERVISOR_UPDATE,
            "update_key": "network",
            "data": {"host_internet": True},
        },
    } in [call.args[0] for call in ha_ws_client.async_send_command.call_args_list]


async def test_host_connectivity_disabled(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    ha_ws_client: AsyncMock,
):
    """Test host connectivity check disabled."""
    await coresys.host.network.load()

    await coresys.core.set_state(CoreState.RUNNING)
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.reset_mock()

    assert "connectivity_check" not in coresys.resolution.unsupported
    assert coresys.host.network.connectivity is True

    network_manager_service.emit_properties_changed({"ConnectivityCheckEnabled": False})
    await network_manager_service.ping()
    assert coresys.host.network.connectivity is None
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.assert_any_call(
        {
            "type": WSType.SUPERVISOR_EVENT,
            "data": {
                "event": WSEvent.SUPERVISOR_UPDATE,
                "update_key": "network",
                "data": {"host_internet": None},
            },
        }
    )
    assert "connectivity_check" in coresys.resolution.unsupported

    ha_ws_client.async_send_command.reset_mock()
    network_manager_service.emit_properties_changed({"ConnectivityCheckEnabled": True})
    await network_manager_service.ping()
    await network_manager_service.ping()
    assert coresys.host.network.connectivity is True
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.assert_any_call(
        {
            "type": WSType.SUPERVISOR_EVENT,
            "data": {
                "event": WSEvent.SUPERVISOR_UPDATE,
                "update_key": "network",
                "data": {"host_internet": True},
            },
        }
    )
    assert "connectivity_check" not in coresys.resolution.unsupported


async def test_get_with_config_down_interface_has_profile(
    coresys: CoreSys,
    device_eth0_service: DeviceService,
):
    """Test config stays visible for a down interface with a matching stored profile (R2)."""
    await coresys.host.network.load()

    device_eth0_service.emit_properties_changed({"ActiveConnection": "/"})
    await device_eth0_service.ping()
    assert coresys.host.network.get("eth0").connected is False

    resolved = await coresys.host.network.get_with_config("eth0")

    assert resolved.has_profile is True
    assert resolved.enabled is True
    assert resolved.interface.connected is False
    assert resolved.interface.ipv4setting is not None
    assert resolved.interface.ipv4setting.method == InterfaceMethod.AUTO


async def test_get_with_config_down_interface_no_profile(
    coresys: CoreSys,
):
    """Test config resolves to no profile for a down interface with no matching stored profile."""
    await coresys.host.network.load()

    # wlan0 is disconnected by default and has no matching stored connection
    assert coresys.host.network.get("wlan0").connected is False

    resolved = await coresys.host.network.get_with_config("wlan0")

    assert resolved.has_profile is False


async def test_interfaces_with_config(
    coresys: CoreSys,
    device_eth0_service: DeviceService,
):
    """Test interfaces_with_config resolves config for every interface."""
    await coresys.host.network.load()

    device_eth0_service.emit_properties_changed({"ActiveConnection": "/"})
    await device_eth0_service.ping()

    resolved_by_name = {
        resolved.interface.name: resolved
        for resolved in await coresys.host.network.interfaces_with_config()
    }

    assert resolved_by_name["eth0"].has_profile is True
    assert resolved_by_name["wlan0"].has_profile is False


async def test_apply_changes_v2_non_destructive_disable(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test v2 disable deactivates and clears autoconnect instead of deleting the profile (R5)."""
    await coresys.host.network.load()
    network_manager_service.DeactivateConnection.calls.clear()
    connection_settings_service.Delete.calls.clear()
    connection_settings_service.Update.calls.clear()

    interface = coresys.host.network.get("eth0")
    interface.enabled = False

    await coresys.host.network.apply_changes_v2(interface)

    assert connection_settings_service.Delete.calls == []
    assert network_manager_service.DeactivateConnection.calls == [
        ("/org/freedesktop/NetworkManager/ActiveConnection/1",)
    ]
    assert connection_settings_service.Update.calls
    updated_settings = connection_settings_service.Update.calls[-1][0]
    assert updated_settings["connection"]["autoconnect"] == Variant("b", False)


async def test_apply_changes_v2_non_destructive_disable_preserves_full_config(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test v2 disable persists the full submitted document, not just autoconnect (R1+R3)."""
    await coresys.host.network.load()
    connection_settings_service.Update.calls.clear()

    interface = coresys.host.network.get("eth0")
    # eth0's stored profile defaults to mdns/llmnr ANNOUNCE (see SETTINGS_1_FIXTURE).
    # Change it as part of the same disable request to prove it isn't discarded.
    interface.mdns = MulticastDnsMode.OFF
    interface.enabled = False

    await coresys.host.network.apply_changes_v2(interface)

    assert connection_settings_service.Update.calls
    updated_settings = connection_settings_service.Update.calls[-1][0]
    assert updated_settings["connection"]["autoconnect"] == Variant("b", False)
    assert updated_settings["connection"]["mdns"] == Variant("i", 0)


async def test_apply_changes_v2_reenable_reuses_profile(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    connection_settings_service: ConnectionSettingsService,
    device_eth0_service: DeviceService,
):
    """Test re-enabling after a non-destructive disable reuses the profile (R2+R5)."""
    await coresys.host.network.load()

    # Disable non-destructively
    interface = coresys.host.network.get("eth0")
    interface.enabled = False
    await coresys.host.network.apply_changes_v2(interface)

    # Simulate NetworkManager deactivating the device as a result
    device_eth0_service.emit_properties_changed({"ActiveConnection": "/"})
    await device_eth0_service.ping()

    resolved = await coresys.host.network.get_with_config("eth0")
    assert resolved.has_profile is True
    assert resolved.enabled is False

    network_manager_service.AddAndActivateConnection.calls.clear()
    network_manager_service.ActivateConnection.calls.clear()

    resolved.interface.enabled = True
    await coresys.host.network.apply_changes_v2(resolved.interface)

    # No new connection profile is created, the existing one is reused/reactivated
    assert network_manager_service.AddAndActivateConnection.calls == []
    assert (
        "/org/freedesktop/NetworkManager/Settings/1",
        "/org/freedesktop/NetworkManager/Devices/1",
        "/",
    ) in network_manager_service.ActivateConnection.calls


@pytest.mark.parametrize(
    ("interface_name", "wifi"),
    [
        pytest.param("eth0", None, id="update"),
        pytest.param(
            "wlan0",
            WifiConfig(
                WifiMode.INFRASTRUCTURE,
                b"MY_TEST",
                AuthMethod.WPA_PSK,
                "password",
                None,
            ),
            id="create",
        ),
    ],
)
async def test_apply_changes_shuts_down_activated_connection(
    coresys: CoreSys,
    activated_connections: list[NetworkConnection],
    interface_name: str,
    wifi: WifiConfig | None,
):
    """Test the connection returned by activation is shut down once activated."""
    await coresys.host.network.load()

    interface = coresys.host.network.get(interface_name)
    interface.enabled = True
    interface.wifi = wifi
    await coresys.host.network.apply_changes(interface)

    assert len(activated_connections) == 1
    _assert_connection_shut_down(activated_connections[0])
    # The interface tracks the active connection with its own object
    assert not coresys.dbus.network.get("eth0").connection.is_shutdown


async def test_apply_changes_shuts_down_failed_connection(
    coresys: CoreSys,
    active_connection_service: ActiveConnectionService,
    activated_connections: list[NetworkConnection],
):
    """Test the connection returned by activation is shut down if activation fails."""
    await coresys.host.network.load()

    original_state = active_connection_service.fixture.state
    active_connection_service.fixture.state = 4  # DEACTIVATED
    try:
        with pytest.raises(HostNetworkActivationFailedError):
            await coresys.host.network.apply_changes(coresys.host.network.get("eth0"))
    finally:
        active_connection_service.fixture.state = original_state

    assert len(activated_connections) == 1
    _assert_connection_shut_down(activated_connections[0])


async def test_apply_changes_background_shuts_down_activated_connection(
    coresys: CoreSys,
    activated_connections: list[NetworkConnection],
):
    """Test the connection is shut down once a background activation finishes."""
    await coresys.host.network.load()

    job_id = await coresys.host.network.apply_changes(
        coresys.host.network.get("eth0"), background_activation=True
    )
    job = coresys.jobs.get_job(job_id)
    while not job.done:
        await asyncio.sleep(0)

    assert len(activated_connections) == 1
    _assert_connection_shut_down(activated_connections[0])


def _wifi_config(ssid: bytes) -> WifiConfig:
    """Return an open wifi configuration for an SSID."""
    return WifiConfig(WifiMode.INFRASTRUCTURE, ssid, AuthMethod.OPEN, None, None)


@pytest.mark.parametrize(
    ("stored", "visible", "ssid", "expected"),
    [
        pytest.param(None, [], "Café", "Café".encode(), id="utf8"),
        pytest.param(_wifi_config(b"Caf\xe9"), [], "Caf�", b"Caf\xe9", id="stored"),
        pytest.param(None, [b"Caf\xe9", b"Other"], "Caf�", b"Caf\xe9", id="visible"),
        pytest.param(
            _wifi_config(b"Caf\xe9"),
            [b"Caf\xe9"],
            "Caf�",
            b"Caf\xe9",
            id="stored_and_visible",
        ),
        pytest.param(
            None, [b"Caf\xe9", None], "Caf�", b"Caf\xe9", id="visible_with_ssidless"
        ),
    ],
)
async def test_resolve_ssid(
    coresys: CoreSys,
    stored: WifiConfig | None,
    visible: list[bytes | None],
    ssid: str,
    expected: bytes,
):
    """Test an SSID string from the API resolves to the SSID bytes it shows."""
    await _resolve_ssid_test(coresys, stored, visible, ssid, expected)


@pytest.mark.parametrize(
    ("stored", "visible"),
    [
        pytest.param(_wifi_config(b"Caf\xe9"), [b"Caf\xff"], id="ambiguous"),
        pytest.param(_wifi_config(b"Other"), [b"Other"], id="unknown"),
    ],
)
async def test_resolve_ssid_unresolved(
    coresys: CoreSys, stored: WifiConfig | None, visible: list[bytes | None]
):
    """Test a non-UTF-8 SSID string must match exactly one known SSID."""
    with pytest.raises(HostNetworkWifiSsidUnresolvedError):
        await _resolve_ssid_test(coresys, stored, visible, "Caf�", b"")


async def test_resolve_ssid_unencodable(coresys: CoreSys):
    """Test an SSID string with a lone surrogate raises instead of crashing."""
    await coresys.host.network.load()
    with pytest.raises(HostNetworkWifiSsidInvalidError):
        await coresys.host.network.resolve_ssid("wlan0", "\ud800")


async def _resolve_ssid_test(
    coresys: CoreSys,
    stored: WifiConfig | None,
    visible: list[bytes | None],
    ssid: str,
    expected: bytes,
) -> None:
    """Resolve an SSID with a given stored profile and visible networks."""
    await coresys.host.network.load()
    resolved = await coresys.host.network.get_with_config("wlan0")
    resolved.interface.wifi = stored
    wireless = coresys.dbus.network.get("wlan0").wireless
    accesspoints = [Mock(ssid=visible_ssid, dbus=True) for visible_ssid in visible]

    with (
        patch.object(
            coresys.host.network, "get_with_config", AsyncMock(return_value=resolved)
        ),
        patch.object(
            wireless, "get_all_accesspoints", AsyncMock(return_value=accesspoints)
        ),
    ):
        assert await coresys.host.network.resolve_ssid("wlan0", ssid) == expected


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(HostNetworkUpdateConfigError(interface="eth0"), id="update"),
        pytest.param(HostNetworkActivationFailedError(), id="activation"),
    ],
)
async def test_load_apply_changes_fails(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    dns_manager_service: DnsManagerService,
    device_eth0_service: DeviceService,
    caplog: pytest.LogCaptureFixture,
    error: HassioError,
):
    """Test a failing interface neither stops the others nor the signal handlers."""
    device_eth0_service.Reapply.calls.clear()
    apply_changes = coresys.host.network.apply_changes

    async def _apply_changes(interface: Interface, **kwargs: Any) -> str | None:
        if interface.name == "eth0":
            raise error
        return await apply_changes(interface, **kwargs)

    with patch.object(coresys.host.network, "apply_changes", new=_apply_changes):
        await coresys.host.network.load()

    assert "Can't apply network settings to interface eth0" in caplog.text
    # eth0.10 is still updated
    assert device_eth0_service.Reapply.calls == [
        ("/org/freedesktop/NetworkManager/Devices/38", {}, 0, 0)
    ]

    network_manager_service.emit_properties_changed({"ConnectivityCheckEnabled": False})
    await network_manager_service.ping()
    assert coresys.host.network.connectivity is None

    with patch.object(coresys.plugins.dns, "notify_locals_changed") as notify:
        dns_manager_service.emit_properties_changed(
            {
                "Configuration": [
                    {
                        "nameservers": Variant("as", ["192.168.30.2"]),
                        "interface": Variant("s", "eth0"),
                        "priority": Variant("i", 100),
                        "vpn": Variant("b", False),
                    }
                ]
            }
        )
        await dns_manager_service.ping()
    notify.assert_called_once()


def _dns_config(
    interface: str | None, priority: int, nameservers: list[str], *, vpn: bool = False
) -> dict[str, Variant]:
    """Return a NetworkManager DNS configuration entry."""
    config = {
        "nameservers": Variant("as", nameservers),
        "priority": Variant("i", priority),
        "vpn": Variant("b", vpn),
    }
    if interface:
        config["interface"] = Variant("s", interface)
    return config


@pytest.mark.parametrize(
    ("configuration", "expected"),
    [
        pytest.param(
            [_dns_config("eth0", 100, ["10.2.1.53", "10.2.1.1"])],
            ["10.2.1.53", "10.2.1.1"],
            id="keep-order-within-configuration",
        ),
        pytest.param(
            [
                _dns_config("eth0.20", 100, ["192.168.180.1"]),
                _dns_config("eth0.10", 100, ["192.168.144.9", "192.168.144.1"]),
            ],
            ["192.168.144.9", "192.168.144.1", "192.168.180.1"],
            id="equal-priority-by-interface",
        ),
        pytest.param(
            [
                _dns_config("eth0", 100, ["192.168.1.1"]),
                _dns_config("wlan0", 50, ["192.168.2.1"]),
            ],
            ["192.168.2.1", "192.168.1.1"],
            id="priority-first",
        ),
        pytest.param(
            [
                _dns_config("eth0", 100, ["fd00::2", "fd00::1"]),
                _dns_config("eth0", 100, ["192.168.1.1"]),
            ],
            ["192.168.1.1", "fd00::2", "fd00::1"],
            id="ipv4-before-ipv6",
        ),
        pytest.param(
            [
                _dns_config("eth1", 100, ["192.168.1.2", "192.168.1.1"]),
                _dns_config("eth0", 100, ["192.168.1.1"]),
                _dns_config(None, 100, ["192.168.3.1"]),
                _dns_config("tun0", 50, ["10.8.0.1"], vpn=True),
            ],
            ["192.168.3.1", "192.168.1.1", "192.168.1.2"],
            id="duplicates-vpn-and-missing-interface",
        ),
    ],
)
async def test_dns_servers_order(
    coresys: CoreSys,
    dns_manager_service: DnsManagerService,
    configuration: list[dict[str, Variant]],
    expected: list[str],
):
    """Test DNS servers are ordered stably without reordering nameservers."""
    await coresys.host.network.load()

    with patch.object(coresys.plugins.dns, "notify_locals_changed"):
        dns_manager_service.emit_properties_changed({"Configuration": configuration})
        await dns_manager_service.ping()

    assert coresys.host.network.dns_servers == expected
