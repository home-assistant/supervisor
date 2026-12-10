"""Test settings generation from interface."""

from dataclasses import replace
from ipaddress import IPv6Interface
from unittest.mock import PropertyMock, patch

import pytest

from supervisor.dbus.network import NetworkManager
from supervisor.dbus.network.interface import NetworkInterface
from supervisor.dbus.network.setting.generate import get_connection_from_interface
from supervisor.host.configuration import (
    Ip6Setting,
    IpConfig,
    IpSetting,
    VlanConfig,
    WifiConfig,
)
from supervisor.host.const import (
    AuthMethod,
    InterfaceAddrGenMode,
    InterfaceIp6Privacy,
    InterfaceMethod,
    InterfaceType,
    MulticastDnsMode,
    WifiMode,
)
from supervisor.host.network import Interface

from tests.const import TEST_INTERFACE_ETH_NAME


async def test_get_connection_from_interface(network_manager: NetworkManager):
    """Test network interface."""
    dbus_interface = network_manager.get(TEST_INTERFACE_ETH_NAME)
    interface = Interface.from_dbus_interface(dbus_interface)
    connection_payload = get_connection_from_interface(interface, network_manager)

    assert "connection" in connection_payload

    assert "interface-name" not in connection_payload["connection"]
    assert connection_payload["connection"]["type"].value == "802-3-ethernet"
    assert connection_payload["connection"]["mdns"].value == 2
    assert connection_payload["connection"]["llmnr"].value == 2
    assert connection_payload["match"]["path"].value == ["platform-ff3f0000.ethernet"]

    assert connection_payload["ipv4"]["method"].value == "auto"
    assert "address-data" not in connection_payload["ipv4"]

    assert connection_payload["ipv6"]["method"].value == "auto"
    assert "address-data" not in connection_payload["ipv6"]


async def test_get_connection_no_path(network_manager: NetworkManager):
    """Test network interface without a path."""
    dbus_interface = network_manager.get(TEST_INTERFACE_ETH_NAME)
    with patch.object(NetworkInterface, "path", new=PropertyMock(return_value=None)):
        interface = Interface.from_dbus_interface(dbus_interface)

    connection_payload = get_connection_from_interface(interface, network_manager)

    assert "connection" in connection_payload
    assert "match" not in connection_payload

    assert connection_payload["connection"]["interface-name"].value == "eth0"


async def test_generate_from_vlan(network_manager: NetworkManager):
    """Test generate from a vlan interface."""
    vlan_interface = Interface(
        name="eth0.1",
        mac="",
        path="",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.VLAN,
        ipv4=IpConfig([], None, [], None),
        ipv4setting=IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=IpConfig([], None, [], None),
        ipv6setting=Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=None,
        vlan=VlanConfig(1, "eth0"),
        mdns=MulticastDnsMode.RESOLVE,
        llmnr=MulticastDnsMode.OFF,
    )

    connection_payload = get_connection_from_interface(vlan_interface, network_manager)
    assert connection_payload["connection"]["id"].value == "Supervisor eth0.1"
    assert connection_payload["connection"]["type"].value == "vlan"
    assert connection_payload["connection"]["mdns"].value == 1  # resolve
    assert connection_payload["connection"]["llmnr"].value == 0  # off
    assert "uuid" in connection_payload["connection"]
    assert "match" not in connection_payload["connection"]
    assert "interface-name" not in connection_payload["connection"]
    assert connection_payload["ipv4"]["method"].value == "auto"
    assert connection_payload["ipv6"]["addr-gen-mode"].value == 1
    assert connection_payload["ipv6"]["ip6-privacy"].value == -1

    assert connection_payload["vlan"]["id"].value == 1
    assert connection_payload["vlan"]["flags"].value == 1
    assert (
        connection_payload["vlan"]["parent"].value
        == "0c23631e-2118-355c-bbb0-8943229cb0d6"
    )

    # Ensure value remains if parent interface is already a UUID
    vlan_interface.vlan.interface = "0c23631e-2118-355c-bbb0-8943229cb0d6"
    connection_payload = get_connection_from_interface(vlan_interface, network_manager)
    assert (
        connection_payload["vlan"]["parent"].value
        == "0c23631e-2118-355c-bbb0-8943229cb0d6"
    )


