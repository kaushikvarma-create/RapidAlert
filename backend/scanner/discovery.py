"""Finding devices without a login: the ONVIF discovery call, to all and to single hosts, and a paced port sweep.

All of them run in the calling thread with plain sockets and a selector - no
asyncio loop and no thread pool - so a scan cannot disturb the event loop or
the executor of the program it is embedded in. All stop at their time limit
or when the cancel event is set.
"""
from __future__ import annotations

import errno
import ipaddress
import selectors
import socket
import threading
import time
import urllib.parse
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

from backend.scanner.netinfo import Interface
from backend.scanner.xmlutil import every, parse_xml

WS_DISCOVERY_PORT = 3702
WS_DISCOVERY_GROUP: Tuple[str, int] = ("239.255.255.250", WS_DISCOVERY_PORT)

# Cameras answer the first type; some newer devices only answer the second.
_PROBE_TYPES = ("dn:NetworkVideoTransmitter", "tds:Device")
_PROBE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"'
    ' xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"'
    ' xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"'
    ' xmlns:dn="http://www.onvif.org/ver10/network/wsdl"'
    ' xmlns:tds="http://www.onvif.org/ver10/device/wsdl">'
    "<e:Header>"
    "<w:MessageID>urn:uuid:{message_id}</w:MessageID>"
    '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
    '<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>'
    "</e:Header>"
    "<e:Body><d:Probe><d:Types>{types}</d:Types></d:Probe></e:Body>"
    "</e:Envelope>"
)
_SCOPE_HARDWARE = "onvif://www.onvif.org/hardware/"
_SCOPE_NAME = "onvif://www.onvif.org/name/"
# Hundreds of cameras answer within a few hundredths of a second. What has
# arrived and was not read yet waits in a buffer of the kernel, and what does
# not fit there is dropped. A large buffer is asked for, but the kernel caps
# the size (net.core.rmem_max), so it is not relied on: see _Answers.
_RECEIVE_BUFFER_BYTES = 4 * 1024 * 1024
_MAX_DATAGRAM = 65535
_MAX_ANNOUNCEMENTS = 8192
_MAX_ERRORS = 20
# Answers that were received and not yet looked at: at most this many, and this many bytes.
_MAX_STORED_DATAGRAMS = 4096
_MAX_STORED_BYTES = 8 * 1024 * 1024
# After the call to all, stored answers are looked at once nothing has arrived for this long:
# a gap between two answers of a burst is not yet the end of the burst.
_QUIET_SEC = 0.02
# How often a list of hosts that is still being filled is asked for the next host.
_FEED_POLL_SEC = 0.05
_NO_MORE = object()


# ── WS-Discovery ─────────────────────────────────────────────────

@dataclass
class Announcement:
    """What one device said about itself in answer to the discovery call."""

    ip: str
    xaddrs: List[str] = field(default_factory=list)
    scopes: List[str] = field(default_factory=list)
    types: List[str] = field(default_factory=list)
    hardware: str = ""
    name: str = ""


@dataclass
class DiscoveryResult:
    found: Dict[str, Announcement] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)       # what went wrong on which interface


def build_probe(types: str = _PROBE_TYPES[0], message_id: Optional[str] = None) -> bytes:
    """A discovery probe. Every probe gets its own id: devices drop a message id they have already answered."""
    return _PROBE.format(message_id=message_id or uuid.uuid4(), types=types).encode("utf-8")


def _scope_value(scopes: Sequence[str], prefix: str) -> str:
    for scope in scopes:
        if scope.lower().startswith(prefix):
            return urllib.parse.unquote(scope[len(prefix):]).strip()
    return ""


def _web_addresses(text: str, source_ip: str) -> List[str]:
    """The http(s) service addresses of an answer, those on the answering address first."""
    own, other = [], []
    for item in text.split():
        try:
            parts = urllib.parse.urlsplit(item)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        (own if parts.hostname == source_ip else other).append(item)
    return own + other


