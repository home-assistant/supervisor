"""Test host configuration interface."""

from dataclasses import replace
from ipaddress import IPv4Address, IPv4Interface, IPv6Interface
from unittest.mock import Mock

from dbus_fast import Variant
import pytest

from supervisor.coresys import CoreSys
from supervisor.dbus.const import DeviceType
from supervisor.dbus.network.configuration import WirelessProperties
from supervisor.host.configuration import (
    Interface,
    Ip6Setting,
    IpSetting,
    VlanConfig,
    WifiConfig,
)
from supervisor.host.const import AuthMethod, InterfaceMethod, InterfaceType, WifiMode

from tests.dbus_service_mocks.base import DBusServiceMock
from tests.dbus_service_mocks.network_connection_settings import (
    ConnectionSettings as ConnectionSettingsService,
)
from tests.dbus_service_mocks.network_device import Device as DeviceService


async def test_equals_dbus_interface_no_settings(coresys: CoreSys):
    """Test returns False when NetworkInterface has no settings."""
    await coresys.host.network.load()

    # Create test interface
    test_interface = Interface(
        name="eth0",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.ETHERNET,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=None,
        path="platform-ff3f0000.ethernet",
        mac="AA:BB:CC:DD:EE:FF",
        mdns=None,
        llmnr=None,
    )

    # Get network interface and remove its connection to simulate no settings
    network_interface = coresys.dbus.network.get("eth0")
    network_interface._connection = None

    assert test_interface.equals_dbus_interface(network_interface) is False


async def test_equals_dbus_interface_connection_name_match(coresys: CoreSys):
    """Test interface comparison returns True when connection interface name matches."""
    await coresys.host.network.load()

    # Create test interface
    test_interface = Interface(
        name="eth0",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.ETHERNET,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=None,
        path="platform-ff3f0000.ethernet",
        mac="AA:BB:CC:DD:EE:FF",
        mdns=None,
        llmnr=None,
    )

    # Get the network interface - this should have connection settings with interface-name = "eth0"
    network_interface = coresys.dbus.network.get("eth0")

    assert test_interface.equals_dbus_interface(network_interface) is True


def test_equals_dbus_interface_connection_name_no_match():
    """Test interface comparison returns False when connection interface name differs."""

    # Create test interface
    test_interface = Interface(
        name="eth0",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.ETHERNET,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=None,
        path="platform-ff3f0000.ethernet",
        mac="AA:BB:CC:DD:EE:FF",
        mdns=None,
        llmnr=None,
    )

    # Mock network interface with different connection name
    mock_network_interface = Mock()
    mock_network_interface.type = DeviceType.ETHERNET
    mock_network_interface.settings = Mock()
    mock_network_interface.settings.match = None
    mock_network_interface.settings.connection = Mock()
    mock_network_interface.settings.connection.interface_name = "eth1"  # Different name

    assert test_interface.equals_dbus_interface(mock_network_interface) is False


async def test_equals_dbus_interface_path_match(
    coresys: CoreSys,
    connection_settings_service: ConnectionSettingsService,
):
    """Test interface comparison returns True when path matches."""
    await coresys.host.network.load()

    # Create test interface
    test_interface = Interface(
        name="eth0",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.ETHERNET,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=None,
        path="platform-ff3f0000.ethernet",
        mac="AA:BB:CC:DD:EE:FF",
        mdns=None,
        llmnr=None,
    )

    # Add match settings with path and remove interface name to force path matching
    connection_settings_service.settings["match"] = {
        "path": Variant("as", ["platform-ff3f0000.ethernet"])
    }
    connection_settings_service.settings["connection"].pop("interface-name", None)

    network_interface = coresys.dbus.network.get("eth0")

    assert test_interface.equals_dbus_interface(network_interface) is True