async def test_generate_from_wireless(network_manager: NetworkManager):
    """Test generate from a wireless interface."""
    wireless_interface = Interface(
        name="wlan0",
        mac="",
        path="",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.WIRELESS,
        ipv4=IpConfig([], None, [], None),
        ipv4setting=IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=IpConfig([], None, [], None),
        ipv6setting=Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=WifiConfig(
            mode=WifiMode.INFRASTRUCTURE,
            ssid=b"TestSSID",
            auth=AuthMethod.OPEN,
            psk=None,
            signal=None,
        ),
        vlan=None,
        mdns=MulticastDnsMode.RESOLVE,
        llmnr=MulticastDnsMode.OFF,
    )

    connection_payload = get_connection_from_interface(
        wireless_interface, network_manager
    )
    assert connection_payload["connection"]["type"].value == "802-11-wireless"
    assert (
        connection_payload["802-11-wireless"]["assigned-mac-address"].value
        == "preserve"
    )
    assert connection_payload["802-11-wireless"]["mode"].value == "infrastructure"
    assert connection_payload["802-11-wireless"]["ssid"].value == b"TestSSID"
    assert connection_payload["802-11-wireless"]["powersave"].value == 0

    # Open auth has no security section. By default (a brand new connection,
    # headed for `add_connection()`/`add_and_activate_connection()`) it must
    # be omitted entirely rather than sent as an empty dict: NetworkManager
    # takes this payload as-is with no merge step of its own, so a
    # present-but-empty `802-11-wireless-security` section would still
    # instantiate one with an unset `key-mgmt`, which NetworkManager's
    # connection verify rejects.
    assert "802-11-wireless-security" not in connection_payload
    assert "security" not in connection_payload["802-11-wireless"]


async def test_generate_from_wireless_for_update_clears_security(
    network_manager: NetworkManager,
):
    """Test for_update=True explicitly clears a stale security section (R3).

    Only meaningful when the payload is headed for `NetworkSetting.update()`,
    which merges sections rather than replacing them wholesale - an empty
    dict here is a sentinel `_merge_settings_attribute()` understands as
    "remove this section", letting a switch away from WPA/WEP on an existing
    profile actually drop the stale section instead of leaving it merged in.
    """
    wireless_interface = Interface(
        name="wlan0",
        mac="",
        path="",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.WIRELESS,
        ipv4=IpConfig([], None, [], None),
        ipv4setting=IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=IpConfig([], None, [], None),
        ipv6setting=Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=WifiConfig(
            mode=WifiMode.INFRASTRUCTURE,
            ssid=b"TestSSID",
            auth=AuthMethod.OPEN,
            psk=None,
            signal=None,
        ),
        vlan=None,
        mdns=MulticastDnsMode.RESOLVE,
        llmnr=MulticastDnsMode.OFF,
    )

    connection_payload = get_connection_from_interface(
        wireless_interface, network_manager, for_update=True
    )

    # Open auth has no security section, and it's explicitly cleared (empty
    # dict) rather than merely absent, so a switch away from WPA/WEP on an
    # existing profile removes the stale section instead of leaving it be.
    assert connection_payload["802-11-wireless-security"] == {}
    # The `802-11-wireless.security` reference property (which points at the
    # `802-11-wireless-security` section by name) must also be explicitly
    # cleared. `NetworkSetting.update()` merges the `802-11-wireless` section
    # rather than replacing it, so a stale reference left over from a prior
    # WPA/WEP profile would otherwise survive a switch to open auth and
    # point at a now-removed section.
    assert connection_payload["802-11-wireless"]["security"].value == ""


async def test_generate_from_wireless_mode_and_security(
    network_manager: NetworkManager,
):
    """Test wifi mode is honored and security settings are populated for non-open auth."""
    wireless_interface = Interface(
        name="wlan0",
        mac="",
        path="",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.WIRELESS,
        ipv4=IpConfig([], None, [], None),
        ipv4setting=IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=IpConfig([], None, [], None),
        ipv6setting=Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=WifiConfig(
            mode=WifiMode.MESH,
            ssid=b"TestMesh",
            auth=AuthMethod.WPA_PSK,
            psk="supersecret",
            signal=None,
        ),
        vlan=None,
        mdns=MulticastDnsMode.RESOLVE,
        llmnr=MulticastDnsMode.OFF,
    )

    connection_payload = get_connection_from_interface(
        wireless_interface, network_manager
    )
    assert connection_payload["802-11-wireless"]["mode"].value == "mesh"
    assert connection_payload["802-11-wireless-security"]["key-mgmt"].value == "wpa-psk"
    assert connection_payload["802-11-wireless-security"]["psk"].value == "supersecret"


async def test_generate_from_wireless_sae(network_manager: NetworkManager):
    """Test WPA3-Personal (sae) auth sets key-mgmt sae and the psk."""
    wireless_interface = Interface(
        name="wlan0",
        mac="",
        path="",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.WIRELESS,
        ipv4=IpConfig([], None, [], None),
        ipv4setting=IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=IpConfig([], None, [], None),
        ipv6setting=Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=WifiConfig(
            mode=WifiMode.INFRASTRUCTURE,
            ssid=b"TestWpa3",
            auth=AuthMethod.SAE,
            psk="supersecret",
            signal=None,
        ),
        vlan=None,
        mdns=MulticastDnsMode.RESOLVE,
        llmnr=MulticastDnsMode.OFF,
    )

    connection_payload = get_connection_from_interface(
        wireless_interface, network_manager
    )
    security = connection_payload["802-11-wireless-security"]
    assert security["key-mgmt"].value == "sae"
    assert security["psk"].value == "supersecret"
    assert "auth-alg" not in security
    assert (
        connection_payload["802-11-wireless"]["security"].value
        == "802-11-wireless-security"
    )