def parse_probe_matches(data: bytes, source_ip: str) -> List[Announcement]:
    """The announcements in one discovery answer; an empty list for anything else."""
    root = parse_xml(data)
    found: List[Announcement] = []
    for match in every(root, "ProbeMatch"):
        scopes = (match.findtext("Scopes") or "").split()
        found.append(Announcement(
            ip=source_ip,
            xaddrs=_web_addresses(match.findtext("XAddrs") or "", source_ip),
            scopes=scopes,
            types=(match.findtext("Types") or "").split(),
            hardware=_scope_value(scopes, _SCOPE_HARDWARE),
            name=_scope_value(scopes, _SCOPE_NAME),
        ))
    return found


def _merge(known: Announcement, new: Announcement) -> None:
    """A device answers each probe; keep everything it said once."""
    for target, source in ((known.xaddrs, new.xaddrs), (known.scopes, new.scopes), (known.types, new.types)):
        target.extend(item for item in source if item not in target)
    known.hardware = known.hardware or new.hardware
    known.name = known.name or new.name


def _open_probe_socket(address: str) -> socket.socket:
    """A socket that sends multicast out of the interface with this address and hears the answers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _RECEIVE_BUFFER_BYTES)
        # Without this the kernel sends the probe out of the default-route
        # interface only, and cameras on the other interfaces never hear it.
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)       # stay on the local network
        sock.bind((address, 0))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def _note(errors: List[str], text: str) -> None:
    if text not in errors and len(errors) < _MAX_ERRORS:
        errors.append(text)


class _Stored:
    """Datagrams that were received and not yet looked at, oldest first.

    Bounded in number and in bytes. A datagram that is already waiting - the
    same bytes from the same sender - is not kept a second time.
    """

    def __init__(self, max_count: int = _MAX_STORED_DATAGRAMS, max_bytes: int = _MAX_STORED_BYTES) -> None:
        self._max_count, self._max_bytes = max_count, max_bytes
        self._waiting: Dict[Tuple[str, bytes], None] = {}
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._waiting)

    @property
    def full(self) -> bool:
        return len(self._waiting) >= self._max_count or self._bytes >= self._max_bytes

    def add(self, sender: str, data: bytes) -> None:
        key = (sender, data)
        if key not in self._waiting:
            self._waiting[key] = None
            self._bytes += len(data)

    def take(self) -> Tuple[str, bytes]:
        """(sender, data) of the oldest datagram, which is removed."""
        key = next(iter(self._waiting))
        del self._waiting[key]
        self._bytes -= len(key[1])
        return key


class _Answers:
    """Collects the discovery answers that arrive on the sockets of a selector: receive first, look later.

    Looking at an answer (parsing it, telling the caller) takes many times
    longer than the next answer needs to arrive, and what the kernel cannot
    keep meanwhile is lost: on a site with some three hundred cameras more
    than a third of the answers were dropped that way. So while anything
    is waiting on a socket it is only received and stored. Stored answers
    are looked at, one at a time, once the sockets have been quiet for
    `quiet_sec` - or when no more can be stored. The caller hears of a
    device a little later than it answered.

    `quiet_sec` is for answers that come in a burst (the call to all). With
    0 a stored answer is looked at as soon as nothing is waiting on a
    socket: right for answers that come one by one, at the pace of the
    probes, and are waited for. `accept(sender address)` says whose answers
    count; None: everybody's.
    """

    def __init__(self, selector: selectors.BaseSelector, result: DiscoveryResult,
                 on_found: Optional[Callable[[Announcement], None]],
                 accept: Optional[Callable[[str], bool]] = None, quiet_sec: float = _QUIET_SEC) -> None:
        self._selector = selector
        self._result = result
        self._on_found = on_found
        self._accept = accept
        self._quiet_sec = quiet_sec
        self._stored = _Stored()
        self._last_arrival = 0.0

    @property
    def pending(self) -> bool:
        """True while answers are stored that were not looked at yet."""
        return bool(self._stored)

    def step(self, wait: float) -> None:
        """Spend at most `wait` seconds: receive what arrives, or - when it is quiet - look at one stored answer."""
        if self._stored:
            quiet_in = self._last_arrival + self._quiet_sec - time.monotonic()
            wait = 0.0 if self._stored.full else min(wait, quiet_in)
        ready = self._selector.select(max(0.0, wait))
        if ready and not self._stored.full:
            for key, _events in ready:
                self._receive(key.fileobj)                # type: ignore[arg-type]
            self._last_arrival = time.monotonic()
        elif self._stored and (self._stored.full or time.monotonic() - self._last_arrival >= self._quiet_sec):
            self._look_at(*self._stored.take())

    def finish(self, cancel: Optional[threading.Event] = None) -> None:
        """The listening time is over: look at everything that is still stored."""
        while self._stored and not (cancel is not None and cancel.is_set()):
            self._look_at(*self._stored.take())

    def _receive(self, sock: socket.socket) -> None:
        """Take what is waiting on this socket. Nothing is looked at here: that is what keeps it fast."""
        for _ in range(_MAX_STORED_DATAGRAMS):            # a sender that never stops must not hold the caller here
            if self._stored.full:
                return
            try:
                data, sender = sock.recvfrom(_MAX_DATAGRAM)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                _note(self._result.errors, f"discovery receive failed: {exc.strerror or exc}")
                return
            if self._accept is None or self._accept(sender[0]):
                self._stored.add(sender[0], data)

    def _look_at(self, sender: str, data: bytes) -> None:
        for item in parse_probe_matches(data, sender):
            known = self._result.found.get(item.ip)
            if known is not None:
                _merge(known, item)
            elif len(self._result.found) < _MAX_ANNOUNCEMENTS:
                self._result.found[item.ip] = item
                if self._on_found is not None:
                    self._on_found(item)


def _address_of(interface: Union[Interface, str]) -> str:
    return interface.address if isinstance(interface, Interface) else str(interface)


def ws_discover(interfaces: Iterable[Union[Interface, str]], *, listen_sec: float = 1.8, sends: int = 3,
                gap_sec: float = 0.25, cancel: Optional[threading.Event] = None,
                on_found: Optional[Callable[[Announcement], None]] = None,
                group: Tuple[str, int] = WS_DISCOVERY_GROUP) -> DiscoveryResult:
    """Ask every ONVIF device on the given interfaces to announce itself. Uses no login.

    The probe is sent `sends` times, `gap_sec` apart (a single datagram is
    easily lost), and answers are collected for `listen_sec` in total. A
    failure on one interface is recorded in the result and does not stop the
    others. `group` is only changed by tests.

    On a large site some answers are still lost before they can be received
    (see _Answers). ws_probe_hosts() asks the devices that are known to exist
    and were not heard here one by one.
    """
    result = DiscoveryResult()
    selector = selectors.DefaultSelector()
    sockets: List[socket.socket] = []
    for interface in interfaces:
        address = _address_of(interface)
        try:
            sock = _open_probe_socket(address)
        except OSError as exc:
            _note(result.errors, f"discovery could not use {address}: {exc.strerror or exc}")
            continue
        sockets.append(sock)
        selector.register(sock, selectors.EVENT_READ)
    try:
        if sockets:
            _probe_and_listen(sockets, selector, result, listen_sec, max(1, sends), gap_sec, cancel, on_found, group)
    finally:
        selector.close()
        for sock in sockets:
            sock.close()
    return result


def _probe_and_listen(sockets: List[socket.socket], selector: selectors.BaseSelector, result: DiscoveryResult,
                      listen_sec: float, sends: int, gap_sec: float, cancel: Optional[threading.Event],
                      on_found: Optional[Callable[[Announcement], None]], group: Tuple[str, int]) -> None:
    answers = _Answers(selector, result, on_found)
    started = time.monotonic()
    ends = started + max(0.1, listen_sec)
    sent, next_send = 0, started
    while True:
        now = time.monotonic()
        if cancel is not None and cancel.is_set():
            return
        if now >= ends:
            break
        if sent < sends and now >= next_send:
            _send_probe(sockets, _PROBE_TYPES[sent % len(_PROBE_TYPES)], group, result)
            sent, next_send = sent + 1, next_send + gap_sec
        wait = ends - now
        if sent < sends:
            wait = min(wait, max(0.0, next_send - now))
        answers.step(min(wait, 0.2))                               # short waits keep cancel responsive
    answers.finish(cancel)


def _send_probe(sockets: List[socket.socket], types: str, group: Tuple[str, int], result: DiscoveryResult) -> None:
    for sock in sockets:
        try:
            sock.sendto(build_probe(types), group)
        except OSError as exc:
            _note(result.errors, f"discovery send failed on {sock.getsockname()[0]}: {exc.strerror or exc}")


# ── Directed probes ──────────────────────────────────────────────

def _open_direct_socket() -> socket.socket:
    """A socket for probes to single hosts; the kernel picks the interface by the route to each host."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _RECEIVE_BUFFER_BYTES)
        sock.bind(("", 0))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def ws_probe_hosts(hosts: Iterable[Optional[str]], *, per_sec: float = 100.0, wait_sec: float = 0.5,
                   cancel: Optional[threading.Event] = None, deadline: Optional[float] = None,
                   on_found: Optional[Callable[[Announcement], None]] = None,
                   port: int = WS_DISCOVERY_PORT) -> DiscoveryResult:
    """Ask single hosts to announce themselves: the discovery probe, sent to each host alone. Uses no login.

    This is for devices that are known to exist and were not heard by
    ws_discover(): a device answers a probe that is addressed to it alone
    with the same announcement. One probe goes to each host, each with its
    own message id, no faster than `per_sec` hosts a second. Answers are
    read between the sends and for `wait_sec` after the last one, or until
    every host that was asked has answered. An answer counts only when it
    comes from a host that was asked. A probe that could not be sent is
    recorded in the result and does not stop the others. Everything ends at
    `deadline` (a time.monotonic() value) and when `cancel` is set.

    `hosts` may be a list that is still being filled while this runs: an
    iterator that gives None for "no host at the moment" is asked again
    shortly, and its end means that no more hosts will come. `port` is only
    changed by tests.
    """
    result = DiscoveryResult()
    try:
        sock = _open_direct_socket()
    except OSError as exc:
        _note(result.errors, f"directed discovery could not open a socket: {exc.strerror or exc}")
        return result
    selector = selectors.DefaultSelector()
    try:
        selector.register(sock, selectors.EVENT_READ)
        _ask_and_listen(sock, selector, iter(hosts), result, 1.0 / max(1.0, float(per_sec)),
                        max(0.0, float(wait_sec)), cancel, deadline, on_found, port)
    finally:
        selector.close()
        sock.close()
    return result


