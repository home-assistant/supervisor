"""Network objects for host manager."""

from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Interface, IPv6Address, IPv6Interface
import logging
import socket

from ..dbus.const import (
    ConnectionState,
    ConnectionStateFlags,
    DeviceType,
    InterfaceAddrGenMode as NMInterfaceAddrGenMode,
    InterfaceIp6Privacy as NMInterfaceIp6Privacy,
    InterfaceMethod as NMInterfaceMethod,
    MulticastDnsValue,
    VlanFlags,
)
from ..dbus.network.connection import NetworkConnection
from ..dbus.network.interface import NetworkInterface
from ..dbus.network.setting import NetworkSetting, connection_matches_device
from .const import (
    AuthMethod,
    InterfaceAddrGenMode,
    InterfaceIp6Privacy,
    InterfaceMethod,
    InterfaceType,
    MulticastDnsMode,
    WifiMode,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

_MULTICAST_DNS_VALUE_MODE_MAPPING: dict[int, MulticastDnsMode] = {
    MulticastDnsValue.DEFAULT.value: MulticastDnsMode.DEFAULT,
    MulticastDnsValue.OFF.value: MulticastDnsMode.OFF,
    MulticastDnsValue.RESOLVE.value: MulticastDnsMode.RESOLVE,
    MulticastDnsValue.ANNOUNCE.value: MulticastDnsMode.ANNOUNCE,
}


def ssid_to_str(ssid: bytes) -> str:
    """Return an SSID for display, SSIDs are arbitrary bytes without an encoding."""
    return ssid.decode(errors="replace")


@dataclass(slots=True)
class AccessPoint:
    """Represent a wifi configuration."""

    mode: WifiMode
    ssid: bytes
    mac: str
    frequency: int
    signal: int


@dataclass(slots=True)
class IpConfig:
    """Represent a (current) IP configuration."""

    address: list[IPv4Interface | IPv6Interface]
    gateway: IPv4Address | IPv6Address | None
    nameservers: list[IPv4Address | IPv6Address]
    ready: bool | None


@dataclass(slots=True)
class IpSetting:
    """Represent a user IP setting."""

    method: InterfaceMethod
    address: list[IPv4Interface | IPv6Interface]
    gateway: IPv4Address | IPv6Address | None
    route_metric: int | None
    nameservers: list[IPv4Address | IPv6Address]


@dataclass(slots=True)
class Ip6Setting(IpSetting):
    """Represent a user IPv6 setting."""

    addr_gen_mode: InterfaceAddrGenMode = InterfaceAddrGenMode.DEFAULT
    ip6_privacy: InterfaceIp6Privacy = InterfaceIp6Privacy.DEFAULT


@dataclass(slots=True)
class WifiConfig:
    """Represent a wifi configuration."""

    mode: WifiMode
    ssid: bytes
    auth: AuthMethod
    psk: str | None
    signal: int | None
    # SSID of the currently connected access point, from the device's active
    # connection rather than the stored profile - unlike `ssid` above, this
    # reflects observed state and is `None` when not actually connected.
    active_ssid: bytes | None = None


@dataclass(slots=True)
class VlanConfig:
    """Represent a vlan configuration."""

    id: int
    # Note: On VLAN creation, parent is the interface name, but in the NetworkManager
    # config the parent is set to the connection UUID in get_connection_from_interface().
    # On network update (which we call in apply_changes() on VLAN creation), the
    # parent is then set to that connection UUID in _map_nm_vlan(), hence we always
    # operate with a connection UUID as interface!
    interface: str | None


@dataclass(slots=True)
class Interface:
    """Represent a host network interface."""

    name: str
    mac: str
    path: str
    enabled: bool
    connected: bool
    primary: bool
    type: InterfaceType
    ipv4: IpConfig | None
    ipv4setting: IpSetting | None
    ipv6: IpConfig | None
    ipv6setting: Ip6Setting | None
    wifi: WifiConfig | None
    vlan: VlanConfig | None
    mdns: MulticastDnsMode | None
    llmnr: MulticastDnsMode | None
    # Stored settings outside the model whose value Supervisor would overwrite
    unsupported_settings: list[str] = field(default_factory=list)

    def equals_dbus_interface(self, inet: NetworkInterface) -> bool:
        """Return true if this represents the dbus interface."""
        if not inet.settings:
            return False

        return self.matches_settings(inet, inet.settings)

    def matches_settings(
        self, inet: NetworkInterface, settings: NetworkSetting
    ) -> bool:
        """Return true if given settings represent this interface.

        Unlike `equals_dbus_interface()`, this does not require `settings` to
        come from an active connection (`inet.settings`), so it can also be
        used against settings resolved independent of activation (see
        `NetworkManager.find_connection_settings()`).
        """
        # Special handling for VLAN interfaces
        if self.type == InterfaceType.VLAN and inet.type == DeviceType.VLAN:
            if not self.vlan:
                raise RuntimeError("VLAN information missing")

            if settings.vlan:
                # For VLANs, compare by VLAN id and parent interface
                return (
                    settings.vlan.id == self.vlan.id
                    and settings.vlan.parent == self.vlan.interface
                )
            return False

        if (self.type, inet.type) not in [
            (InterfaceType.ETHERNET, DeviceType.ETHERNET),
            (InterfaceType.WIRELESS, DeviceType.WIRELESS),
        ]:
            return False

        return connection_matches_device(
            settings, interface_name=self.name, path=self.path
        )

    @staticmethod
    def from_dbus_interface(
        inet: NetworkInterface, resolved_settings: NetworkSetting | None = None
    ) -> Interface:
        """Coerce a dbus interface into normal Interface.

        `resolved_settings` allows passing in connection settings resolved
        independent of activation (e.g. via `NetworkManager.find_connection_settings()`)
        so config remains visible/usable even when the device has no active
        connection. When omitted, behavior is unchanged: settings are only
        available through `inet.settings` (i.e. an active connection).
        """
        settings = resolved_settings or inet.settings
        if settings and settings.ipv4:
            ipv4_setting = IpSetting(
                method=Interface._map_nm_method(settings.ipv4.method),
                address=[
                    IPv4Interface(f"{ip.address}/{ip.prefix}")
                    for ip in settings.ipv4.address_data
                ]
                if settings.ipv4.address_data
                else [],
                gateway=IPv4Address(settings.ipv4.gateway)
                if settings.ipv4.gateway
                else None,
                route_metric=settings.ipv4.route_metric,
                nameservers=[IPv4Address(socket.ntohl(ip)) for ip in settings.ipv4.dns]
                if settings.ipv4.dns
                else [],
            )
        else:
            ipv4_setting = IpSetting(InterfaceMethod.DISABLED, [], None, None, [])

        if settings and settings.ipv6:
            ipv6_setting = Ip6Setting(
                method=Interface._map_nm_method(settings.ipv6.method, ipv6=True),
                addr_gen_mode=Interface._map_nm_addr_gen_mode(
                    settings.ipv6.addr_gen_mode
                ),
                ip6_privacy=Interface._map_nm_ip6_privacy(settings.ipv6.ip6_privacy),
                address=[
                    IPv6Interface(f"{ip.address}/{ip.prefix}")
                    for ip in settings.ipv6.address_data
                ]
                if settings.ipv6.address_data
                else [],
                gateway=IPv6Address(settings.ipv6.gateway)
                if settings.ipv6.gateway
                else None,
                route_metric=settings.ipv6.route_metric,
                nameservers=[IPv6Address(bytes(ip)) for ip in settings.ipv6.dns]
                if settings.ipv6.dns
                else [],
            )
        else:
            ipv6_setting = Ip6Setting(InterfaceMethod.DISABLED, [], None, None, [])

        ipv4_ready = (
            inet.connection is not None
            and ConnectionStateFlags.IP4_READY in inet.connection.state_flags
        )
        ipv6_ready = (
            inet.connection is not None
            and ConnectionStateFlags.IP6_READY in inet.connection.state_flags
        )

        if settings and settings.connection:
            mdns = settings.connection.mdns
            llmnr = settings.connection.llmnr
        else:
            mdns = None
            llmnr = None

        return Interface(
            name=inet.interface_name,
            mac=inet.hw_address,
            path=inet.path,
            enabled=inet.settings is not None,
            connected=Interface._map_nm_connected(inet.connection),
            primary=inet.primary,
            type=Interface._map_nm_type(inet.type),
            ipv4=IpConfig(
                address=inet.connection.ipv4.address
                if inet.connection.ipv4.address
                else [],
                gateway=inet.connection.ipv4.gateway,
                nameservers=inet.connection.ipv4.nameservers
                if inet.connection.ipv4.nameservers
                else [],
                ready=ipv4_ready,
            )
            if inet.connection and inet.connection.ipv4
            else IpConfig([], None, [], ipv4_ready),
            ipv4setting=ipv4_setting,
            ipv6=IpConfig(
                address=inet.connection.ipv6.address
                if inet.connection.ipv6.address
                else [],
                gateway=inet.connection.ipv6.gateway,
                nameservers=inet.connection.ipv6.nameservers
                if inet.connection.ipv6.nameservers
                else [],
                ready=ipv6_ready,
            )
            if inet.connection and inet.connection.ipv6
            else IpConfig([], None, [], ipv6_ready),
            ipv6setting=ipv6_setting,
            wifi=Interface._map_nm_wifi(inet, settings),
            vlan=Interface._map_nm_vlan(inet),
            mdns=Interface._map_nm_multicast_dns(mdns),
            llmnr=Interface._map_nm_multicast_dns(llmnr),
            unsupported_settings=Interface._map_nm_unsupported_settings(inet, settings),
        )

    @property
    def supervisor_managed(self) -> bool:
        """Return true if Supervisor can write back what it reads from the profile.

        Settings Supervisor doesn't write (e.g. extra routes) don't affect this,
        a value Supervisor can't write in a field it does write does.
        """
        if self.unsupported_settings:
            return False

        if self.wifi and self.wifi.auth == AuthMethod.UNSUPPORTED:
            return False

        for setting in (self.ipv4setting, self.ipv6setting):
            if not setting:
                continue
            if setting.method == InterfaceMethod.UNSUPPORTED:
                return False
            # Only written for static, other methods clear them
            if setting.method != InterfaceMethod.STATIC and (
                setting.address or setting.gateway
            ):
                return False

        return True

    @staticmethod
    def _map_nm_method(method: str | None, *, ipv6: bool = False) -> InterfaceMethod:
        """Map IP interface method."""
        match method:
            case NMInterfaceMethod.AUTO:
                return InterfaceMethod.AUTO
            case NMInterfaceMethod.MANUAL:
                return InterfaceMethod.STATIC
            case None:
                return InterfaceMethod.DISABLED
            # Supervisor writes disabled IPv6 as link-local, which keeps
            # link-local addressing that NM's own disabled turns off
            case NMInterfaceMethod.DISABLED if not ipv6:
                return InterfaceMethod.DISABLED
            case NMInterfaceMethod.LINK_LOCAL if ipv6:
                return InterfaceMethod.DISABLED
            case _:
                return InterfaceMethod.UNSUPPORTED

    @staticmethod
    def _map_nm_addr_gen_mode(addr_gen_mode: int | None) -> InterfaceAddrGenMode:
        """Map IPv6 interface addr_gen_mode.

        NetworkManager omits the addr_gen_mode property when set to DEFAULT, so we
        treat None as DEFAULT here.
        """
        mapping = {
            NMInterfaceAddrGenMode.EUI64.value: InterfaceAddrGenMode.EUI64,
            NMInterfaceAddrGenMode.STABLE_PRIVACY.value: InterfaceAddrGenMode.STABLE_PRIVACY,
            NMInterfaceAddrGenMode.DEFAULT_OR_EUI64.value: InterfaceAddrGenMode.DEFAULT_OR_EUI64,
            NMInterfaceAddrGenMode.DEFAULT.value: InterfaceAddrGenMode.DEFAULT,
            None: InterfaceAddrGenMode.DEFAULT,
        }

        if addr_gen_mode not in mapping:
            _LOGGER.warning(
                "Unknown addr_gen_mode value from NetworkManager: %s", addr_gen_mode
            )

        return mapping.get(addr_gen_mode, InterfaceAddrGenMode.DEFAULT)

    @staticmethod
    def _map_nm_ip6_privacy(ip6_privacy: int | None) -> InterfaceIp6Privacy:
        """Map IPv6 interface ip6_privacy.

        NetworkManager omits the ip6_privacy property when set to DEFAULT, so we
        treat None as DEFAULT here.
        """
        mapping = {
            NMInterfaceIp6Privacy.DISABLED.value: InterfaceIp6Privacy.DISABLED,
            NMInterfaceIp6Privacy.ENABLED_PREFER_PUBLIC.value: InterfaceIp6Privacy.ENABLED_PREFER_PUBLIC,
            NMInterfaceIp6Privacy.ENABLED.value: InterfaceIp6Privacy.ENABLED,
            NMInterfaceIp6Privacy.DEFAULT.value: InterfaceIp6Privacy.DEFAULT,
            None: InterfaceIp6Privacy.DEFAULT,
        }

        if ip6_privacy not in mapping:
            _LOGGER.warning(
                "Unknown ip6_privacy value from NetworkManager: %s", ip6_privacy
            )

        return mapping.get(ip6_privacy, InterfaceIp6Privacy.DEFAULT)

    @staticmethod
    def _map_nm_connected(connection: NetworkConnection | None) -> bool:
        """Map connectivity state."""
        if not connection:
            return False

        return connection.state in (
            ConnectionState.ACTIVATED,
            ConnectionState.ACTIVATING,
        )

    @staticmethod
    def _map_nm_type(device_type: int) -> InterfaceType:
        match device_type:
            case DeviceType.ETHERNET.value:
                return InterfaceType.ETHERNET
            case DeviceType.WIRELESS.value:
                return InterfaceType.WIRELESS
            case DeviceType.VLAN.value:
                return InterfaceType.VLAN
            case _:
                raise ValueError(f"Invalid device type: {device_type}")

    @staticmethod
    def _map_nm_wifi(
        inet: NetworkInterface, settings: NetworkSetting | None
    ) -> WifiConfig | None:
        """Create mapping to nm wifi property."""
        if inet.type != DeviceType.WIRELESS or not settings:
            return None

        # Authentication and PSK
        auth = AuthMethod.OPEN
        psk = None
        if settings.wireless_security:
            match settings.wireless_security.key_mgmt:
                # Supervisor writes WEP with open system authentication only
                case "none" if settings.wireless_security.auth_alg in (None, "open"):
                    auth = AuthMethod.WEP
                case "wpa-psk":
                    auth = AuthMethod.WPA_PSK
                    psk = settings.wireless_security.psk
                case "sae":
                    auth = AuthMethod.SAE
                    psk = settings.wireless_security.psk
                case _:
                    # An auth method we don't understand (wpa-eap, owe, ...)
                    # - report it as such (rather than hiding the
                    # profile/observed state entirely, see below) but leave
                    # `psk` unset; only refuse it on write.
                    _LOGGER.warning(
                        "Auth method %s for network interface %s unsupported, reporting as such",
                        settings.wireless_security.key_mgmt,
                        inet.interface_name,
                    )
                    auth = AuthMethod.UNSUPPORTED

        # WifiMode
        mode = WifiMode.INFRASTRUCTURE
        if settings.wireless and settings.wireless.mode:
            mode = WifiMode(settings.wireless.mode)

        # Signal and SSID of the currently connected access point (observed
        # state) - distinct from `ssid` above, which is the stored profile's
        # desired SSID and may not match what's actually connected (or
        # anything, if not connected at all).
        if inet.wireless and inet.wireless.active:
            signal = inet.wireless.active.strength
            active_ssid = inet.wireless.active.ssid
        else:
            signal = None
            active_ssid = None

        return WifiConfig(
            mode=mode,
            ssid=settings.wireless.ssid if settings.wireless else b"",
            auth=auth,
            psk=psk,
            signal=signal,
            active_ssid=active_ssid,
        )

    @staticmethod
    def _map_nm_unsupported_settings(
        inet: NetworkInterface, settings: NetworkSetting | None
    ) -> list[str]:
        """Return stored settings Supervisor writes but can't represent the value of."""
        if not settings:
            return []

        unsupported: list[str] = []
        if (
            inet.type == DeviceType.ETHERNET
            and settings.ethernet
            and settings.ethernet.assigned_mac not in (None, "preserve")
        ):
            unsupported.append("802-3-ethernet.assigned-mac-address")

        if inet.type == DeviceType.WIRELESS and settings.wireless:
            if settings.wireless.assigned_mac not in (None, "preserve"):
                unsupported.append("802-11-wireless.assigned-mac-address")
            if settings.wireless.powersave not in (None, 0):
                unsupported.append("802-11-wireless.powersave")

        if (
            inet.type == DeviceType.VLAN
            and settings.vlan
            and settings.vlan.flags not in (None, VlanFlags.REORDER_HEADERS)
        ):
            unsupported.append("vlan.flags")

        return unsupported

    @staticmethod
    def _map_nm_vlan(inet: NetworkInterface) -> VlanConfig | None:
        """Create mapping to nm vlan property."""
        if inet.type != DeviceType.VLAN or not inet.settings or not inet.settings.vlan:
            return None

        return VlanConfig(inet.settings.vlan.id, inet.settings.vlan.parent)

    @staticmethod
    def _map_nm_multicast_dns(mode: int | None) -> MulticastDnsMode | None:
        if mode is None:
            return None

        return _MULTICAST_DNS_VALUE_MODE_MAPPING.get(mode)


@dataclass(slots=True)
class ResolvedInterface:
    """An `Interface` paired with v2 config-resolution bookkeeping.

    `has_profile` is true if a stored connection profile was found for the
    interface (active or not, via `NetworkManager.find_connection_settings()`)
    - used by the v2 API to decide whether `config` should be `null`.
    `enabled` reflects the resolved profile's autoconnect setting (`True` when
    there is no profile), independent of `Interface.enabled`'s v1
    activation-based semantics.
    """

    interface: Interface
    has_profile: bool
    enabled: bool