def test_equals_dbus_interface_vlan_type_mismatch():
    """Test VLAN interface returns False when NetworkInterface type doesn't match."""

    # Create VLAN test interface
    test_vlan_interface = Interface(
        name="eth0.10",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.VLAN,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=VlanConfig(id=10, interface="0c23631e-2118-355c-bbb0-8943229cb0d6"),
        path="",
        mac="52:54:00:2B:36:80",
        mdns=None,
        llmnr=None,
    )

    # Mock non-VLAN NetworkInterface - should return False immediately
    mock_network_interface = Mock()
    mock_network_interface.type = DeviceType.ETHERNET  # Not VLAN type
    mock_network_interface.settings = Mock()

    # Should return False immediately since types don't match
    assert test_vlan_interface.equals_dbus_interface(mock_network_interface) is False


def test_equals_dbus_interface_vlan_missing_info():
    """Test VLAN interface raises RuntimeError when VLAN info is missing."""

    # Create VLAN test interface without VLAN config
    test_vlan_interface = Interface(
        name="eth0.10",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.VLAN,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=None,  # Missing VLAN config!
        path="",
        mac="52:54:00:2B:36:80",
        mdns=None,
        llmnr=None,
    )

    # Mock VLAN NetworkInterface
    mock_network_interface = Mock()
    mock_network_interface.type = DeviceType.VLAN
    mock_network_interface.settings = Mock()

    # Should raise RuntimeError
    with pytest.raises(RuntimeError, match="^VLAN information missing$"):
        test_vlan_interface.equals_dbus_interface(mock_network_interface)


def test_equals_dbus_interface_vlan_no_vlan_settings():
    """Test VLAN interface returns False when NetworkInterface has no VLAN settings."""

    # Create VLAN test interface
    test_vlan_interface = Interface(
        name="eth0.10",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.VLAN,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=VlanConfig(id=10, interface="0c23631e-2118-355c-bbb0-8943229cb0d6"),
        path="",
        mac="52:54:00:2B:36:80",
        mdns=None,
        llmnr=None,
    )

    # Mock VLAN NetworkInterface without VLAN settings
    mock_network_interface = Mock()
    mock_network_interface.type = DeviceType.VLAN
    mock_network_interface.settings = Mock()
    mock_network_interface.settings.vlan = None  # No VLAN settings

    assert test_vlan_interface.equals_dbus_interface(mock_network_interface) is False


@pytest.fixture(name="device_eth0_10_service")
async def fixture_device_eth0_10_service(
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
) -> DeviceService:
    """Mock Device eth0.10 service."""
    return network_manager_services["network_device"][
        "/org/freedesktop/NetworkManager/Devices/38"
    ]


async def test_equals_dbus_interface_eth0_10_real(
    coresys: CoreSys, device_eth0_10_service: DeviceService
):
    """Test eth0.10 interface with real D-Bus interface."""
    await coresys.host.network.load()

    # Get the eth0.10 interface
    network_interface = coresys.dbus.network.get("eth0.10")

    # Check if it has the expected VLAN type
    assert network_interface.type == DeviceType.VLAN
    assert network_interface.settings is not None
    assert network_interface.settings.vlan is not None

    # Create matching test interface with correct parent UUID
    test_vlan_interface = Interface(
        name="eth0.10",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.VLAN,
        ipv4=None,
        ipv4setting=None,
        ipv6=None,
        ipv6setting=None,
        wifi=None,
        vlan=VlanConfig(
            id=network_interface.settings.vlan.id,
            interface=network_interface.settings.vlan.parent,
        ),
        path="",
        mac="52:54:00:2B:36:80",
        mdns=None,
        llmnr=None,
    )

    # Test should pass with matching VLAN config
    assert test_vlan_interface.equals_dbus_interface(network_interface) is True


def test_map_nm_wifi_non_wireless_interface():
    """Test _map_nm_wifi returns None for non-wireless interface."""
    # Mock non-wireless interface
    mock_interface = Mock()
    mock_interface.type = DeviceType.ETHERNET
    mock_interface.settings = Mock()

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)
    assert result is None