def _ask_and_listen(sock: socket.socket, selector: selectors.BaseSelector, feed: Iterator[Optional[str]],
                    result: DiscoveryResult, interval: float, wait_sec: float, cancel: Optional[threading.Event],
                    deadline: Optional[float], on_found: Optional[Callable[[Announcement], None]], port: int) -> None:
    asked: Set[str] = set()
    # The answers come one by one, as the probes go out, and the caller waits for each of them:
    # they are looked at as soon as nothing is waiting to be received.
    answers = _Answers(selector, result, on_found, accept=asked.__contains__, quiet_sec=0.0)
    more = True
    next_send = last_send = time.monotonic()
    while True:
        now = time.monotonic()
        if cancel is not None and cancel.is_set():
            return
        if deadline is not None and now >= deadline:
            break
        if more and now >= next_send:
            host = next(feed, _NO_MORE)
            if host is _NO_MORE:
                more = False
            elif host is None:
                next_send = now + _FEED_POLL_SEC
            elif str(host) not in asked:
                asked.add(str(host))
                _send_directed(sock, str(host), port, result)
                last_send, next_send = now, now + interval
        if more:
            wait = next_send - now
        else:
            wait = last_send + wait_sec - now
            everybody_answered = not answers.pending and asked <= result.found.keys()
            if wait <= 0 or everybody_answered:
                break
        if deadline is not None:
            wait = min(wait, deadline - now)
        answers.step(min(max(0.0, wait), 0.1))                     # short waits keep cancel responsive
    answers.finish(cancel)


