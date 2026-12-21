"""The scan itself: one job at a time, in its own thread, with its own worker pools.

A scan goes through four phases:

  find      the discovery call and the port sweep, side by side, without a login;
  identify  who made each device and does it want a login - still without a login;
  read      names and channels, with ONE login per device and one try only.
            Recorders and unknown devices first; single cameras by policy;
  link      cameras that are channels of a recorder are folded under it, streams
            that are already cameras of this system are marked, names suggested.

The phases overlap where waiting would cost the result. The port sweep is
paced so that it cannot fill the machine's neighbour table, and on a few
thousand addresses that takes most of the scan's time. So while the sweep is
still on its way, every device whose ports it has already settled is
identified, and read if it is a recorder or of unknown kind. Only the single
cameras wait for the end: whether they are read depends on how many there are
and on which of them the recorders already explain.

On a large site the discovery call does not hear every camera: hundreds
answer at the same moment and some answers are lost. So every device the
sweep finds that did not announce itself is sent the discovery probe once
more, alone, before it is identified (discovery.ws_probe_hosts), and is
given a moment to answer. A device that did announce itself is not asked
again and does not wait.

Nothing here touches the event loop or the default thread pool of the program
it runs in: start() only starts a thread. Every device that was found stays in
the job, whatever happened to it, and the job can be read at any moment while
it runs. A scan ends by itself at its deadline and can be cancelled.

The logins a scan may use are kept inside the job, in memory, so cameras can
be added from a finished job; they are dropped together with the job.
"""
from __future__ import annotations

import bisect
import ipaddress
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_for_futures
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from backend.scanner import discovery, naming, netinfo, vendors
from backend.scanner import settings as scanner_settings
from backend.scanner.http import DeviceHttp
from backend.scanner.models import (
    FOUND_BY_DISCOVERY,
    FOUND_BY_SWEEP,
    JOB_CANCELLED,
    JOB_DONE,
    JOB_FAILED,
    KIND_CAMERA,
    KIND_RECORDER,
    STATE_FOUND,
    Device,
    Login,
    ScanContext,
    ScanJob,
    ScanRequest,
    fold_behind_recorders,
    port_role,
)
from backend.scanner.settings import ScannerSettings

PHASE_FIND = "find"
PHASE_IDENTIFY = "identify"
PHASE_READ = "read"
PHASE_LINK = "link"

# The port sweep may use the scan's time up to this much before the end, so
# that the devices it found can still be identified and the recorders read.
_READ_RESERVE_SHARE = 0.4
_READ_RESERVE_EXTRA_SEC = 2.0
# How long a phase is waited for after the scan's deadline. Every device call
# has its own timeout, so workers end by themselves; this only bounds the wait.
_GRACE_SEC = 1.5
# After a cancel, workers get this long to notice it. One that sits in a
# network call until its timeout is left to finish on its own.
_CANCEL_GRACE_SEC = 1.0
_WAIT_STEP_SEC = 0.2
_MAX_SHOWN_ERRORS = 3
# An answer to a directed probe is taken into the job a moment after it arrived (it is received
# first and looked at next, see discovery._Answers), so a device is given this much longer than
# its waiting time before it counts as silent.
_DIRECT_SLACK_SEC = 0.05

_SWEEP = "port sweep"
_DISCOVERY = "discovery call"
_DIRECT = "directed discovery probes"
# What the operator loses when a finder had to be given up.
_GIVEN_UP = {
    _SWEEP: "devices may be missing",
    _DISCOVERY: "devices may be missing",
    _DIRECT: "some devices may be shown without their maker and model",
}

_NOT_READ_CANCELLED = "Not read: the scan was cancelled."
_NOT_READ_TIME = "Not read: the scan reached its time limit before this device's turn."
_NOT_READ_OFF = "Not read: reading devices was switched off for this scan."
_NOT_READ_CAMERAS_OFF = "Not read: reading single cameras was switched off for this scan."


class ScanBusy(RuntimeError):
    """A scan is already running; job_id is that scan."""

    def __init__(self, job_id: str) -> None:
        super().__init__("A scan is already running.")
        self.job_id = job_id