def test_map_nm_wifi_no_settings():
    """Test _map_nm_wifi returns None when interface has no settings."""
    # Mock wireless interface without settings
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = None

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)
    assert result is None


def test_map_nm_wifi_open_authentication():
    """Test _map_nm_wifi with open authentication (no security)."""
    # Mock wireless interface with open authentication
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = None
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"TestSSID", assigned_mac=None, mode="infrastructure", powersave=None
    )
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert isinstance(result, WifiConfig)
    assert result.mode == WifiMode.INFRASTRUCTURE
    assert result.ssid == b"TestSSID"
    assert result.auth == AuthMethod.OPEN
    assert result.psk is None
    assert result.signal is None


@pytest.mark.parametrize(
    ("auth_alg", "expected"),
    [
        pytest.param(None, AuthMethod.WEP, id="no_auth_alg"),
        pytest.param("open", AuthMethod.WEP, id="open_system"),
        pytest.param("shared", AuthMethod.UNSUPPORTED, id="shared_key"),
    ],
)
def test_map_nm_wifi_wep_authentication(auth_alg: str | None, expected: AuthMethod):
    """Test _map_nm_wifi with WEP, which Supervisor writes as open system only."""
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = Mock()
    mock_interface.settings.wireless_security.key_mgmt = "none"
    mock_interface.settings.wireless_security.auth_alg = auth_alg
    mock_interface.settings.wireless_security.psk = None
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"WEPNetwork", assigned_mac=None, mode="infrastructure", powersave=None
    )
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert isinstance(result, WifiConfig)
    assert result.auth == expected
    assert result.ssid == b"WEPNetwork"
    assert result.psk is None


def test_map_nm_wifi_wpa_psk_authentication():
    """Test _map_nm_wifi with WPA-PSK authentication."""
    # Mock wireless interface with WPA-PSK authentication
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = Mock()
    mock_interface.settings.wireless_security.key_mgmt = "wpa-psk"
    mock_interface.settings.wireless_security.psk = "SecretPassword123"
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"SecureNetwork", assigned_mac=None, mode="infrastructure", powersave=None
    )
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert isinstance(result, WifiConfig)
    assert result.auth == AuthMethod.WPA_PSK
    assert result.ssid == b"SecureNetwork"
    assert result.psk == "SecretPassword123"


def test_map_nm_wifi_sae_authentication():
    """Test _map_nm_wifi with WPA3-Personal (sae) authentication."""
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = Mock()
    mock_interface.settings.wireless_security.key_mgmt = "sae"
    mock_interface.settings.wireless_security.psk = "SecretPassword123"
    mock_interface.settings.wireless = Mock()
    mock_interface.settings.wireless.ssid = b"SecureNetwork"
    mock_interface.settings.wireless.mode = "infrastructure"
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.auth == AuthMethod.SAE
    assert result.ssid == b"SecureNetwork"
    assert result.psk == "SecretPassword123"


def test_map_nm_wifi_unsupported_authentication():
    """Test _map_nm_wifi reports unsupported auth instead of hiding the profile.

    Regression test for a bug caught in review: an auth method Supervisor
    doesn't understand (wpa-eap, owe, ...) used to make
    `_map_nm_wifi` return `None` entirely, hiding both the (partially
    understood) config *and* the independently observed signal/SSID of an
    active connection - `state.wifi` and `config.wifi` would both go `null`
    even while genuinely connected. It's reported as `AuthMethod.UNSUPPORTED`
    instead, and refused only on write (see `_validate_wifi_config_v2`).
    """
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = Mock()
    mock_interface.settings.wireless_security.key_mgmt = "wpa-eap"  # Unsupported
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"EnterpriseNetwork",
        assigned_mac=None,
        mode="infrastructure",
        powersave=None,
    )
    mock_interface.wireless = Mock()
    mock_interface.wireless.active = Mock()
    mock_interface.wireless.active.strength = 75
    mock_interface.wireless.active.ssid = b"EnterpriseNetwork"
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.auth == AuthMethod.UNSUPPORTED
    assert result.ssid == b"EnterpriseNetwork"
    assert result.psk is None
    # Observed state remains visible even though the auth method (config)
    # isn't understood.
    assert result.signal == 75
    assert result.active_ssid == b"EnterpriseNetwork"


