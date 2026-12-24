"""Connection object for Network Manager."""

from copy import deepcopy
import logging
from typing import Any

from dbus_fast import Variant
from dbus_fast.aio.message_bus import MessageBus

from ...const import DBUS_NAME_NM, ConnectionFlags, MulticastDnsValue
from ...interface import DBusInterface
from ...utils import dbus_connected, dbus_signal_callback
from ..configuration import (
    ConnectionProperties,
    EthernetProperties,
    Ip4Properties,
    Ip6Properties,
    IpAddress,
    MatchProperties,
    VlanProperties,
    WirelessProperties,
    WirelessSecurityProperties,
)

CONF_ATTR_CONNECTION = "connection"
CONF_ATTR_MATCH = "match"
CONF_ATTR_802_ETHERNET = "802-3-ethernet"
CONF_ATTR_802_WIRELESS = "802-11-wireless"
CONF_ATTR_802_WIRELESS_SECURITY = "802-11-wireless-security"
CONF_ATTR_VLAN = "vlan"
CONF_ATTR_IPV4 = "ipv4"
CONF_ATTR_IPV6 = "ipv6"
CONF_ATTR_USER = "user"

CONF_ATTR_CONNECTION_ID = "id"
CONF_ATTR_CONNECTION_UUID = "uuid"
CONF_ATTR_CONNECTION_TYPE = "type"
CONF_ATTR_CONNECTION_LLMNR = "llmnr"
CONF_ATTR_CONNECTION_MDNS = "mdns"
CONF_ATTR_CONNECTION_AUTOCONNECT = "autoconnect"
CONF_ATTR_CONNECTION_INTERFACE_NAME = "interface-name"

CONF_ATTR_MATCH_PATH = "path"

CONF_ATTR_USER_DATA = "data"

# Set by a tool that writes a profile for the Supervisor to take over, such as
# the Home Assistant installer through a CONFIG folder
IMPORT_MARKER_KEY = "io.home-assistant.import"
IMPORT_MARKER_VALUE = "supervisor"

CONF_ATTR_VLAN_FLAGS = "flags"
CONF_ATTR_VLAN_ID = "id"
CONF_ATTR_VLAN_PARENT = "parent"

CONF_ATTR_802_ETHERNET_ASSIGNED_MAC = "assigned-mac-address"

CONF_ATTR_802_WIRELESS_MODE = "mode"
CONF_ATTR_802_WIRELESS_ASSIGNED_MAC = "assigned-mac-address"
CONF_ATTR_802_WIRELESS_SSID = "ssid"
CONF_ATTR_802_WIRELESS_POWERSAVE = "powersave"
CONF_ATTR_802_WIRELESS_SECURITY_AUTH_ALG = "auth-alg"
CONF_ATTR_802_WIRELESS_SECURITY_KEY_MGMT = "key-mgmt"
CONF_ATTR_802_WIRELESS_SECURITY_PSK = "psk"

CONF_ATTR_IP_METHOD = "method"
CONF_ATTR_IP_ADDRESS_DATA = "address-data"
CONF_ATTR_IP_GATEWAY = "gateway"
CONF_ATTR_IP_ROUTE_METRIC = "route-metric"
CONF_ATTR_IP_DNS = "dns"

CONF_ATTR_IPV6_ADDR_GEN_MODE = "addr-gen-mode"
CONF_ATTR_IPV6_PRIVACY = "ip6-privacy"

_IP_IGNORE_FIELDS = [
    CONF_ATTR_IP_METHOD,
    CONF_ATTR_IP_ADDRESS_DATA,
    CONF_ATTR_IP_GATEWAY,
    CONF_ATTR_IP_ROUTE_METRIC,
    CONF_ATTR_IP_DNS,
    CONF_ATTR_IPV6_ADDR_GEN_MODE,
    CONF_ATTR_IPV6_PRIVACY,
    "addresses",
    "dns-data",
    "routes",
]

_LOGGER: logging.Logger = logging.getLogger(__name__)


def _merge_settings_attribute(
    base_settings: dict[str, dict[str, Variant]],
    new_settings: dict[str, dict[str, Variant]],
    attribute: str,
    *,
    ignore_current_value: list[str] | None = None,
) -> None:
    """Merge settings attribute if present.

    An empty dict for `attribute` in `new_settings` explicitly removes it
    from `base_settings` instead of being merged in as a no-op, letting a
    caller clear an entire section it doesn't otherwise own (e.g. wireless
    security when switching an interface to open auth).
    """
    if attribute not in new_settings:
        return

    if not new_settings[attribute]:
        base_settings.pop(attribute, None)
        return

    if attribute in base_settings:
        if ignore_current_value:
            for field in ignore_current_value:
                base_settings[attribute].pop(field, None)

        base_settings[attribute].update(new_settings[attribute])
    else:
        base_settings[attribute] = new_settings[attribute]


