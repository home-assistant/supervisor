"""Payload generators for DBUS communication."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from dbus_fast import Variant

from ....host.configuration import Ip6Setting, IpSetting, VlanConfig
from ....host.const import (
    InterfaceAddrGenMode,
    InterfaceIp6Privacy,
    InterfaceMethod,
    InterfaceType,
    MulticastDnsMode,
)
from ...const import (
    InterfaceAddrGenMode as NMInterfaceAddrGenMode,
    InterfaceIp6Privacy as NMInterfaceIp6Privacy,
    MulticastDnsValue,
    VlanFlags,
)
from .. import NetworkManager
from . import (
    CONF_ATTR_802_ETHERNET,
    CONF_ATTR_802_ETHERNET_ASSIGNED_MAC,
    CONF_ATTR_802_WIRELESS,
    CONF_ATTR_802_WIRELESS_ASSIGNED_MAC,
    CONF_ATTR_802_WIRELESS_MODE,
    CONF_ATTR_802_WIRELESS_POWERSAVE,
    CONF_ATTR_802_WIRELESS_SECURITY,
    CONF_ATTR_802_WIRELESS_SECURITY_AUTH_ALG,
    CONF_ATTR_802_WIRELESS_SECURITY_KEY_MGMT,
    CONF_ATTR_802_WIRELESS_SECURITY_PSK,
    CONF_ATTR_802_WIRELESS_SSID,
    CONF_ATTR_CONNECTION,
    CONF_ATTR_CONNECTION_AUTOCONNECT,
    CONF_ATTR_CONNECTION_ID,
    CONF_ATTR_CONNECTION_LLMNR,
    CONF_ATTR_CONNECTION_MDNS,
    CONF_ATTR_CONNECTION_TYPE,
    CONF_ATTR_CONNECTION_UUID,
    CONF_ATTR_IP_ADDRESS_DATA,
    CONF_ATTR_IP_DNS,
    CONF_ATTR_IP_GATEWAY,
    CONF_ATTR_IP_METHOD,
    CONF_ATTR_IP_ROUTE_METRIC,
    CONF_ATTR_IPV4,
    CONF_ATTR_IPV6,
    CONF_ATTR_IPV6_ADDR_GEN_MODE,
    CONF_ATTR_IPV6_PRIVACY,
    CONF_ATTR_MATCH,
    CONF_ATTR_MATCH_PATH,
    CONF_ATTR_VLAN,
    CONF_ATTR_VLAN_FLAGS,
    CONF_ATTR_VLAN_ID,
    CONF_ATTR_VLAN_PARENT,
)

if TYPE_CHECKING:
    from ....host.configuration import Interface


MULTICAST_DNS_MODE_VALUE_MAPPING = {
    MulticastDnsMode.DEFAULT: MulticastDnsValue.DEFAULT,
    MulticastDnsMode.OFF: MulticastDnsValue.OFF,
    MulticastDnsMode.RESOLVE: MulticastDnsValue.RESOLVE,
    MulticastDnsMode.ANNOUNCE: MulticastDnsValue.ANNOUNCE,
}


def _get_ipv4_connection_settings(ipv4setting: IpSetting | None) -> dict:
    ipv4 = {}
    if not ipv4setting or ipv4setting.method == InterfaceMethod.AUTO:
        ipv4[CONF_ATTR_IP_METHOD] = Variant("s", "auto")
    elif ipv4setting.method == InterfaceMethod.DISABLED:
        ipv4[CONF_ATTR_IP_METHOD] = Variant("s", "disabled")
    elif ipv4setting.method == InterfaceMethod.STATIC:
        ipv4[CONF_ATTR_IP_METHOD] = Variant("s", "manual")

        address_data = []
        for address in ipv4setting.address:
            address_data.append(
                {
                    "address": Variant("s", str(address.ip)),
                    "prefix": Variant("u", int(address.with_prefixlen.split("/")[-1])),
                }
            )

        ipv4[CONF_ATTR_IP_ADDRESS_DATA] = Variant("aa{sv}", address_data)
        if ipv4setting.gateway:
            ipv4[CONF_ATTR_IP_GATEWAY] = Variant("s", str(ipv4setting.gateway))
    else:
        raise RuntimeError("Invalid IPv4 InterfaceMethod")

    if ipv4setting:
        if ipv4setting.route_metric is not None:
            ipv4[CONF_ATTR_IP_ROUTE_METRIC] = Variant("i", ipv4setting.route_metric)

        if ipv4setting.nameservers and ipv4setting.method in (
            InterfaceMethod.AUTO,
            InterfaceMethod.STATIC,
        ):
            nameservers = ipv4setting.nameservers if ipv4setting else []
            ipv4[CONF_ATTR_IP_DNS] = Variant(
                "au",
                [socket.htonl(int(ip_address)) for ip_address in nameservers],
            )

    return ipv4


def _get_ipv6_connection_settings(
    ipv6setting: Ip6Setting | None, support_addr_gen_mode_defaults: bool = False
) -> dict:
    ipv6 = {}
    if not ipv6setting or ipv6setting.method == InterfaceMethod.AUTO:
        ipv6[CONF_ATTR_IP_METHOD] = Variant("s", "auto")
        if ipv6setting:
            if ipv6setting.addr_gen_mode == InterfaceAddrGenMode.EUI64:
                ipv6[CONF_ATTR_IPV6_ADDR_GEN_MODE] = Variant(
                    "i", NMInterfaceAddrGenMode.EUI64.value
                )
            elif (
                not support_addr_gen_mode_defaults
                or ipv6setting.addr_gen_mode == InterfaceAddrGenMode.STABLE_PRIVACY
            ):
                ipv6[CONF_ATTR_IPV6_ADDR_GEN_MODE] = Variant(
                    "i", NMInterfaceAddrGenMode.STABLE_PRIVACY.value
                )
            elif ipv6setting.addr_gen_mode == InterfaceAddrGenMode.DEFAULT_OR_EUI64:
                ipv6[CONF_ATTR_IPV6_ADDR_GEN_MODE] = Variant(
                    "i", NMInterfaceAddrGenMode.DEFAULT_OR_EUI64.value
                )
            else:
                ipv6[CONF_ATTR_IPV6_ADDR_GEN_MODE] = Variant(
                    "i", NMInterfaceAddrGenMode.DEFAULT.value
                )

            if ipv6setting.ip6_privacy == InterfaceIp6Privacy.DISABLED:
                ipv6[CONF_ATTR_IPV6_PRIVACY] = Variant(
                    "i", NMInterfaceIp6Privacy.DISABLED.value
                )
            elif ipv6setting.ip6_privacy == InterfaceIp6Privacy.ENABLED_PREFER_PUBLIC:
                ipv6[CONF_ATTR_IPV6_PRIVACY] = Variant(
                    "i", NMInterfaceIp6Privacy.ENABLED_PREFER_PUBLIC.value
                )
            elif ipv6setting.ip6_privacy == InterfaceIp6Privacy.ENABLED:
                ipv6[CONF_ATTR_IPV6_PRIVACY] = Variant(
                    "i", NMInterfaceIp6Privacy.ENABLED.value
                )
            else:
                ipv6[CONF_ATTR_IPV6_PRIVACY] = Variant(
                    "i", NMInterfaceIp6Privacy.DEFAULT.value
                )
    elif ipv6setting.method == InterfaceMethod.DISABLED:
        ipv6[CONF_ATTR_IP_METHOD] = Variant("s", "link-local")
    elif ipv6setting.method == InterfaceMethod.STATIC:
        ipv6[CONF_ATTR_IP_METHOD] = Variant("s", "manual")

        address_data = []
        for address in ipv6setting.address:
            address_data.append(
                {
                    "address": Variant("s", str(address.ip)),
                    "prefix": Variant("u", int(address.with_prefixlen.split("/")[-1])),
                }
            )

        ipv6[CONF_ATTR_IP_ADDRESS_DATA] = Variant("aa{sv}", address_data)
        if ipv6setting.gateway:
            ipv6[CONF_ATTR_IP_GATEWAY] = Variant("s", str(ipv6setting.gateway))
    else:
        raise RuntimeError("Invalid IPv6 InterfaceMethod")

    if ipv6setting:
        if ipv6setting.route_metric is not None:
            ipv6[CONF_ATTR_IP_ROUTE_METRIC] = Variant("i", ipv6setting.route_metric)

        if ipv6setting.nameservers and ipv6setting.method in (
            InterfaceMethod.AUTO,
            InterfaceMethod.STATIC,
        ):
            nameservers = ipv6setting.nameservers if ipv6setting else []
            ipv6[CONF_ATTR_IP_DNS] = Variant(
                "aay",
                [ip_address.packed for ip_address in nameservers],
            )

    return ipv6


def _map_mdns_setting(mode: MulticastDnsMode | None) -> MulticastDnsValue:
    if mode is None:
        return MulticastDnsValue.DEFAULT

    return MULTICAST_DNS_MODE_VALUE_MAPPING.get(mode, MulticastDnsValue.DEFAULT)


def get_connection_from_interface(
    interface: Interface,
    network_manager: NetworkManager,
    name: str | None = None,
    uuid: str | None = None,
    *,
    autoconnect: bool = True,
    for_update: bool = False,
) -> dict[str, dict[str, Variant]]:
    """Generate message argument for network interface update.

    `for_update` must be set when the result is headed for
    `NetworkSetting.update()` (merging into an existing stored profile), as
    opposed to `NetworkManager.add_connection()`/`add_and_activate_connection()`
    (creating a brand new one). It controls whether clearing Wi-Fi security
    is expressed as an explicit-empty-section sentinel (only meaningful to
    `NetworkSetting.update()`'s own merge logic, see `_merge_settings_attribute()`)
    or by omitting the section entirely (required for a new connection, since
    NetworkManager receives this settings hash as-is with no merge step of its
    own - a present-but-empty `802-11-wireless-security` section would still
    instantiate one with an unset `key-mgmt`, which NetworkManager's connection
    verify rejects).
    """
    # Simple input check to ensure it is safe to cast this for type checker
    if interface.type == InterfaceType.VLAN and not interface.vlan:
        raise ValueError("Interface has type vlan but no vlan config!")

    # Generate/Update ID/name
    if not name or not name.startswith("Supervisor"):
        name = f"Supervisor {interface.name}"

    if interface.type == InterfaceType.ETHERNET:
        iftype = "802-3-ethernet"
    elif interface.type == InterfaceType.WIRELESS:
        iftype = "802-11-wireless"
    else:
        iftype = interface.type

    # Generate UUID
    if not uuid:
        uuid = str(uuid4())

    llmnr = _map_mdns_setting(interface.llmnr)
    mdns = _map_mdns_setting(interface.mdns)

    conn: dict[str, dict[str, Variant]] = {
        CONF_ATTR_CONNECTION: {
            CONF_ATTR_CONNECTION_ID: Variant("s", name),
            CONF_ATTR_CONNECTION_UUID: Variant("s", uuid),
            CONF_ATTR_CONNECTION_TYPE: Variant("s", iftype),
            CONF_ATTR_CONNECTION_LLMNR: Variant("i", int(llmnr)),
            CONF_ATTR_CONNECTION_MDNS: Variant("i", int(mdns)),
            CONF_ATTR_CONNECTION_AUTOCONNECT: Variant("b", autoconnect),
        },
    }

    if interface.type != InterfaceType.VLAN:
        if interface.path:
            conn[CONF_ATTR_MATCH] = {
                CONF_ATTR_MATCH_PATH: Variant("as", [interface.path])
            }
        else:
            conn[CONF_ATTR_CONNECTION]["interface-name"] = Variant("s", interface.name)

    # Omitting a section leaves the stored one untouched on update
    if not (
        interface.ipv4setting
        and interface.ipv4setting.method == InterfaceMethod.UNSUPPORTED
    ):
        conn[CONF_ATTR_IPV4] = _get_ipv4_connection_settings(interface.ipv4setting)

    if not (
        interface.ipv6setting
        and interface.ipv6setting.method == InterfaceMethod.UNSUPPORTED
    ):
        conn[CONF_ATTR_IPV6] = _get_ipv6_connection_settings(
            interface.ipv6setting, network_manager.version >= "1.40.0"
        )

    if interface.type == InterfaceType.ETHERNET:
        conn[CONF_ATTR_802_ETHERNET] = {
            CONF_ATTR_802_ETHERNET_ASSIGNED_MAC: Variant("s", "preserve")
        }
    elif interface.type == InterfaceType.VLAN:
        parent = cast(VlanConfig, interface.vlan).interface
        if (
            parent
            and parent in network_manager
            and (parent_connection := network_manager.get(parent).connection)
        ):
            parent = parent_connection.uuid

        conn[CONF_ATTR_VLAN] = {
            CONF_ATTR_VLAN_ID: Variant("u", cast(VlanConfig, interface.vlan).id),
            CONF_ATTR_VLAN_PARENT: Variant("s", parent),
            CONF_ATTR_VLAN_FLAGS: Variant("u", VlanFlags.REORDER_HEADERS.value),
        }
    elif interface.type == InterfaceType.WIRELESS:
        mode = interface.wifi.mode.value if interface.wifi else "infrastructure"
        wireless = {
            CONF_ATTR_802_WIRELESS_ASSIGNED_MAC: Variant("s", "preserve"),
            CONF_ATTR_802_WIRELESS_MODE: Variant("s", mode),
            CONF_ATTR_802_WIRELESS_POWERSAVE: Variant("i", 0),
        }
        if interface.wifi and interface.wifi.ssid:
            wireless[CONF_ATTR_802_WIRELESS_SSID] = Variant("ay", interface.wifi.ssid)

        conn[CONF_ATTR_802_WIRELESS] = wireless

        if interface.wifi and interface.wifi.auth == "unsupported":
            # A profile whose auth method we don't understand well enough to
            # safely regenerate (see `AuthMethod.UNSUPPORTED`) - leave its
            # existing `802-11-wireless-security` section (and the
            # `802-11-wireless.security` reference) completely untouched
            # rather than risk corrupting or clearing it.
            pass
        elif interface.wifi and interface.wifi.auth != "open":
            wireless["security"] = Variant("s", CONF_ATTR_802_WIRELESS_SECURITY)
            wireless_security = {}
            if interface.wifi.auth == "wep":
                wireless_security[CONF_ATTR_802_WIRELESS_SECURITY_AUTH_ALG] = Variant(
                    "s", "open"
                )
                wireless_security[CONF_ATTR_802_WIRELESS_SECURITY_KEY_MGMT] = Variant(
                    "s", "none"
                )
            elif interface.wifi.auth == "wpa-psk":
                wireless_security[CONF_ATTR_802_WIRELESS_SECURITY_AUTH_ALG] = Variant(
                    "s", "open"
                )
                wireless_security[CONF_ATTR_802_WIRELESS_SECURITY_KEY_MGMT] = Variant(
                    "s", "wpa-psk"
                )
            elif interface.wifi.auth == "sae":
                wireless_security[CONF_ATTR_802_WIRELESS_SECURITY_KEY_MGMT] = Variant(
                    "s", "sae"
                )

            if interface.wifi.psk:
                wireless_security[CONF_ATTR_802_WIRELESS_SECURITY_PSK] = Variant(
                    "s", interface.wifi.psk
                )
            conn[CONF_ATTR_802_WIRELESS_SECURITY] = wireless_security
        elif for_update:
            # No security requested, and this is merging into an existing
            # stored profile: explicitly clear any previously stored
            # 802-11-wireless-security section instead of leaving it
            # untouched. `NetworkSetting.update()` only merges sections that
            # are present, so an old WPA/WEP section (and its PSK) would
            # otherwise survive a switch to open auth. An empty dict here
            # tells it to remove the section instead of merging it.
            conn[CONF_ATTR_802_WIRELESS_SECURITY] = {}
            # Also clear the `802-11-wireless.security` reference property.
            # `NetworkSetting.update()` merges (rather than replaces) the
            # `802-11-wireless` section, so a stale reference pointing at
            # the now-removed security section would otherwise survive and
            # NetworkManager can reject the resulting profile as invalid.
            wireless["security"] = Variant("s", "")
        # else: creating a brand new connection - just omit the security
        # section and reference entirely instead of sending the clear
        # sentinel. There's nothing to clear yet, and unlike `update()`,
        # `add_connection()`/`add_and_activate_connection()` hand this hash
        # to NetworkManager unchanged, which would otherwise instantiate an
        # empty `802-11-wireless-security` setting and reject the connection
        # for missing `key-mgmt`.

    return conn
