"""Which networks this machine can reach directly, and which addresses a scan will touch.

The networks come from the machine's own interface and route tables
(`ip -j -4 addr`, `ip -j -4 route`), read as text so that the parsing can be
tested without a network. Nothing is guessed: no "connect to a public address
and see which interface was used", no built-in network.
"""
from __future__ import annotations

import ipaddress
import json
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from backend.scanner.settings import ADDRESS_LIMIT

SOURCE_INTERFACE = "interface"
SOURCE_ROUTE = "route"
SOURCE_CAMERAS = "cameras"

# Interfaces that never lead to cameras: containers, bridges, the board's USB bridge.
_SKIPPED_PREFIXES = ("docker", "veth", "br-", "l4tbr")
_IP_COMMAND_TIMEOUT_SEC = 3.0
_SHORT_NETWORK = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.?$")
_RANGE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})\s*-\s*(\d{1,3}(?:\.\d{1,3}){0,3})$")


class TargetError(ValueError):
    """A target the operator typed cannot be scanned; the text is meant for the page."""


@dataclass(frozen=True)
class Interface:
    """A usable IPv4 interface: where discovery calls are sent from."""

    name: str
    address: str
    cidr: str


@dataclass(frozen=True)
class Network:
    """A network that can be offered for scanning."""

    cidr: str
    interface: Optional[str]
    source: str
    addresses: int
    selected: bool = True

    def to_public(self) -> Dict[str, Any]:
        return {"cidr": self.cidr, "interface": self.interface, "source": self.source,
                "addresses": self.addresses, "selected": self.selected}


# ── Reading the tables ───────────────────────────────────────────