def test_map_nm_wifi_different_modes():
    """Test _map_nm_wifi with different wifi modes."""
    modes_to_test = [
        ("infrastructure", WifiMode.INFRASTRUCTURE),
        ("mesh", WifiMode.MESH),
        ("adhoc", WifiMode.ADHOC),
        ("ap", WifiMode.AP),
    ]

    for mode_value, expected_mode in modes_to_test:
        mock_interface = Mock()
        mock_interface.type = DeviceType.WIRELESS
        mock_interface.settings = Mock()
        mock_interface.settings.wireless_security = None
        mock_interface.settings.wireless = WirelessProperties(
            ssid=b"TestSSID", assigned_mac=None, mode=mode_value, powersave=None
        )
        mock_interface.wireless = None
        mock_interface.interface_name = "wlan0"

        result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

        assert result is not None
        assert result.mode == expected_mode


def test_map_nm_wifi_with_signal():
    """Test _map_nm_wifi with wireless signal strength."""
    # Mock wireless interface with active connection and signal
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = None
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"TestSSID", assigned_mac=None, mode="infrastructure", powersave=None
    )
    mock_interface.wireless = Mock()
    mock_interface.wireless.active = Mock()
    mock_interface.wireless.active.strength = 75
    mock_interface.wireless.active.ssid = b"ConnectedAP"
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.signal == 75
    # `active_ssid` reflects the actually-connected AP, distinct from `ssid`
    # (the stored profile's desired SSID), even when they differ.
    assert result.active_ssid == b"ConnectedAP"
    assert result.ssid == b"TestSSID"


def test_map_nm_wifi_without_signal():
    """Test _map_nm_wifi without wireless signal (no active connection)."""
    # Mock wireless interface without active connection
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = None
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"TestSSID", assigned_mac=None, mode="infrastructure", powersave=None
    )
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.signal is None
    assert result.active_ssid is None


def test_map_nm_wifi_wireless_no_active_ap():
    """Test _map_nm_wifi with wireless object but no active access point."""
    # Mock wireless interface with wireless object but no active AP
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = None
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"TestSSID", assigned_mac=None, mode="infrastructure", powersave=None
    )
    mock_interface.wireless = Mock()
    mock_interface.wireless.active = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.signal is None
    assert result.active_ssid is None


def test_map_nm_wifi_no_wireless_settings():
    """Test _map_nm_wifi when wireless settings are missing."""
    # Mock wireless interface without wireless settings
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = None
    mock_interface.settings.wireless = None
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.ssid == b""
    assert result.mode == WifiMode.INFRASTRUCTURE  # Default mode


def test_map_nm_wifi_no_wireless_mode():
    """Test _map_nm_wifi when wireless mode is not specified."""
    # Mock wireless interface without mode specified
    mock_interface = Mock()
    mock_interface.type = DeviceType.WIRELESS
    mock_interface.settings = Mock()
    mock_interface.settings.wireless_security = None
    mock_interface.settings.wireless = WirelessProperties(
        ssid=b"TestSSID", assigned_mac=None, mode=None, powersave=None
    )
    mock_interface.wireless = None
    mock_interface.interface_name = "wlan0"

    result = Interface._map_nm_wifi(mock_interface, mock_interface.settings)

    assert result is not None
    assert result.mode == WifiMode.INFRASTRUCTURE  # Default mode