def _send_directed(sock: socket.socket, host: str, port: int, result: DiscoveryResult) -> None:
    try:
        ipaddress.IPv4Address(host)                   # an address, so that nothing here ever looks a name up
    except ValueError:
        _note(result.errors, "directed discovery was given a host that is not an IPv4 address")
        return
    try:
        sock.sendto(build_probe(), (host, port))
    except OSError as exc:
        _note(result.errors, f"directed discovery could not ask {host}: {exc.strerror or exc}")


# ── Port sweep ───────────────────────────────────────────────────

OPEN, CLOSED, SILENT, FAILED = "open", "closed", "silent", "failed"
_BUSY = "busy"
_NEIGHBOUR_TABLE = "/proc/net/arp"
_ARP_COMPLETE = 0x2
# The kernel repeats an unanswered address lookup after one second. Waiting
# that long before the second attempt lets a host whose first lookup was lost
# show up in the neighbour table.
_NEIGHBOUR_SETTLE_SEC = 1.1
_LAUNCH_BURST = 8
# How many entries the kernel's neighbour table may hold, and the kernel's own default for it.
_NEIGHBOUR_LIMIT = "/proc/sys/net/ipv4/neigh/default/gc_thresh3"
_NEIGHBOUR_LIMIT_DEFAULT = 1024
# An address without a device stays in that table, unresolved, for about three
# seconds. The sweep may fill this share of the table with such entries; the
# rest belongs to the devices that do exist and to everything else the machine talks to.
_NEIGHBOUR_ENTRY_SEC = 3.2
_NEIGHBOUR_SHARE = 0.35