def read_ip_json(table: str, timeout: float = _IP_COMMAND_TIMEOUT_SEC) -> str:
    """Output of `ip -j -4 addr` or `ip -j -4 route` ("addr" / "route"); '' when it cannot be had.

    The caller treats '' as "no information" and reports it; a missing `ip`
    tool must not break a scan of addresses that were typed in.
    """
    if table not in ("addr", "route"):
        raise ValueError("table must be 'addr' or 'route'")
    try:
        done = subprocess.run(["ip", "-j", "-4", table], capture_output=True, text=True, timeout=timeout,
                              check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _json_list(text: str) -> List[Dict[str, Any]]:
    """The entries of an `ip -j` answer; an empty list when the text is not what was expected."""
    try:
        data = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _skipped_name(name: str, hotspot_interface: Optional[str]) -> bool:
    if not name or name == "lo" or name.startswith(_SKIPPED_PREFIXES):
        return True
    return bool(hotspot_interface) and name == hotspot_interface


def _link_is_up(entry: Dict[str, Any]) -> bool:
    """True when the interface is switched on and has a carrier."""
    flags = [str(flag).upper() for flag in entry.get("flags") or []]
    if "LOOPBACK" in flags or str(entry.get("operstate", "")).upper() == "DOWN":
        return False
    if flags and ("UP" not in flags or "LOWER_UP" not in flags):
        return False
    return True


def _usable_network(network: ipaddress.IPv4Network) -> bool:
    """Loopback, link-local and multicast ranges hold no cameras."""
    address = network.network_address
    return not (address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified)


def host_count(network: ipaddress.IPv4Network) -> int:
    """How many addresses of this network a scan would touch (network and broadcast address are not hosts)."""
    return network.num_addresses if network.prefixlen >= 31 else network.num_addresses - 2


def parse_interfaces(addr_json: str, hotspot_interface: Optional[str] = None) -> List[Interface]:
    """Usable IPv4 interfaces from `ip -j -4 addr` text.

    Left out: loopback, container and bridge interfaces, the hotspot, links
    that are down, and link-local addresses.
    """
    found: List[Interface] = []
    for entry in _json_list(addr_json):
        name = str(entry.get("ifname") or "")
        if _skipped_name(name, hotspot_interface) or not _link_is_up(entry):
            continue
        for info in entry.get("addr_info") or []:
            if not isinstance(info, dict) or info.get("family") != "inet":
                continue
            try:
                iface = ipaddress.ip_interface(f"{info.get('local')}/{int(info.get('prefixlen'))}")
            except (TypeError, ValueError):
                continue
            if iface.version != 4 or not _usable_network(iface.network):
                continue
            found.append(Interface(name=name, address=str(iface.ip), cidr=str(iface.network)))
    return found


def _address_networks(entry: Dict[str, Any]) -> List[ipaddress.IPv4Network]:
    """The IPv4 networks of one interface entry of `ip -j -4 addr`."""
    networks: List[ipaddress.IPv4Network] = []
    for info in entry.get("addr_info") or []:
        if not isinstance(info, dict) or info.get("family") != "inet":
            continue
        try:
            iface = ipaddress.ip_interface(f"{info.get('local')}/{int(info.get('prefixlen'))}")
        except (TypeError, ValueError):
            continue
        if iface.version == 4:
            networks.append(iface.network)
    return networks


def skipped_networks(addr_json: str, hotspot_interface: Optional[str] = None) -> List[ipaddress.IPv4Network]:
    """Networks of the interfaces that are never scanned by name: loopback, containers, bridges, the hotspot.

    Whether such a link is up does not matter here: its network is not a
    place to look for cameras either way.
    """
    networks: List[ipaddress.IPv4Network] = []
    for entry in _json_list(addr_json):
        if _skipped_name(str(entry.get("ifname") or ""), hotspot_interface):
            networks.extend(_address_networks(entry))
    return networks


def _onlink_routes(route_json: str, interface_names: Set[str]) -> List[Tuple[str, str]]:
    """(cidr, interface) for every route that is reached directly over a usable interface."""
    routes: List[Tuple[str, str]] = []
    for entry in _json_list(route_json):
        dst, dev = str(entry.get("dst") or ""), str(entry.get("dev") or "")
        flags = [str(flag).lower() for flag in entry.get("flags") or []]
        if dst in ("", "default") or entry.get("gateway") or dev not in interface_names or "linkdown" in flags:
            continue
        if entry.get("type") not in (None, "unicast"):
            continue                          # broadcast, local, blackhole ... are not places to scan
        try:
            network = ipaddress.ip_network(dst, strict=False)
        except ValueError:
            continue
        if network.version == 4 and _usable_network(network):
            routes.append((str(network), dev))
    return routes


def _camera_networks(camera_hosts: Iterable[str], covered: Sequence[ipaddress.IPv4Network],
                     never: Sequence[ipaddress.IPv4Network] = ()) -> List[str]:
    """The /24 around every configured camera that no interface or route network already contains.

    Only private addresses count. A camera entry with a public address (a
    demonstration stream, a camera at another site) must not make every
    default scan sweep 254 addresses of somebody else's network. And an
    entry inside a network in `never` (the hotspot, a container bridge) must
    not bring that network back into the scan. Either can still be scanned
    by typing it.
    """
    extra: List[str] = []
    for host in camera_hosts or ():
        try:
            address = ipaddress.ip_address(str(host).strip())
        except ValueError:
            continue                          # a host name: nothing to derive a network from
        if address.version != 4 or address.is_loopback or address.is_link_local or address.is_multicast:
            continue
        if not address.is_private or any(address in network for network in never):
            continue
        if any(address in network for network in covered):
            continue
        cidr = str(ipaddress.ip_network(f"{address}/24", strict=False))
        if cidr not in extra:
            extra.append(cidr)
    return extra


def _with_selection(rows: List[Tuple[str, Optional[str], str]], limit: int) -> List[Network]:
    """Tick networks, in order, for as long as the ticked ones stay within the address limit."""
    chosen: Set[ipaddress.IPv4Address] = set()
    networks: List[Network] = []
    for cidr, interface, source in rows:
        network = ipaddress.ip_network(cidr)
        count = host_count(network)
        selected = False
        if count <= limit:
            together = chosen | set(_hosts(network))
            if len(together) <= limit:
                chosen, selected = together, True
        networks.append(Network(cidr=cidr, interface=interface, source=source, addresses=count, selected=selected))
    return networks


def candidate_networks(addr_json: str, route_json: str, camera_hosts: Iterable[str] = (),
                       hotspot_interface: Optional[str] = None, limit: int = ADDRESS_LIMIT) -> List[Network]:
    """Networks worth offering: the interfaces' own, directly reached routes, then those of configured cameras.

    `selected` says which of them a scan without typed targets covers: all of
    them, unless together they hold more addresses than one scan may touch.
    """
    interfaces = parse_interfaces(addr_json, hotspot_interface)
    rows: List[Tuple[str, Optional[str], str]] = []
    seen: Set[str] = set()
    for iface in interfaces:
        if ipaddress.ip_network(iface.cidr).prefixlen < 32 and iface.cidr not in seen:
            seen.add(iface.cidr)
            rows.append((iface.cidr, iface.name, SOURCE_INTERFACE))
    for cidr, dev in _onlink_routes(route_json, {iface.name for iface in interfaces}):
        if cidr not in seen:
            seen.add(cidr)
            rows.append((cidr, dev, SOURCE_ROUTE))
    covered = [ipaddress.ip_network(cidr) for cidr, _dev, _source in rows]
    for cidr in _camera_networks(camera_hosts, covered, skipped_networks(addr_json, hotspot_interface)):
        if cidr not in seen:
            seen.add(cidr)
            rows.append((cidr, None, SOURCE_CAMERAS))
    return _with_selection(rows, limit)


def own_addresses(addr_json: str) -> List[str]:
    """Every IPv4 address of this machine (all interfaces), so a scan can leave itself out."""
    addresses: List[str] = []
    for entry in _json_list(addr_json):
        for info in entry.get("addr_info") or []:
            if isinstance(info, dict) and info.get("family") == "inet" and info.get("local"):
                addresses.append(str(info["local"]))
    return addresses


# ── Targets ──────────────────────────────────────────────────────

def _hosts(network: ipaddress.IPv4Network) -> List[ipaddress.IPv4Address]:
    if network.prefixlen >= 31:
        return list(network)
    return list(network.hosts())


def _too_many(count_text: str, limit: int) -> TargetError:
    return TargetError(f"That is {count_text} addresses; one scan can cover at most {limit}. "
                       "Choose a smaller network or scan the networks one at a time.")


def _split(targets: Iterable[str]) -> List[str]:
    """Targets may arrive as a list or as one text with commas, semicolons or spaces between them."""
    pieces: List[str] = []
    targets = list(targets or ())
    for target in targets:
        if isinstance(target, str) and _may_hold_login(target):
            # A pasted stream address that carries a login (user name, colon, password, "@") is no target. It is refused
            # before any other target is looked at: the page may already have cut the text at blanks
            # and commas (a password may hold them), and the other pieces are then parts of the login
            # that must not be repeated in a message.
            raise _not_a_target(target)
    for target in targets:
        if not isinstance(target, str):
            raise TargetError("A target must be text such as 10.9.8.0/24 or 10.9.8.20.")
        # "a - b" is one range, so blanks around the dash are closed up first.
        text = re.sub(r"\s*-\s*", "-", target)
        pieces.extend(piece for piece in re.split(r"[,;\s]+", text) if piece)
    return pieces


def _range_hosts(first_text: str, last_text: str, limit: int) -> List[ipaddress.IPv4Address]:
    """10.9.8.10-10.9.8.40, or the short form 10.9.8.10-40."""
    try:
        first = ipaddress.IPv4Address(first_text)
        if "." not in last_text:
            last_text = first_text.rsplit(".", 1)[0] + "." + last_text
        last = ipaddress.IPv4Address(last_text)
    except ValueError:
        raise TargetError(f"'{first_text}-{last_text}' is not a valid address range.") from None
    if int(last) < int(first):
        raise TargetError(f"The range {first}-{last} ends before it starts.")
    count = int(last) - int(first) + 1
    if count > limit:
        raise _too_many(f"{count}", limit)
    return [ipaddress.IPv4Address(number) for number in range(int(first), int(last) + 1)]


_ONLY_IPV4 = "Only IPv4 addresses can be scanned."
_MAX_SHOWN_TARGET = 60


def _may_hold_login(text: str) -> bool:
    """True for text that looks like a pasted address ("scheme://...", "user:password@...")."""
    return "://" in text or "@" in text


def _shown(text: str) -> str:
    """A typed target as it is repeated in a message: in quotes and cut short.

    Text that may hold a login is not repeated at all, not even in part: where
    a password starts and ends in it cannot be told (a password may itself
    hold '/', '@' or ':'), and the message goes back to the browser.
    """
    if _may_hold_login(text):
        return "What was typed"
    return "'" + (text if len(text) <= _MAX_SHOWN_TARGET else text[:_MAX_SHOWN_TARGET] + "...") + "'"


def _not_a_target(text: str) -> TargetError:
    return TargetError(f"{_shown(text)} is not an address or a network. Use 10.9.8.20 or 10.9.8.0/24, "
                       "without a port and without http://.")


def _target_hosts(text: str, limit: int) -> List[ipaddress.IPv4Address]:
    """The addresses one typed target stands for."""
    matched = _RANGE.match(text)
    if matched:
        return _range_hosts(matched.group(1), matched.group(2), limit)
    short = _SHORT_NETWORK.match(text)
    if short:
        text = f"{short.group(1)}.{short.group(2)}.{short.group(3)}.0/24"   # "10.9.8" means that /24
    try:
        network = ipaddress.ip_network(text, strict=False)      # one address: only that one (a /32)
    except ValueError:
        # An address with a port, or one copied out of a browser, is the usual slip: say what is
        # expected, without the port and without "http://".
        raise _not_a_target(text) from None
    if network.version != 4:
        raise TargetError(_ONLY_IPV4)                           # said only of what really is an IPv6 address
    if host_count(network) > limit:
        raise _too_many(f"{host_count(network)}", limit)     # refused before a huge network is expanded
    return _hosts(network)


def expand_targets(targets: Iterable[str], limit: int = ADDRESS_LIMIT, exclude: Iterable[str] = ()) -> List[str]:
    """Every address the targets cover: unique, lowest first, without the excluded ones.

    A target is a network in CIDR form (any prefix), a single address (only
    that address is scanned), or a range a-b. Raises TargetError with a plain
    sentence when a target is not valid or when together they cover more than
    `limit` addresses.
    """
    limit = max(1, min(int(limit), ADDRESS_LIMIT))
    wanted: Set[ipaddress.IPv4Address] = set()
    for text in _split(targets):
        wanted.update(_target_hosts(text, limit))
        if len(wanted) > limit:
            raise _too_many(f"more than {limit}", limit)
    skipped: Set[str] = {str(item).strip() for item in exclude or ()}
    return [str(address) for address in sorted(wanted) if str(address) not in skipped]