@dataclass
class _Plan:
    """Everything a scan was started with. Fixed before the scan thread starts."""

    settings: ScannerSettings
    hosts: List[str]
    interfaces: List[netinfo.Interface]           # where the discovery call is sent from
    onlink: List[str]                             # networks reached without a router (for the sweep's pacing)
    typed: Optional[Login]
    stored: List[Login]
    known_cameras: List[Dict[str, Any]]
    read_cameras: str
    read_devices: bool
    warnings: List[str] = field(default_factory=list)

    def login_for(self, ip: str) -> Optional[Login]:
        """The one login this scan offers to the device at this address.

        The typed login when one was typed; else the stored login the cameras
        already configured on this device use; else the first stored login.
        """
        if self.typed is not None:
            return self.typed
        by_label = {login.label: login for login in self.stored}
        for camera in self.known_cameras:
            if str(camera.get("host") or "") == ip and camera.get("login_label") in by_label:
                return by_label[camera["login_label"]]
        return self.stored[0] if self.stored else None

    def scrub(self, text: object) -> str:
        """text without any password this scan knows. Texts of unexpected faults cannot be trusted."""
        result = str(text)
        for login in [self.typed, *self.stored]:
            if login is not None:
                result = login.scrub(result)
        return result


@dataclass
class _Handled:
    """Which devices a scan has already handed to which step.

    The scan works on devices in several rounds (while the sweep runs, and
    after it). Whatever the round, a device is identified once and offered
    the login once.
    """

    identified: Set[str] = field(default_factory=set)
    read: Set[str] = field(default_factory=set)