@dataclass
class SweepResult:
    open_ports: Dict[str, Set[int]] = field(default_factory=dict)
    hosts_total: int = 0
    hosts_checked: int = 0
    complete: bool = True                 # False: stopped by the deadline or by cancel
    errors: List[str] = field(default_factory=list)


def read_neighbours(path: str = _NEIGHBOUR_TABLE) -> Optional[Set[str]]:
    """Addresses the machine currently knows a hardware address for; None when the table cannot be read."""
    try:
        with open(path, "r", encoding="ascii", errors="replace") as handle:
            return parse_neighbours(handle.read())
    except OSError:
        return None


def read_neighbour_limit(path: str = _NEIGHBOUR_LIMIT) -> int:
    """How many entries the machine's neighbour table may hold (gc_thresh3); 1024 when that cannot be read."""
    try:
        with open(path, "r", encoding="ascii", errors="replace") as handle:
            limit = int(handle.read().split()[0])
    except (OSError, ValueError, IndexError):
        return _NEIGHBOUR_LIMIT_DEFAULT
    return limit if limit > 0 else _NEIGHBOUR_LIMIT_DEFAULT


def onlink_pace(hosts_per_sec: float, neighbour_limit: int) -> float:
    """The pace a sweep of directly attached networks may have: `hosts_per_sec`, or less when the
    neighbour table is too small for that (0.35 x its size / 3.2 s; a table of 1024 allows 112 a second)."""
    return max(1.0, min(float(hosts_per_sec), _NEIGHBOUR_SHARE * max(1, int(neighbour_limit)) / _NEIGHBOUR_ENTRY_SEC))


def parse_neighbours(text: str) -> Set[str]:
    """Addresses with a completed entry in the text of /proc/net/arp."""
    present: Set[str] = set()
    for line in text.splitlines()[1:]:
        columns = line.split()
        if len(columns) < 4:
            continue
        try:
            flags = int(columns[2], 16)
        except ValueError:
            continue
        if flags & _ARP_COMPLETE and columns[3] != "00:00:00:00:00:00":
            present.add(columns[0])
    return present