class NetworkSetting(DBusInterface):
    """Network connection setting object for Network Manager.

    https://networkmanager.dev/docs/api/1.48.0/gdbus-org.freedesktop.NetworkManager.Settings.Connection.html
    """

    bus_name: str = DBUS_NAME_NM

    def __init__(self, object_path: str) -> None:
        """Initialize NetworkConnection object."""
        self._object_path: str = object_path

        self._connection: ConnectionProperties | None = None
        self._wireless: WirelessProperties | None = None
        self._wireless_security: WirelessSecurityProperties | None = None
        self._ethernet: EthernetProperties | None = None
        self._vlan: VlanProperties | None = None
        self._ipv4: Ip4Properties | None = None
        self._ipv6: Ip6Properties | None = None
        self._match: MatchProperties | None = None
        self._user_data: dict[str, str] | None = None
        self._flags: ConnectionFlags = ConnectionFlags.NONE
        super().__init__()

    @property
    def object_path(self) -> str:
        """Object path for dbus object."""
        return self._object_path

    @property
    def connection(self) -> ConnectionProperties | None:
        """Return connection properties if any."""
        return self._connection

    @property
    def wireless(self) -> WirelessProperties | None:
        """Return wireless properties if any."""
        return self._wireless

    @property
    def wireless_security(self) -> WirelessSecurityProperties | None:
        """Return wireless security properties if any."""
        return self._wireless_security

    @property
    def ethernet(self) -> EthernetProperties | None:
        """Return Ethernet properties if any."""
        return self._ethernet

    @property
    def vlan(self) -> VlanProperties | None:
        """Return Vlan properties if any."""
        return self._vlan

    @property
    def ipv4(self) -> Ip4Properties | None:
        """Return IPv4 properties if any."""
        return self._ipv4

    @property
    def ipv6(self) -> Ip6Properties | None:
        """Return IPv6 properties if any."""
        return self._ipv6

    @property
    def match(self) -> MatchProperties | None:
        """Return match properties if any."""
        return self._match

    @property
    def user_data(self) -> dict[str, str] | None:
        """Return user data if any."""
        return self._user_data

    @property
    def flags(self) -> ConnectionFlags:
        """Return connection profile flags."""
        return self._flags

    @property
    def is_generated(self) -> bool:
        """Return true if NetworkManager generated this profile itself.

        Such a profile (e.g. the in-memory "Wired connection 1" auto-default
        on a device without a stored profile) is a fallback, not a stored
        configuration, so it is nobody's profile for ownership purposes.
        """
        return bool(
            self._flags & (ConnectionFlags.NM_GENERATED | ConnectionFlags.VOLATILE)
        )

    @dbus_connected
    async def get_settings(self) -> dict[str, Any]:
        """Return connection settings."""
        return await self.connected_dbus.Settings.Connection.call("get_settings")

    @dbus_connected
    async def update(self, settings: dict[str, dict[str, Variant]]) -> bool:
        """Update connection settings.

        Return True if the settings as normalized by NetworkManager changed.
        Secrets (e.g. Wi-Fi PSK) are not part of GetSettings, so a change to
        secrets only is not detected.
        """
        current_settings: dict[
            str, dict[str, Variant]
        ] = await self.connected_dbus.Settings.Connection.call(
            "get_settings", unpack_variants=False
        )
        new_settings = deepcopy(current_settings)

        _merge_settings_attribute(
            new_settings,
            settings,
            CONF_ATTR_CONNECTION,
            ignore_current_value=[CONF_ATTR_CONNECTION_INTERFACE_NAME],
        )
        _merge_settings_attribute(new_settings, settings, CONF_ATTR_802_ETHERNET)
        _merge_settings_attribute(new_settings, settings, CONF_ATTR_802_WIRELESS)
        _merge_settings_attribute(
            new_settings, settings, CONF_ATTR_802_WIRELESS_SECURITY
        )
        _merge_settings_attribute(new_settings, settings, CONF_ATTR_VLAN)
        _merge_settings_attribute(
            new_settings,
            settings,
            CONF_ATTR_IPV4,
            ignore_current_value=_IP_IGNORE_FIELDS,
        )
        _merge_settings_attribute(
            new_settings,
            settings,
            CONF_ATTR_IPV6,
            ignore_current_value=_IP_IGNORE_FIELDS,
        )
        _merge_settings_attribute(new_settings, settings, CONF_ATTR_MATCH)
        _merge_settings_attribute(new_settings, settings, CONF_ATTR_USER)

        await self.connected_dbus.Settings.Connection.call("update", new_settings)

        # NetworkManager normalizes the settings on update (e.g. drops
        # properties at their default value). Comparing its normalized view
        # before and after tells whether the update actually changed anything.
        updated_settings: dict[
            str, dict[str, Variant]
        ] = await self.connected_dbus.Settings.Connection.call(
            "get_settings", unpack_variants=False
        )
        return current_settings != updated_settings

    @dbus_connected
    async def delete(self) -> None:
        """Delete connection settings."""
        await self.connected_dbus.Settings.Connection.call("delete")

    async def connect(self, bus: MessageBus) -> None:
        """Get connection information."""
        await super().connect(bus)
        await self.reload()

        self.connected_dbus.Settings.Connection.on("updated", self._on_updated)

    @dbus_signal_callback
    async def _on_updated(self) -> None:
        """Reload settings on the updated signal."""
        await self.reload()

    @dbus_connected
    async def reload(self):
        """Get current settings for connection."""
        data = await self.get_settings()
        self._flags = ConnectionFlags(
            await self.connected_dbus.Settings.Connection.get("flags")
        )

        # Sections NetworkManager no longer reports must not keep stale values
        self._connection = None
        self._wireless = None
        self._wireless_security = None
        self._ethernet = None
        self._vlan = None
        self._ipv4 = None
        self._ipv6 = None
        self._match = None
        self._user_data = None

        # Get configuration settings we care about
        # See: https://networkmanager.dev/docs/api/latest/nm-settings-dbus.html
        if CONF_ATTR_CONNECTION in data:
            self._connection = ConnectionProperties(
                id=data[CONF_ATTR_CONNECTION].get(CONF_ATTR_CONNECTION_ID),
                uuid=data[CONF_ATTR_CONNECTION].get(CONF_ATTR_CONNECTION_UUID),
                type=data[CONF_ATTR_CONNECTION].get(CONF_ATTR_CONNECTION_TYPE),
                interface_name=data[CONF_ATTR_CONNECTION].get(
                    CONF_ATTR_CONNECTION_INTERFACE_NAME
                ),
                mdns=data[CONF_ATTR_CONNECTION].get(
                    CONF_ATTR_CONNECTION_MDNS, MulticastDnsValue.DEFAULT.value
                ),
                llmnr=data[CONF_ATTR_CONNECTION].get(
                    CONF_ATTR_CONNECTION_LLMNR, MulticastDnsValue.DEFAULT.value
                ),
                autoconnect=data[CONF_ATTR_CONNECTION].get(
                    CONF_ATTR_CONNECTION_AUTOCONNECT, True
                ),
            )

        if CONF_ATTR_802_ETHERNET in data:
            self._ethernet = EthernetProperties(
                assigned_mac=data[CONF_ATTR_802_ETHERNET].get(
                    CONF_ATTR_802_ETHERNET_ASSIGNED_MAC
                ),
            )

        if CONF_ATTR_802_WIRELESS in data:
            self._wireless = WirelessProperties(
                ssid=bytes(
                    data[CONF_ATTR_802_WIRELESS].get(CONF_ATTR_802_WIRELESS_SSID, [])
                ),
                assigned_mac=data[CONF_ATTR_802_WIRELESS].get(
                    CONF_ATTR_802_WIRELESS_ASSIGNED_MAC
                ),
                mode=data[CONF_ATTR_802_WIRELESS].get(CONF_ATTR_802_WIRELESS_MODE),
                powersave=data[CONF_ATTR_802_WIRELESS].get(
                    CONF_ATTR_802_WIRELESS_POWERSAVE
                ),
            )

        if CONF_ATTR_802_WIRELESS_SECURITY in data:
            self._wireless_security = WirelessSecurityProperties(
                auth_alg=data[CONF_ATTR_802_WIRELESS_SECURITY].get(
                    CONF_ATTR_802_WIRELESS_SECURITY_AUTH_ALG
                ),
                key_mgmt=data[CONF_ATTR_802_WIRELESS_SECURITY].get(
                    CONF_ATTR_802_WIRELESS_SECURITY_KEY_MGMT
                ),
                psk=data[CONF_ATTR_802_WIRELESS_SECURITY].get(
                    CONF_ATTR_802_WIRELESS_SECURITY_PSK
                ),
            )

        if CONF_ATTR_VLAN in data:
            if CONF_ATTR_VLAN_ID in data[CONF_ATTR_VLAN]:
                self._vlan = VlanProperties(
                    id=data[CONF_ATTR_VLAN][CONF_ATTR_VLAN_ID],
                    parent=data[CONF_ATTR_VLAN].get(CONF_ATTR_VLAN_PARENT),
                    flags=data[CONF_ATTR_VLAN].get(CONF_ATTR_VLAN_FLAGS),
                )
            else:
                _LOGGER.warning(
                    "Network settings for vlan connection %s missing required vlan id, cannot process it",
                    self.connection.interface_name,
                )

        if CONF_ATTR_IPV4 in data:
            address_data = None
            if ips := data[CONF_ATTR_IPV4].get(CONF_ATTR_IP_ADDRESS_DATA):
                address_data = [IpAddress(ip["address"], ip["prefix"]) for ip in ips]
            self._ipv4 = Ip4Properties(
                method=data[CONF_ATTR_IPV4].get(CONF_ATTR_IP_METHOD),
                address_data=address_data,
                gateway=data[CONF_ATTR_IPV4].get(CONF_ATTR_IP_GATEWAY),
                route_metric=data[CONF_ATTR_IPV4].get(CONF_ATTR_IP_ROUTE_METRIC),
                dns=data[CONF_ATTR_IPV4].get(CONF_ATTR_IP_DNS),
            )

        if CONF_ATTR_IPV6 in data:
            address_data = None
            if ips := data[CONF_ATTR_IPV6].get(CONF_ATTR_IP_ADDRESS_DATA):
                address_data = [IpAddress(ip["address"], ip["prefix"]) for ip in ips]
            self._ipv6 = Ip6Properties(
                method=data[CONF_ATTR_IPV6].get(CONF_ATTR_IP_METHOD),
                addr_gen_mode=data[CONF_ATTR_IPV6].get(CONF_ATTR_IPV6_ADDR_GEN_MODE),
                ip6_privacy=data[CONF_ATTR_IPV6].get(CONF_ATTR_IPV6_PRIVACY),
                address_data=address_data,
                gateway=data[CONF_ATTR_IPV6].get(CONF_ATTR_IP_GATEWAY),
                route_metric=data[CONF_ATTR_IPV6].get(CONF_ATTR_IP_ROUTE_METRIC),
                dns=data[CONF_ATTR_IPV6].get(CONF_ATTR_IP_DNS),
            )

        if CONF_ATTR_MATCH in data:
            self._match = MatchProperties(
                data[CONF_ATTR_MATCH].get(CONF_ATTR_MATCH_PATH)
            )

        if CONF_ATTR_USER in data:
            self._user_data = data[CONF_ATTR_USER].get(CONF_ATTR_USER_DATA)