async def test_generate_from_wireless_unsupported_auth_leaves_security_untouched(
    network_manager: NetworkManager,
):
    """Test unsupported auth never touches the existing security section.

    Regression test for a bug caught in review: `interface.wifi` used to be
    `None` entirely for a stored profile with an auth method Supervisor
    doesn't understand (see `AuthMethod.UNSUPPORTED`), which - now that it's
    reported instead - would otherwise fall into the same `for_update`
    branch as open auth and get its `802-11-wireless-security` section
    explicitly cleared, destroying a working WPA3/wpa-eap/owe profile.
    Neither the section nor the `802-11-wireless.security` reference may be
    present in the payload at all, for either a fresh connection or a
    `for_update=True` merge - `NetworkSetting.update()` only touches
    sections that are present, so omitting them entirely is what leaves the
    existing section (and its secrets) alone.
    """
    wireless_interface = Interface(
        name="wlan0",
        mac="",
        path="",
        enabled=True,
        connected=True,
        primary=False,
        type=InterfaceType.WIRELESS,
        ipv4=IpConfig([], None, [], None),
        ipv4setting=IpSetting(InterfaceMethod.AUTO, [], None, None, []),
        ipv6=IpConfig([], None, [], None),
        ipv6setting=Ip6Setting(InterfaceMethod.AUTO, [], None, None, []),
        wifi=WifiConfig(
            mode=WifiMode.INFRASTRUCTURE,
            ssid=b"EnterpriseNetwork",
            auth=AuthMethod.UNSUPPORTED,
            psk=None,
            signal=None,
        ),
        vlan=None,
        mdns=MulticastDnsMode.RESOLVE,
        llmnr=MulticastDnsMode.OFF,
    )

    for for_update in (False, True):
        connection_payload = get_connection_from_interface(
            wireless_interface, network_manager, for_update=for_update
        )
        assert "802-11-wireless-security" not in connection_payload
        assert "security" not in connection_payload["802-11-wireless"]


@pytest.mark.parametrize(
    ("unsupported", "kept"),
    [
        pytest.param("ipv4", "ipv6", id="ipv4"),
        pytest.param("ipv6", "ipv4", id="ipv6"),
    ],
)
async def test_generate_unsupported_method_leaves_section_untouched(
    network_manager: NetworkManager, unsupported: str, kept: str
):
    """Test an unsupported method's section is omitted, so updates keep it."""
    interface = Interface.from_dbus_interface(
        network_manager.get(TEST_INTERFACE_ETH_NAME)
    )
    setting_attr = f"{unsupported}setting"
    setattr(
        interface,
        setting_attr,
        replace(getattr(interface, setting_attr), method=InterfaceMethod.UNSUPPORTED),
    )

    connection_payload = get_connection_from_interface(
        interface, network_manager, for_update=True
    )

    assert unsupported not in connection_payload
    assert connection_payload[kept]["method"].value == "auto"


@pytest.mark.parametrize(
    ("method", "addresses", "nm_method"),
    [
        pytest.param(InterfaceMethod.AUTO, [], "auto", id="auto"),
        pytest.param(
            InterfaceMethod.STATIC,
            [IPv6Interface("2001:db8::5/64")],
            "manual",
            id="static",
        ),
        pytest.param(InterfaceMethod.DISABLED, [], "link-local", id="disabled"),
    ],
)
async def test_generate_ipv6_addr_gen_mode_and_privacy(
    network_manager: NetworkManager,
    method: InterfaceMethod,
    addresses: list[IPv6Interface],
    nm_method: str,
):
    """Test addr-gen-mode and ip6-privacy are written for every IPv6 method."""
    interface = Interface.from_dbus_interface(
        network_manager.get(TEST_INTERFACE_ETH_NAME)
    )
    interface.ipv6setting = Ip6Setting(
        method=method,
        address=addresses,
        gateway=None,
        route_metric=None,
        nameservers=[],
        addr_gen_mode=InterfaceAddrGenMode.EUI64,
        ip6_privacy=InterfaceIp6Privacy.ENABLED,
    )

    connection_payload = get_connection_from_interface(interface, network_manager)

    assert connection_payload["ipv6"]["method"].value == nm_method
    assert connection_payload["ipv6"]["addr-gen-mode"].value == 0
    assert connection_payload["ipv6"]["ip6-privacy"].value == 2