class _Connects:
    """Non-blocking connects in flight, each with the same time limit."""

    def __init__(self, timeout: float, capacity: int) -> None:
        self._timeout = timeout
        self._capacity = capacity
        self._selector = selectors.DefaultSelector()
        # Insertion order is start order, and every connect has the same
        # limit, so the first entry is always the next one to run out.
        self._pending: Dict[socket.socket, Tuple[str, int, float]] = {}
        self.errors: List[str] = []

    @property
    def busy(self) -> bool:
        return bool(self._pending)

    def room(self) -> int:
        return self._capacity - len(self._pending)

    def start(self, host: str, port: int) -> Optional[str]:
        """Begin one connect. Returns the outcome when it is known at once, else None."""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        except OSError as exc:
            if exc.errno in (errno.EMFILE, errno.ENFILE) and self._pending:
                return _BUSY                  # out of sockets for the moment: wait for some to finish
            _note(self.errors, f"sweep could not open a socket: {exc.strerror or exc}")
            return FAILED
        try:
            sock.setblocking(False)
            code = sock.connect_ex((host, port))
        except OSError as exc:
            sock.close()
            _note(self.errors, f"sweep could not start a connection: {exc.strerror or exc}")
            return FAILED
        if code in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
            self._selector.register(sock, selectors.EVENT_WRITE)
            self._pending[sock] = (host, port, time.monotonic() + self._timeout)
            return None
        sock.close()
        return self._outcome(code)

    def _outcome(self, code: int) -> str:
        if code == 0:
            return OPEN
        if code == errno.ECONNREFUSED:
            return CLOSED                     # the host is there, the port is not
        if code == errno.ENOBUFS:
            _note(self.errors, "the machine's neighbour table is full; lower sweep_hosts_per_sec")
        return SILENT

    def next_expiry(self) -> Optional[float]:
        for _host, _port, expiry in self._pending.values():
            return expiry
        return None

    def collect(self, wait: float) -> List[Tuple[str, int, str]]:
        """Wait up to `wait` seconds; return every connect that finished or ran out of time."""
        done: List[Tuple[str, int, str]] = []
        for key, _events in self._selector.select(max(0.0, wait)):
            sock: socket.socket = key.fileobj         # type: ignore[assignment]
            host, port, _expiry = self._pending.pop(sock)
            code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            self._drop(sock)
            done.append((host, port, self._outcome(code)))
        now = time.monotonic()
        while self._pending:
            sock = next(iter(self._pending))
            host, port, expiry = self._pending[sock]
            if expiry > now:
                break
            del self._pending[sock]
            self._drop(sock)
            done.append((host, port, SILENT))
        return done

    def _drop(self, sock: socket.socket) -> None:
        try:
            self._selector.unregister(sock)
        except (KeyError, ValueError):
            pass                              # was never registered: nothing to undo
        sock.close()

    def close(self) -> None:
        """Give up on everything still in flight."""
        for sock in list(self._pending):
            self._drop(sock)
        self._pending.clear()
        self._selector.close()


Work = Tuple[str, Tuple[int, ...]]


def _run_pass(connects: _Connects, work: Sequence[Work], interval: float, stop: Callable[[], bool],
              on_outcome: Callable[[str, int, str], None]) -> Tuple[bool, float]:
    """Probe every (host, ports) once, starting hosts no faster than one per `interval` seconds.

    Returns (finished, time the last host was started).
    """
    queue: Deque[Work] = deque(work)
    next_launch = last_launch = time.monotonic()
    while queue or connects.busy:
        if stop():
            return False, last_launch
        now = time.monotonic()
        while queue and now >= next_launch and connects.room() > 0:
            host, ports = queue.popleft()
            waiting = _start_host(connects, host, ports, on_outcome)
            if waiting:
                queue.appendleft((host, waiting))
                break
            last_launch = now
            # Catch up a little after a pause, but never in one large burst.
            next_launch = max(next_launch + interval, now - _LAUNCH_BURST * interval)
            now = time.monotonic()
        for host, port, outcome in connects.collect(_pass_wait(connects, bool(queue), next_launch)):
            on_outcome(host, port, outcome)
    return True, last_launch