@pytest.mark.parametrize(
    ("nm_method", "ipv6", "expected"),
    [
        pytest.param("auto", False, InterfaceMethod.AUTO, id="ipv4_auto"),
        pytest.param("manual", False, InterfaceMethod.STATIC, id="ipv4_manual"),
        pytest.param("disabled", False, InterfaceMethod.DISABLED, id="ipv4_disabled"),
        pytest.param(None, False, InterfaceMethod.DISABLED, id="ipv4_missing"),
        pytest.param(
            "link-local", False, InterfaceMethod.UNSUPPORTED, id="ipv4_link_local"
        ),
        pytest.param("shared", False, InterfaceMethod.UNSUPPORTED, id="ipv4_shared"),
        pytest.param("auto", True, InterfaceMethod.AUTO, id="ipv6_auto"),
        pytest.param("manual", True, InterfaceMethod.STATIC, id="ipv6_manual"),
        pytest.param(
            "link-local", True, InterfaceMethod.DISABLED, id="ipv6_link_local"
        ),
        pytest.param("disabled", True, InterfaceMethod.UNSUPPORTED, id="ipv6_disabled"),
        pytest.param("dhcp", True, InterfaceMethod.UNSUPPORTED, id="ipv6_dhcp"),
        pytest.param("ignore", True, InterfaceMethod.UNSUPPORTED, id="ipv6_ignore"),
        pytest.param("shared", True, InterfaceMethod.UNSUPPORTED, id="ipv6_shared"),
    ],
)
def test_map_nm_method(nm_method: str | None, ipv6: bool, expected: InterfaceMethod):
    """Test mapping NetworkManager IP methods per address family."""
    assert Interface._map_nm_method(nm_method, ipv6=ipv6) == expected


def _managed_test_interface(
    *,
    ipv4setting: IpSetting | None = None,
    ipv6setting: Ip6Setting | None = None,
    wifi: WifiConfig | None = None,
) -> Interface:
    """Return an interface with an auto config unless overridden."""
    return Interface(
        name="wlan0",
        mac="AA:BB:CC:DD:EE:FF",
        path="platform-ff3f0000.wifi",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.WIRELESS,
        ipv4=None,
        ipv4setting=ipv4setting or IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=None,
        ipv6setting=ipv6setting or Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=wifi,
        vlan=None,
        mdns=None,
        llmnr=None,
    )


@pytest.mark.parametrize(
    ("interface", "expected"),
    [
        pytest.param(_managed_test_interface(), True, id="auto"),
        pytest.param(
            _managed_test_interface(
                ipv4setting=IpSetting(
                    InterfaceMethod.STATIC,
                    [IPv4Interface("192.168.2.148/24")],
                    IPv4Address("192.168.2.1"),
                    None,
                    [],
                )
            ),
            True,
            id="static",
        ),
        pytest.param(
            _managed_test_interface(
                wifi=WifiConfig(
                    WifiMode.INFRASTRUCTURE, b"Test", AuthMethod.WPA_PSK, None, None
                )
            ),
            True,
            id="wpa_psk",
        ),
        pytest.param(
            _managed_test_interface(
                ipv4setting=IpSetting(InterfaceMethod.UNSUPPORTED, [], None, None, [])
            ),
            False,
            id="ipv4_unsupported_method",
        ),
        pytest.param(
            _managed_test_interface(
                ipv6setting=Ip6Setting(InterfaceMethod.UNSUPPORTED, [], None, None, [])
            ),
            False,
            id="ipv6_unsupported_method",
        ),
        pytest.param(
            _managed_test_interface(
                wifi=WifiConfig(
                    WifiMode.INFRASTRUCTURE, b"Test", AuthMethod.UNSUPPORTED, None, None
                )
            ),
            False,
            id="wifi_unsupported_auth",
        ),
        pytest.param(
            _managed_test_interface(
                ipv4setting=IpSetting(
                    InterfaceMethod.AUTO,
                    [IPv4Interface("10.0.0.5/24")],
                    None,
                    None,
                    [],
                )
            ),
            False,
            id="ipv4_auto_with_address",
        ),
        pytest.param(
            _managed_test_interface(
                ipv4setting=IpSetting(
                    InterfaceMethod.AUTO, [], IPv4Address("192.168.2.1"), None, []
                )
            ),
            False,
            id="ipv4_auto_with_gateway",
        ),
        pytest.param(
            _managed_test_interface(
                ipv6setting=Ip6Setting(
                    InterfaceMethod.DISABLED,
                    [IPv6Interface("fd00::5/64")],
                    None,
                    None,
                    [],
                )
            ),
            False,
            id="ipv6_disabled_with_address",
        ),
        pytest.param(
            replace(
                _managed_test_interface(),
                unsupported_settings=["802-11-wireless.powersave"],
            ),
            False,
            id="unsupported_setting",
        ),
    ],
)
def test_supervisor_managed(interface: Interface, expected: bool):
    """Test a profile is only Supervisor managed if it can be written back."""
    assert interface.supervisor_managed is expected