def connection_is_marked_for_import(setting: NetworkSetting) -> bool:
    """Return true if setting is marked for the Supervisor to take over."""
    return (setting.user_data or {}).get(IMPORT_MARKER_KEY) == IMPORT_MARKER_VALUE


def get_import_settings(
    setting: NetworkSetting, *, interface_name: str, path: str
) -> dict[str, dict[str, Variant]]:
    """Return the update that turns a marked profile into the device's own.

    It binds the profile to the device and names it like
    `get_connection_from_interface()` does, without the marker.
    """
    connection = {CONF_ATTR_CONNECTION_ID: Variant("s", f"Supervisor {interface_name}")}
    settings: dict[str, dict[str, Variant]] = {CONF_ATTR_CONNECTION: connection}
    if path:
        settings[CONF_ATTR_MATCH] = {CONF_ATTR_MATCH_PATH: Variant("as", [path])}
    else:
        connection[CONF_ATTR_CONNECTION_INTERFACE_NAME] = Variant("s", interface_name)

    # Keep the section even when empty: NetworkManager carries the stored
    # secrets (the Wi-Fi PSK) over to an update only if every section stays
    user_data = {
        key: value
        for key, value in (setting.user_data or {}).items()
        if key != IMPORT_MARKER_KEY
    }
    settings[CONF_ATTR_USER] = {CONF_ATTR_USER_DATA: Variant("a{ss}", user_data)}
    return settings


def connection_matches_device(
    setting: NetworkSetting, *, interface_name: str, path: str
) -> bool:
    """Return true if setting's match/interface-name identifies the given device.

    Only covers the plain ethernet/wireless identity check (match by udev
    path, falling back to interface name) shared between
    `Interface.equals_dbus_interface()` and the stored-connection enumeration
    lookup in `NetworkManager.find_connection_settings()`. VLAN matching (by
    id/parent) and device-type compatibility are intentionally not part of
    this helper, they stay call-site specific.
    """
    if setting.match and setting.match.path:
        return setting.match.path == [path]

    return (
        setting.connection is not None
        and setting.connection.interface_name == interface_name
    )