def _start_host(connects: _Connects, host: str, ports: Tuple[int, ...],
                on_outcome: Callable[[str, int, str], None]) -> Tuple[int, ...]:
    """Start a connect to each port; returns the ports that have to wait for a free socket."""
    for index, port in enumerate(ports):
        if connects.room() <= 0:
            return ports[index:]
        outcome = connects.start(host, port)
        if outcome == _BUSY:
            return ports[index:]
        if outcome is not None:
            on_outcome(host, port, outcome)
    return ()


def _pass_wait(connects: _Connects, more_to_start: bool, next_launch: float) -> float:
    """How long the selector may sleep: until the next start, the next time-out, or 50 ms."""
    now = time.monotonic()
    wait = 0.05
    expiry = connects.next_expiry()
    if expiry is not None:
        wait = min(wait, expiry - now)
    if more_to_start and connects.room() > 0:
        wait = min(wait, next_launch - now)
    return max(0.0, wait)


def _networks(cidrs: Iterable[str]) -> List[ipaddress.IPv4Network]:
    found = []
    for cidr in cidrs or ():
        try:
            found.append(ipaddress.ip_network(str(cidr), strict=False))
        except ValueError:
            continue
    return found


def retry_work(outcomes: Dict[Tuple[str, int], str], onlink: Sequence[ipaddress.IPv4Network],
               present: Optional[Set[str]]) -> List[Work]:
    """What the next attempt should probe again: ports that stayed silent.

    A host that gave no sign of life on any port is asked again only when it
    can still be there: an address on a directly attached network that the
    machine has no hardware address for does not exist, and asking it again
    only costs time and neighbour-table entries. When the neighbour table is
    not known (`present` is None) or the host is reached through a router,
    nothing can be ruled out and the host is asked again.
    """
    silent: Dict[str, List[int]] = {}
    alive: Set[str] = set()
    for (host, port), outcome in outcomes.items():
        if outcome == SILENT:
            silent.setdefault(host, []).append(port)
        elif outcome in (OPEN, CLOSED):
            alive.add(host)
    work: List[Work] = []
    for host, ports in silent.items():
        if host not in alive and present is not None and host not in present and _inside(host, onlink):
            continue
        work.append((host, tuple(ports)))
    return work


def _inside(host: str, networks: Sequence[ipaddress.IPv4Network]) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False                          # a name, not an address: nothing is known about where it is
    return any(address in network for network in networks)


def _wait_until(moment: float, stop: Callable[[], bool]) -> None:
    while not stop():
        left = moment - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.05))


class _SweepState:
    """Outcome bookkeeping of one sweep."""

    def __init__(self, hosts: Sequence[str], ports: Tuple[int, ...],
                 on_found: Optional[Callable[[str, int], None]],
                 on_progress: Optional[Callable[[int], None]],
                 on_settled: Optional[Callable[[str], None]] = None) -> None:
        self.result = SweepResult(hosts_total=len(hosts))
        self.outcomes: Dict[Tuple[str, int], str] = {}
        self._left: Dict[str, int] = {host: len(ports) for host in hosts}
        self._undecided: Dict[str, int] = {host: len(ports) for host in hosts}   # ports without a yes or no
        self._on_found = on_found
        self._on_progress = on_progress
        self._on_settled = on_settled

    def record(self, host: str, port: int, outcome: str) -> None:
        first_answer = (host, port) not in self.outcomes
        decided_before = self.outcomes.get((host, port)) in (OPEN, CLOSED)
        self.outcomes[(host, port)] = outcome
        # The open port is handed over first: a host is reported as settled only
        # when everything the sweep knows of it has been passed on.
        if outcome == OPEN:
            known = self.result.open_ports.setdefault(host, set())
            if port not in known:
                known.add(port)
                if self._on_found is not None:
                    self._on_found(host, port)
        if outcome in (OPEN, CLOSED) and not decided_before:
            self._undecided[host] -= 1
            if self._undecided[host] == 0 and self._on_settled is not None:
                # Every port said yes or no: nothing more will be learned about
                # this host, whatever the rest of the sweep does.
                self._on_settled(host)
        if first_answer:
            self._left[host] -= 1
            if self._left[host] == 0:
                self.result.hosts_checked += 1
                if self._on_progress is not None:
                    self._on_progress(self.result.hosts_checked)