@pytest.mark.parametrize(
    ("object_path", "interface_name", "section", "key", "value", "expected"),
    [
        pytest.param(
            "/org/freedesktop/NetworkManager/Settings/1",
            "eth0",
            "802-3-ethernet",
            "assigned-mac-address",
            Variant("s", "preserve"),
            [],
            id="ethernet_mac_preserve",
        ),
        pytest.param(
            "/org/freedesktop/NetworkManager/Settings/1",
            "eth0",
            "802-3-ethernet",
            "assigned-mac-address",
            Variant("s", "stable"),
            ["802-3-ethernet.assigned-mac-address"],
            id="ethernet_mac_stable",
        ),
        pytest.param(
            "/org/freedesktop/NetworkManager/Settings/1",
            "eth0",
            "802-3-ethernet",
            "assigned-mac-address",
            Variant("s", "02:00:00:00:00:01"),
            ["802-3-ethernet.assigned-mac-address"],
            id="ethernet_mac_fixed",
        ),
        pytest.param(
            "/org/freedesktop/NetworkManager/Settings/38",
            "eth0.10",
            "vlan",
            "flags",
            Variant("u", 1),
            [],
            id="vlan_reorder_headers",
        ),
        pytest.param(
            "/org/freedesktop/NetworkManager/Settings/38",
            "eth0.10",
            "vlan",
            "flags",
            Variant("u", 3),
            ["vlan.flags"],
            id="vlan_gvrp",
        ),
    ],
)
async def test_unsupported_settings(
    coresys: CoreSys,
    network_manager_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    object_path: str,
    interface_name: str,
    section: str,
    key: str,
    value: Variant,
    expected: list[str],
):
    """Test stored values Supervisor would overwrite make a profile unmanaged."""
    settings_service = network_manager_services["network_connection_settings"][
        object_path
    ]
    settings_service.settings[section][key] = value
    await coresys.dbus.network.get(interface_name).settings.reload()

    interface = Interface.from_dbus_interface(coresys.dbus.network.get(interface_name))

    assert interface.unsupported_settings == expected
    assert interface.supervisor_managed is (not expected)


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        pytest.param(
            "assigned-mac-address", Variant("s", "preserve"), [], id="mac_preserve"
        ),
        pytest.param(
            "assigned-mac-address",
            Variant("s", "random"),
            ["802-11-wireless.assigned-mac-address"],
            id="mac_random",
        ),
        pytest.param("powersave", Variant("u", 0), [], id="powersave_default"),
        pytest.param(
            "powersave",
            Variant("u", 2),
            ["802-11-wireless.powersave"],
            id="powersave_disabled",
        ),
    ],
)
async def test_unsupported_settings_wireless(
    coresys: CoreSys,
    active_wifi_settings_service: ConnectionSettingsService,
    key: str,
    value: Variant,
    expected: list[str],
):
    """Test stored wifi values Supervisor would overwrite make a profile unmanaged."""
    active_wifi_settings_service.settings["802-11-wireless"][key] = value
    await coresys.dbus.network.get("wlan0").update()

    interface = Interface.from_dbus_interface(coresys.dbus.network.get("wlan0"))

    assert interface.unsupported_settings == expected
    assert interface.supervisor_managed is (not expected)