class _SettledHosts:
    """Addresses whose open ports are known for good. The sweep's thread adds, the scan thread takes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hosts: List[str] = []

    def add(self, host: str) -> None:
        with self._lock:
            self._hosts.append(host)

    def take(self) -> List[str]:
        """Everything added since the last call."""
        with self._lock:
            hosts, self._hosts = self._hosts, []
        return hosts


class _DirectProbes:
    """Which devices are sent a discovery probe of their own, and when each of them may be identified.

    The sweep's thread adds addresses (add). The probing thread takes them
    one by one: this object is the list of hosts that
    discovery.ws_probe_hosts works through. The scan thread asks whether a
    device may be identified yet (due).
    """

    def __init__(self, job: ScanJob, allowed: Set[str], wait_sec: float) -> None:
        self._job = job
        self._allowed = allowed                       # the scan's targets: no other address is ever asked
        self._wait_sec = wait_sec
        self._lock = threading.Lock()
        self._known: Set[str] = set()
        self._waiting: Deque[str] = deque()
        self._asked: Dict[str, float] = {}            # address -> when its probe went out (time.monotonic())
        self._started = threading.Event()             # the discovery call to all is over
        self._complete = False                        # the sweep is over: no more addresses will come
        self._ended = False                           # the probing thread is over: nobody waits for it

    def add(self, host: str) -> None:
        """An address with an open port. Asked once, however many of its ports are open."""
        with self._lock:
            if host in self._allowed and host not in self._known:
                self._known.add(host)
                self._waiting.append(host)

    def start(self) -> None:
        """The call to all is over: from now on it is known who answered it, and the others may be asked."""
        self._started.set()

    def no_more(self) -> None:
        with self._lock:
            self._complete = True

    def end(self) -> None:
        with self._lock:
            self._ended = True

    def _announced(self, host: str) -> bool:
        with self._job.lock:
            device = self._job.device(host)
            return device is not None and FOUND_BY_DISCOVERY in device.found_by

    def __iter__(self) -> "_DirectProbes":
        return self

    def __next__(self) -> Optional[str]:
        """The next address to ask. None: none at the moment. The end: none will come any more."""
        if self._job.cancelled or self._job.remaining() <= 0:
            raise StopIteration                       # the probes end with the scan
        if not self._started.is_set():
            return None
        while True:
            with self._lock:
                if not self._waiting:
                    if self._complete:
                        raise StopIteration
                    return None
                host = self._waiting.popleft()
            if self._announced(host):
                continue                              # it answered the call to all: never asked again
            with self._lock:
                self._asked[host] = time.monotonic()
            return host

    def due(self, host: str) -> bool:
        """True when the device at this address may be identified now.

        At once when it has announced itself - to the call to all or in
        answer to its own probe - and when nothing waits for it any more.
        Otherwise when its probe went out long enough ago for an answer to
        have come.
        """
        with self._lock:
            if self._ended or host not in self._known:
                return True
            asked = self._asked.get(host)
        if self._announced(host):
            return True
        return asked is not None and time.monotonic() >= asked + self._wait_sec + _DIRECT_SLACK_SEC


@dataclass
class _Entry:
    """A job the service holds, with the moment it ended (time.monotonic())."""

    job: ScanJob
    done: threading.Event = field(default_factory=threading.Event)
    ended: Optional[float] = None


def _hosts_inside(sorted_hosts: Sequence[int], cidr: str) -> bool:
    """True when at least one of the (sorted, numeric) hosts lies in the network."""
    try:
        network = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False
    first, last = int(network.network_address), int(network.broadcast_address)
    index = bisect.bisect_left(sorted_hosts, first)
    return index < len(sorted_hosts) and sorted_hosts[index] <= last


class ScanService:
    """Starts scans, keeps their jobs and lets them be read and cancelled.

    Everything outside the scanner is reached through the providers:
      settings_provider()            -> dict of settings (merged over the defaults, clamped)
      logins_provider()              -> list of Login: the stored camera logins
      known_cameras_provider()       -> list of {name, host, port, path, login_label}
      hotspot_interface_provider()   -> name of the hotspot interface, which is never scanned
      name_key(name)                 -> optional: the surrounding system's rule for "the same
                                        camera name". Names with the same key cannot both be
                                        cameras there, so suggested names never share a key.

    `ip_reader`, `port_roles`, `discovery_group` and `direct_port` exist so that
    tests can point a scan at fake devices on this machine; production code
    leaves them alone.
    """

    def __init__(self, settings_provider: Callable[[], Optional[Mapping[str, Any]]],
                 logins_provider: Callable[[], Iterable[Login]],
                 known_cameras_provider: Callable[[], Iterable[Mapping[str, Any]]],
                 hotspot_interface_provider: Optional[Callable[[], Optional[str]]] = None,
                 log: Callable[[str], None] = print, *,
                 name_key: Optional[Callable[[str], str]] = None,
                 ip_reader: Callable[[str], str] = netinfo.read_ip_json,
                 port_roles: Optional[Mapping[int, str]] = None,
                 discovery_group: Tuple[str, int] = discovery.WS_DISCOVERY_GROUP,
                 direct_port: int = discovery.WS_DISCOVERY_PORT) -> None:
        self._settings_provider = settings_provider
        self._logins_provider = logins_provider
        self._known_cameras_provider = known_cameras_provider
        self._hotspot_interface_provider = hotspot_interface_provider
        self._log_sink = log
        self._name_key = name_key
        self._ip_reader = ip_reader
        self._port_roles = dict(port_roles or {})
        self._discovery_group = discovery_group
        self._direct_port = direct_port
        self._lock = threading.Lock()
        self._entries: Dict[str, _Entry] = {}          # in the order the scans were started
        self._keep = scanner_settings.load(None)       # how long finished jobs are kept: as of the last scan

    # ── what the outside calls ───────────────────────────────────

    def networks(self) -> Dict[str, Any]:
        """The networks a scan can be pointed at, and how many addresses one scan may cover."""
        problems: List[str] = []
        settings = self._load_settings(problems)
        networks, _interfaces, _own = self._network_view(settings, problems, self._known_cameras(problems))
        for text in problems:
            self._log(None, text)                     # no job to carry them: they go to the log
        return {"networks": [network.to_public() for network in networks], "limit": settings.max_addresses}

    def start(self, request: ScanRequest, *, read_devices: bool = True) -> ScanJob:
        """Start a scan and return its job at once.

        Raises ValueError (a sentence for the page) when the request cannot be
        scanned, ScanBusy when a scan is already running.
        """
        request.validate()
        self._refuse_when_busy()
        plan = self._plan(request, read_devices)
        job = ScanJob(uuid.uuid4().hex, request, plan.settings.overall_deadline_sec)
        for login in [plan.typed, *plan.stored]:
            if login is not None:
                job.remember_login(login)
        for text in plan.warnings:
            job.warn(text)
        job.set_progress(hosts_total=len(plan.hosts))
        entry = _Entry(job)
        with self._lock:
            running = self._running_job()
            if running is not None:
                raise ScanBusy(running.job_id)        # two starts at the same moment: the first one won
            self._keep = plan.settings
            self._prune()
            self._entries[job.job_id] = entry
        thread = threading.Thread(target=self._run, args=(entry, plan), name="camera-scan", daemon=True)
        try:
            thread.start()
        except BaseException:
            # No thread, no scan. The job must not stay "running": nothing would
            # ever end it, and every later scan would be refused as "busy".
            job.warn("The scan could not be started: the system could not give it a thread. Try again.")
            self._close(entry, JOB_FAILED)
            raise
        return job

    def get(self, job_id: str) -> Optional[ScanJob]:
        """The job with this id, or None when it is unknown or no longer kept."""
        with self._lock:
            self._prune()
            entry = self._entries.get(job_id)
            return entry.job if entry is not None else None

    def cancel(self, job_id: str) -> Optional[ScanJob]:
        """Ask the job to stop. Returns it (or None when unknown); the scan thread ends it within moments."""
        job = self.get(job_id)
        if job is not None and job.running:
            job.cancel()
        return job

    def running_job(self) -> Optional[ScanJob]:
        with self._lock:
            return self._running_job()

    def wait(self, job_id: str, timeout: float) -> bool:
        """Block until the job has ended or the time is up; True when it has ended."""
        with self._lock:
            entry = self._entries.get(job_id)
        return True if entry is None else entry.done.wait(max(0.0, float(timeout)))

    def report(self, text: str) -> None:
        """Write one line to the program's log on behalf of the scanner. The caller keeps logins out of it."""
        self._log(None, text)

    def shutdown(self) -> None:
        """Ask a running scan to stop (the program is closing). Does not wait."""
        job = self.running_job()
        if job is not None:
            job.cancel()

    # ── bookkeeping ──────────────────────────────────────────────

    def _running_job(self) -> Optional[ScanJob]:
        return next((entry.job for entry in self._entries.values() if entry.job.running), None)

    def _refuse_when_busy(self) -> None:
        running = self.running_job()
        if running is not None:
            raise ScanBusy(running.job_id)

    def _prune(self) -> None:
        """Drop finished jobs that are too old or too many (with them go their logins). Lock is held."""
        settings = self._keep
        now = time.monotonic()
        finished = [job_id for job_id, entry in self._entries.items() if entry.ended is not None]
        for job_id in finished:
            if now - (self._entries[job_id].ended or now) > settings.job_keep_sec:
                del self._entries[job_id]
        finished = [job_id for job_id in finished if job_id in self._entries]
        for job_id in finished[:max(0, len(finished) - settings.jobs_kept)]:
            del self._entries[job_id]

    def _log(self, job: Optional[ScanJob], text: str) -> None:
        """One line for the program's log. A fault of the log sink must never end a scan."""
        try:
            self._log_sink(f"[Scanner] {text}")
        except Exception as exc:                      # where should a failing log be logged? keep it on the job
            if job is not None:
                job.warn(f"A log line could not be written ({type(exc).__name__}).")

    # ── asking the providers ─────────────────────────────────────

    def _load_settings(self, warnings: List[str]) -> ScannerSettings:
        try:
            return scanner_settings.load(self._settings_provider())
        except Exception as exc:
            warnings.append(f"The scanner settings could not be read ({type(exc).__name__}); defaults are used.")
            return scanner_settings.load(None)

    def _stored_logins(self, warnings: List[str]) -> List[Login]:
        try:
            return [login for login in self._logins_provider() if isinstance(login, Login)
                    and login.username and login.password]
        except Exception as exc:
            warnings.append(f"The stored camera logins could not be read ({type(exc).__name__}); "
                            "none is used in this scan.")
            return []

    def _known_cameras(self, warnings: List[str]) -> List[Dict[str, Any]]:
        try:
            return [dict(camera) for camera in self._known_cameras_provider() if isinstance(camera, Mapping)]
        except Exception as exc:
            warnings.append(f"The configured cameras could not be read ({type(exc).__name__}); "
                            "cameras that are already added are not marked.")
            return []

    def _hotspot_interface(self, warnings: List[str]) -> Optional[str]:
        if self._hotspot_interface_provider is None:
            return None
        try:
            name = self._hotspot_interface_provider()
        except Exception as exc:
            warnings.append(f"The hotspot interface could not be told ({type(exc).__name__}); "
                            "its network is not left out.")
            return None
        return str(name) if name else None

    def _network_view(self, settings: ScannerSettings, warnings: List[str], known_cameras: List[Dict[str, Any]]
                      ) -> Tuple[List[netinfo.Network], List[netinfo.Interface], List[str]]:
        """(candidate networks, usable interfaces, this machine's own addresses)."""
        addr_json, route_json = self._ip_reader("addr"), self._ip_reader("route")
        if not addr_json:
            warnings.append("The network interfaces of this machine could not be read; "
                            "the discovery call is skipped and only typed addresses can be scanned.")
        hotspot = self._hotspot_interface(warnings)
        camera_hosts = [str(camera.get("host") or "") for camera in known_cameras]
        networks = netinfo.candidate_networks(addr_json, route_json, camera_hosts, hotspot, settings.max_addresses)
        return networks, netinfo.parse_interfaces(addr_json, hotspot), netinfo.own_addresses(addr_json)

    def _plan(self, request: ScanRequest, read_devices: bool) -> _Plan:
        """Work out what to scan and with what. Raises ValueError with a sentence for the page."""
        warnings: List[str] = []
        settings = self._load_settings(warnings)
        known_cameras = self._known_cameras(warnings)
        networks, interfaces, own = self._network_view(settings, warnings, known_cameras)
        targets = [target for target in request.targets if target.strip()]
        if not targets:
            targets = [network.cidr for network in networks if network.selected]
            if not targets:
                raise ValueError("No camera network was found on this machine. "
                                 "Type an address or a network to scan.")
        hosts = netinfo.expand_targets(targets, settings.max_addresses, exclude=own)
        if not hosts:
            raise ValueError("Nothing to scan: the only address given is this machine's own.")
        numeric = sorted(int(ipaddress.ip_address(host)) for host in hosts)
        reached = [network for network in networks if network.interface and _hosts_inside(numeric, network.cidr)]
        used = {network.interface for network in reached}
        return _Plan(settings=settings, hosts=hosts,
                     interfaces=[iface for iface in interfaces if iface.name in used],
                     onlink=[network.cidr for network in reached],
                     typed=request.typed_login(), stored=self._stored_logins(warnings),
                     known_cameras=known_cameras,
                     read_cameras=request.read_cameras or settings.read_cameras,
                     read_devices=read_devices, warnings=warnings)

    # ── the scan thread ──────────────────────────────────────────

    def _run(self, entry: _Entry, plan: _Plan) -> None:
        """The scan thread. Whatever happens in it - also a fault nobody foresaw - the job is ended,
        so that the service is free for the next scan."""
        state = JOB_FAILED
        try:
            state = self._scan(entry.job, plan)
        finally:
            if state == JOB_FAILED:
                # The sweep, the discovery call and the directed probes stop only at a cancel or at
                # their own time limit. After a fault nobody waits for them and nobody can cancel
                # the closed job, so they are told here - the next scan must not run beside them.
                entry.job.cancel_event.set()
            self._close(entry, state)

    def _scan(self, job: ScanJob, plan: _Plan) -> str:
        """The whole scan; returns the state the job ends in. Its partial result is linked in every case."""
        state = JOB_DONE
        self._log(job, f"scan {job.job_id[:8]} started: {len(plan.hosts)} addresses, "
                       f"single cameras: {plan.read_cameras}, limit {plan.settings.overall_deadline_sec:.0f} s")
        try:
            self._phases(job, plan)
        except Exception as exc:
            state = JOB_FAILED
            job.warn(plan.scrub(f"The scan stopped on an internal fault ({type(exc).__name__}: {exc}). "
                                "What was found until then is shown."))
        try:
            self._finish_devices(job, plan)
        except Exception as exc:
            state = JOB_FAILED
            job.warn(plan.scrub(f"The result could not be completed ({type(exc).__name__}: {exc})."))
        if job.cancelled and state == JOB_DONE:
            state = JOB_CANCELLED
        return state

    def _close(self, entry: _Entry, state: str) -> None:
        """End the job and say so in the log. The job counts as ended even if the summary line fails."""
        job = entry.job
        try:
            job.seal()                                # nothing a late worker brings is taken any more
            job.finish(state)
            summary = job.summary()
            self._log(job, f"scan {job.job_id[:8]} {state} after {job.elapsed():.1f} s: "
                           f"{summary['recorders']} recorders, {summary['cameras']} cameras, "
                           f"{summary['channels']} channels, {summary['need_attention']} need attention")
        finally:
            with self._lock:
                entry.ended = time.monotonic()
            entry.done.set()

    def _context(self, job: ScanJob, plan: _Plan) -> ScanContext:
        return ScanContext(settings=plan.settings, cancel=job.cancel_event,
                           log=lambda line: self._log(job, plan.scrub(line)))

    @staticmethod
    def _stopped(job: ScanJob) -> bool:
        """True when no further work may be started: cancelled, or the time is used up."""
        return job.cancelled or job.remaining() <= 0

    def _phases(self, job: ScanJob, plan: _Plan) -> None:
        handled = _Handled()
        job.set_phase(PHASE_FIND)
        self._find(job, plan, handled)
        if self._stopped(job):
            return
        # What the sweep had not settled while it ran (and everything, when it was a short one).
        job.set_phase(PHASE_IDENTIFY)
        self._identify(job, plan, handled, job.devices())
        if self._stopped(job) or not plan.read_devices:
            return
        job.set_phase(PHASE_READ)
        self._read_first(job, plan, handled, job.devices())
        if self._stopped(job):
            return
        self._read_cameras(job, plan, handled)

    # ── find ─────────────────────────────────────────────────────

    def _find(self, job: ScanJob, plan: _Plan, handled: _Handled) -> None:
        """The discovery call, the port sweep and the directed probes at the same time, each in a thread
        of this scan.

        The scan thread does not sit idle meanwhile: devices whose ports the
        sweep has settled are identified and, where due, read (_work_on).
        """
        wanted = set(plan.hosts)
        settled = _SettledHosts()
        direct = (_DirectProbes(job, wanted, plan.settings.discovery_direct_wait_sec)
                  if plan.settings.discovery_direct else None)

        def sweep() -> None:
            try:
                self._sweep(job, plan, settled.add, direct.add if direct is not None else None)
            finally:
                if direct is not None:
                    direct.no_more()                  # also after a fault: the probing thread must not wait on

        calls: List[Tuple[str, Callable[[], None]]] = [(_SWEEP, sweep)]
        if plan.interfaces:
            calls.append((_DISCOVERY, lambda: self._discover(job, plan, wanted)))
        if direct is not None:
            calls.append((_DIRECT, lambda: self._probe_directly(job, plan, direct)))
        pool = ThreadPoolExecutor(max_workers=len(calls), thread_name_prefix="camera-scan-find")
        try:
            futures = {pool.submit(call): name for name, call in calls}
            listening = [future for future, name in futures.items() if name == _DISCOVERY]
            if direct is not None:
                # Who answered the call to all is known when it is over; only the others are asked.
                if listening:
                    listening[0].add_done_callback(lambda _future: direct.start())
                else:
                    direct.start()
            waiting: List[str] = []                   # settled, and still given time to answer their probe

            def meanwhile() -> None:
                # Not before the discovery call is over: its answers add the maker,
                # the model and the ONVIF address to what the sweep knows of a device.
                if not all(future.done() for future in listening):
                    return
                waiting.extend(settled.take())
                ready = [host for host in waiting if direct is None or direct.due(host)]
                if ready:
                    taken = set(ready)
                    waiting[:] = [host for host in waiting if host not in taken]
                    self._work_on(job, plan, handled, ready)

            # The finders stop by themselves at cancel and at their own time limit.
            for future in self._wait(job, plan, futures, "The {} failed", meanwhile):
                if not job.cancelled:
                    job.warn(f"The {futures[future]} did not end in time; {_GIVEN_UP[futures[future]]}.")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _work_on(self, job: ScanJob, plan: _Plan, handled: _Handled, hosts: Sequence[str]) -> None:
        """Identify the devices at these addresses now, and read the recorders and unknown devices among them."""
        devices = [device for device in (job.device(host) for host in hosts) if device is not None]
        if not devices or self._stopped(job):
            return
        self._identify(job, plan, handled, devices)
        if plan.read_devices and not self._stopped(job):
            self._read_first(job, plan, handled, devices)

    def _wait(self, job: ScanJob, plan: _Plan, futures: Mapping[Future[Any], Any],
              fault_lead: str, meanwhile: Optional[Callable[[], None]] = None) -> List[Future[Any]]:
        """Wait for workers of this scan; returns those that had not ended when the waiting was given up.

        Waiting ends when all are done, shortly after the scan's deadline, or
        shortly after a cancel. A worker that ended with an error becomes a
        warning on the job (fault_lead with the worker's name filled in).
        `meanwhile` is called between the looks at the workers, in this
        thread: work the scan can do while it waits.
        """
        pending = set(futures)
        give_up = job.deadline_at + _GRACE_SEC
        cancelled_at: Optional[float] = None
        while pending:
            finished, pending = wait_for_futures(pending, timeout=_WAIT_STEP_SEC)
            for future in finished:
                self._note_fault(job, plan, future, fault_lead.format(futures[future]))
            if meanwhile is not None and pending:
                meanwhile()
            now = time.monotonic()
            if job.cancelled and cancelled_at is None:
                cancelled_at = now
            if now >= give_up or (cancelled_at is not None and now - cancelled_at >= _CANCEL_GRACE_SEC):
                break
        return list(pending)

    @staticmethod
    def _note_fault(job: ScanJob, plan: _Plan, future: Future[Any], lead: str) -> None:
        """A worker that ended with an error becomes a warning on the job - never a silent loss."""
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            job.warn(plan.scrub(f"{lead} ({type(error).__name__}: {error})."))

    def _discover(self, job: ScanJob, plan: _Plan, wanted: Set[str]) -> None:
        settings = plan.settings

        def heard(announcement: discovery.Announcement) -> None:
            if announcement.ip not in wanted:
                return                                # it answered, but nobody asked for its address
            with job.lock:
                vendors.apply_announcement(job.add_device(announcement.ip, FOUND_BY_DISCOVERY), announcement)

        result = discovery.ws_discover(plan.interfaces, listen_sec=settings.discovery_listen_sec,
                                       sends=settings.discovery_sends, gap_sec=settings.discovery_gap_sec,
                                       cancel=job.cancel_event, on_found=heard, group=self._discovery_group)
        for text in result.errors[:_MAX_SHOWN_ERRORS]:
            job.warn(f"Discovery: {text}")

    def _probe_directly(self, job: ScanJob, plan: _Plan, direct: _DirectProbes) -> None:
        """Send the discovery probe to the devices that did not announce themselves, as the sweep finds them.

        Runs in a thread of this scan until the sweep is over and the last
        device that was asked has had its time to answer; it ends earlier
        with the scan. What a device answers is taken exactly like an answer
        to the call to all. No login is used.
        """
        settings = plan.settings

        def heard(announcement: discovery.Announcement) -> None:
            with job.lock:
                if not job.sealed:                    # an answer that comes after the result was completed is dropped
                    vendors.apply_announcement(job.add_device(announcement.ip, FOUND_BY_DISCOVERY), announcement)

        try:
            result = discovery.ws_probe_hosts(direct, per_sec=settings.discovery_direct_per_sec,
                                              wait_sec=settings.discovery_direct_wait_sec, cancel=job.cancel_event,
                                              deadline=job.deadline_at, on_found=heard, port=self._direct_port)
        finally:
            direct.end()                              # whatever happened: no device waits for a probe any more
        for text in result.errors[:_MAX_SHOWN_ERRORS]:
            job.warn(f"Directed discovery: {text}")

    def _sweep_deadline(self, job: ScanJob, settings: ScannerSettings) -> float:
        reserve = min(settings.device_deadline_sec + _READ_RESERVE_EXTRA_SEC,
                      settings.overall_deadline_sec * _READ_RESERVE_SHARE)
        return job.deadline_at - reserve

    def _sweep(self, job: ScanJob, plan: _Plan, on_settled: Optional[Callable[[str], None]] = None,
               on_device: Optional[Callable[[str], None]] = None) -> None:
        """The port sweep. `on_device(address)` is called for every open port, after the port was noted."""
        settings = plan.settings

        def opened(host: str, port: int) -> None:
            with job.lock:
                job.add_device(host, FOUND_BY_SWEEP).note_open_port(port, port_role(port, self._port_roles))
            if on_device is not None:
                on_device(host)

        result = discovery.tcp_sweep(
            plan.hosts, settings.sweep_ports, timeout=settings.sweep_timeout_sec, attempts=settings.sweep_attempts,
            concurrency=settings.sweep_concurrency, hosts_per_sec=settings.sweep_hosts_per_sec,
            onlink_networks=plan.onlink, cancel=job.cancel_event, deadline=self._sweep_deadline(job, settings),
            on_found=opened, on_progress=lambda checked: job.set_progress(hosts_swept=checked),
            on_settled=on_settled)
        job.set_progress(hosts_swept=result.hosts_checked)
        if not result.complete and not job.cancelled:
            job.warn(f"The port sweep covered {result.hosts_checked} of {result.hosts_total} addresses before "
                     "its share of the scan's time limit was used up. Devices on the other addresses may be "
                     "missing: scan fewer networks at a time.")
        for text in result.errors[:_MAX_SHOWN_ERRORS]:
            job.warn(f"Port sweep: {text}")

    # ── workers for identify and read ────────────────────────────

    def _for_each(self, job: ScanJob, plan: _Plan, name: str, workers: int, devices: Sequence[Device],
                  work: Callable[[Device], None]) -> None:
        """Run work(device) for every device in a pool of this scan's own, at most `workers` at a time.

        Each call is bounded by the device's deadline, so the pool empties by
        itself; giving up the wait (see _wait) is only a last line of defence.
        """
        if not devices:
            return
        pool = ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(devices))),
                                  thread_name_prefix=f"camera-scan-{name}")
        try:
            futures = {pool.submit(work, device): device.ip for device in devices}
            unfinished = self._wait(job, plan, futures, "A worker (" + name + ", {}) failed")
            if unfinished and not job.cancelled:
                job.warn(f"{len(unfinished)} device(s) did not finish the '{name}' step before the scan's "
                         "time limit.")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _client(self, job: ScanJob, plan: _Plan, device: Device, login: Optional[Login]) -> DeviceHttp:
        """A client for one device whose time ends with the device's share or with the scan, whichever is first."""
        deadline = min(time.monotonic() + plan.settings.device_deadline_sec, job.deadline_at)
        return DeviceHttp.for_device(device, login=login, settings=plan.settings, deadline=deadline,
                                     cancel=job.cancel_event)

    # ── identify ─────────────────────────────────────────────────

    def _identify(self, job: ScanJob, plan: _Plan, handled: _Handled, devices: Sequence[Device]) -> None:
        """Identify those of the devices that have not been identified yet. No login is offered."""
        due = [device for device in devices if device.ip not in handled.identified]
        handled.identified.update(device.ip for device in due)
        context = self._context(job, plan)

        def identify(device: Device) -> None:
            if self._stopped(job):
                return
            draft = device.draft()
            with self._client(job, plan, draft, None) as http:      # no login: nothing is offered yet
                vendors.identify_device(draft, http, context)
            if job.take(device, draft):
                job.bump("devices_identified")

        self._for_each(job, plan, PHASE_IDENTIFY, plan.settings.identify_concurrency, due, identify)

    # ── read ─────────────────────────────────────────────────────

    def _read_first(self, job: ScanJob, plan: _Plan, handled: _Handled, devices: Sequence[Device]) -> None:
        """Read the recorders and the devices of unknown kind among these; recorders go first."""
        due = [device for device in devices
               if device.ip not in handled.read and device.state == STATE_FOUND and device.kind != KIND_CAMERA]
        due.sort(key=lambda device: device.kind != KIND_RECORDER)
        self._read_devices(job, plan, handled, due)

    def _read_cameras(self, job: ScanJob, plan: _Plan, handled: _Handled) -> None:
        """The single cameras the policy allows. Last, when it is known which cameras the recorders explain."""
        with job.lock:
            fold_behind_recorders(job.devices())
        # A device is offered the login once, whatever it turned out to be: what was read above is left out.
        cameras = [device for device in job.devices()
                   if device.ip not in handled.read and device.state == STATE_FOUND and device.kind == KIND_CAMERA]
        self._read_devices(job, plan, handled, self._cameras_to_read(plan, cameras))

    def _cameras_to_read(self, plan: _Plan, cameras: List[Device]) -> List[Device]:
        """Apply the policy for single cameras; cameras that are left out get the reason as their message."""
        if plan.read_cameras == "all":
            return cameras
        if plan.read_cameras == "none":
            for camera in cameras:
                camera.set_state(STATE_FOUND, _NOT_READ_CAMERAS_OFF)
            return []
        own = [camera for camera in cameras if camera.behind_recorder is None]
        for camera in cameras:
            if camera.behind_recorder is not None:
                camera.set_state(STATE_FOUND, f"Not read: this camera is channel {camera.behind_recorder['channel']} "
                                              f"of the recorder at {camera.behind_recorder['ip']}.")
        limit = plan.settings.auto_read_camera_limit
        if len(own) <= limit:
            return own
        for camera in own:
            camera.set_state(STATE_FOUND, f"Not read: {len(own)} single cameras were found, more than the {limit} "
                                          "that are read automatically. Choose to read all cameras, or scan "
                                          "this camera on its own.")
        return []

    def _read_devices(self, job: ScanJob, plan: _Plan, handled: _Handled, devices: Sequence[Device]) -> None:
        handled.read.update(device.ip for device in devices)
        job.bump("devices_to_read", len(devices))
        context = self._context(job, plan)

        def read(device: Device) -> None:
            if self._stopped(job):
                return                                # the reason is written when the job is closed
            draft = device.draft()
            with self._client(job, plan, draft, plan.login_for(device.ip)) as http:
                vendors.read_device(draft, http, context)
            if job.take(device, draft):
                job.bump("devices_read")

        self._for_each(job, plan, PHASE_READ, plan.settings.read_concurrency, devices, read)

    # ── link ─────────────────────────────────────────────────────

    def _finish_devices(self, job: ScanJob, plan: _Plan) -> None:
        """Complete the result, also a partial one: fold, mark what is already added, suggest names."""
        job.set_phase(PHASE_LINK)
        timed_out = not job.cancelled and job.remaining() <= 0
        with job.lock:
            # A worker that is still inside a device's answer writes to its own draft; from here on
            # the draft is not taken any more, so nothing lands in the result after it was linked.
            job.seal()
            devices = job.devices()
            fold_behind_recorders(devices)
            naming.mark_configured(devices, plan.known_cameras)
            naming.suggest_names(devices, [str(camera.get("name") or "") for camera in plan.known_cameras],
                                 self._name_key)
            cut_short = self._explain_unread(devices, plan, job.cancelled, timed_out)
        if timed_out and cut_short:
            job.warn(f"The scan reached its time limit of {job.deadline_sec:.0f} s; {cut_short} device(s) were "
                     "not read. Scan fewer networks at a time, or scan the missing devices on their own.")

    @staticmethod
    def _explain_unread(devices: Sequence[Device], plan: _Plan, cancelled: bool, timed_out: bool) -> int:
        """Give every device that was found but not read a sentence saying why.

        Returns how many of them were not read because the time ran out.
        """
        cut_short = 0
        for device in devices:
            if device.state != STATE_FOUND or device.channels or device.message:
                continue
            if cancelled:
                device.message = _NOT_READ_CANCELLED
            elif timed_out:
                device.message = _NOT_READ_TIME
                cut_short += 1
            elif not plan.read_devices:
                device.message = _NOT_READ_OFF
            else:
                device.message = "Found, not read."
        return cut_short