def tcp_sweep(hosts: Iterable[str], ports: Iterable[int], *, timeout: float = 0.4, attempts: int = 2,
              concurrency: int = 256, hosts_per_sec: float = 120.0, onlink_networks: Iterable[str] = (),
              cancel: Optional[threading.Event] = None, deadline: Optional[float] = None,
              on_found: Optional[Callable[[str, int], None]] = None,
              on_progress: Optional[Callable[[int], None]] = None,
              on_settled: Optional[Callable[[str], None]] = None,
              neighbours: Callable[[], Optional[Set[str]]] = read_neighbours,
              neighbour_limit: Callable[[], int] = read_neighbour_limit) -> SweepResult:
    """Find which of the hosts accept connections on which of the ports. Uses no login.

    Why it is paced by hosts per second and not only by open sockets: every
    address on a directly attached network that does not exist leaves an
    unresolved entry in the kernel's neighbour table for about three seconds,
    and that table is small (1024 entries by default). Filling it makes
    connections fail for the whole machine, including the live camera
    streams. `concurrency` is the ceiling on sockets open at one time.

    `hosts_per_sec` is the upper limit of the pace, not a promise. When
    directly attached networks are swept (`onlink_networks`), the size of
    this machine's neighbour table is read first (`neighbour_limit`, by
    default from gc_thresh3) and the pace is lowered to what that table has
    room for (see onlink_pace). It is never raised above `hosts_per_sec`.

    `deadline` is a time.monotonic() value. `on_found(host, port)` is called
    for every open port as it is seen, `on_progress(hosts_checked)` whenever a
    host has been fully tried once, and `on_settled(host)` once for every host
    whose ports have all answered yes or no - from then on the sweep adds
    nothing to what is known of that host, so the caller may start working on
    it while the sweep goes on. A host with a port that stayed silent is not
    settled before the sweep returns (the next attempt may still find it open).
    """
    host_list = list(dict.fromkeys(str(host) for host in hosts))
    port_list = tuple(dict.fromkeys(int(port) for port in ports))
    state = _SweepState(host_list, port_list, on_found, on_progress, on_settled)
    if not host_list or not port_list:
        return state.result

    def stop() -> bool:
        return (cancel is not None and cancel.is_set()) or (deadline is not None and time.monotonic() >= deadline)

    onlink = _networks(onlink_networks)
    pace = max(1.0, float(hosts_per_sec))
    if onlink:
        pace = onlink_pace(pace, neighbour_limit())
    interval = 1.0 / pace
    connects = _Connects(max(0.05, float(timeout)), max(len(port_list), int(concurrency)))
    try:
        work: List[Work] = [(host, port_list) for host in host_list]
        for attempt in range(max(1, int(attempts))):
            finished, last_launch = _run_pass(connects, work, interval, stop, state.record)
            if not finished:
                state.result.complete = False
                break
            if attempt + 1 >= max(1, int(attempts)):
                break
            if SILENT not in state.outcomes.values():
                break                         # every port answered yes or no: nothing to ask again
            if onlink:
                _wait_until(last_launch + _NEIGHBOUR_SETTLE_SEC, stop)
            work = retry_work(state.outcomes, onlink, neighbours() if onlink else None)
            if not work:
                break
    finally:
        connects.close()
        state.result.errors = list(connects.errors)
    return state.result
