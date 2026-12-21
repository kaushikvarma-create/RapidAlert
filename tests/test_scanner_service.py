"""The scan service: phases, logins, policy for single cameras, deadline, cancel, one scan at a time.

No real network. Scans either look at fake devices on 127.0.0.1
(tests/scanner_fakes.py), or - where several devices are needed, which one
address cannot give - run with the finders and readers replaced by scripts.
"""
from __future__ import annotations

import dataclasses
import io
import json
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

import pytest

from backend.scanner import ScanBusy, ScanRequest, ScanService, discovery, netinfo, vendors
from backend.scanner import __main__ as cli
from backend.scanner import service as service_module
from backend.scanner.models import (
    FOUND_BY_DISCOVERY,
    FOUND_BY_SWEEP,
    KIND_CAMERA,
    KIND_RECORDER,
    STATE_FOUND,
    STATE_READ,
    TYPED_LOGIN_LABEL,
    VENDOR_HIKVISION,
    Device,
    Login,
    make_channel,
)
from tests import scanner_fakes as fakes
from tests.scanner_fakes import HOST, PASSWORD, USERNAME, WRONG_PASSWORD
from tests.scanner_testkit import (
    ADDR_JSON,
    LOOPBACK_ENTRY,
    ROUTE_JSON,
    STORED_LABEL,
    finished,
    in_phase,
    install_local_only_guard,
    make_service,
    no_ip_reader,
    stored_login,
)


@pytest.fixture(autouse=True)
def only_local_network(monkeypatch):
    install_local_only_guard(monkeypatch)


def scan(service: ScanService, **request: Any) -> Dict[str, Any]:
    request.setdefault("targets", [HOST])
    job = service.start(ScanRequest(**request))
    return finished(service, job.job_id)


def only_device(job: Dict[str, Any]) -> Dict[str, Any]:
    assert len(job["devices"]) == 1, job["devices"]
    return job["devices"][0]


# ── a whole scan against one fake recorder ───────────────────────

def test_recorder_is_found_identified_read_and_linked():
    lines: List[str] = []
    known = [{"name": "Dock", "host": HOST, "port": 554, "path": "/streaming/channels/4%301",
              "login_label": STORED_LABEL}]
    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port], known=known, log=lines.append)
        job = scan(service)
    assert job["state"] == "done" and job["phase"] == "done" and job["warnings"] == []
    assert job["progress"] == {"hosts_total": 1, "hosts_swept": 1, "devices_found": 1, "devices_identified": 1,
                               "devices_read": 1, "devices_to_read": 1}
    device = only_device(job)
    assert (device["kind"], device["vendor"], device["state"]) == ("recorder", "hikvision", "read")
    assert device["found_by"] == [FOUND_BY_SWEEP] and device["login_label"] == STORED_LABEL
    assert device["name"] == "Main Recorder" and device["http_port"] == recorder.port
    channels = {channel["number"]: channel for channel in device["channels"]}
    assert sorted(channels) == [1, 2, 3, 4, 5]
    # An offline channel is listed, as offline.
    assert channels[4]["online"] is False and channels[1]["online"] is True
    # Names: trimmed, the factory default flagged, suggestions unique within the result.
    assert channels[1]["name"] == "Gate 1" and channels[1]["suggested_name"] == "Gate_1"
    assert channels[5]["suggested_name"] == "Gate_1_2"
    assert channels[2]["name_source"] == "default" and channels[2]["suggested_name"] == "Main_Recorder_CH02"
    # Already a camera of the system: matched on the stream, however its path was written.
    assert channels[4]["configured_as"] == "Dock" and channels[4]["suggested_name"] == "Dock"
    assert job["summary"] == {"recorders": 1, "cameras": 0, "channels": 5, "online": 4, "already_added": 1,
                              "need_attention": 0}
    assert recorder.auth_failures == 0 and recorder.unasked_logins == 0
    assert len(lines) == 2 and all(line.startswith("[Scanner] ") for line in lines)


def test_no_login_reaches_the_result_or_the_log(capsys):
    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port])                     # log=print
        job_id = service.start(ScanRequest(targets=[HOST], username=USERNAME, password=PASSWORD)).job_id
        public = finished(service, job_id)
        job = service.get(job_id)
    assert only_device(public)["state"] == "read" and only_device(public)["login_label"] == TYPED_LOGIN_LABEL
    printed = capsys.readouterr()
    for text in (json.dumps(public), printed.out, printed.err, repr(job), repr(job.request), str(vars(job))):
        assert PASSWORD not in text
    assert USERNAME not in json.dumps(public)
    assert "typed_login" not in public                              # the request is not part of the public job
    assert job.login_for(TYPED_LOGIN_LABEL) == Login(TYPED_LOGIN_LABEL, USERNAME, PASSWORD)   # memory only


def test_wrong_login_is_tried_once_and_reported():
    with fakes.FakeHikvisionRecorder() as recorder:
        job = scan(make_service([recorder.port], logins=[stored_login(WRONG_PASSWORD)]))
    device = only_device(job)
    assert device["state"] == "login_rejected" and device["login_label"] == STORED_LABEL
    assert "once" in device["message"] and WRONG_PASSWORD not in json.dumps(job)
    assert recorder.auth_failures == 1                              # the lock-out budget: one refused try
    assert job["summary"]["need_attention"] == 1 and device["channels"] == []


def test_typed_login_is_used_instead_of_the_stored_one():
    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port], logins=[stored_login(WRONG_PASSWORD)])
        job = scan(service, username=USERNAME, password=PASSWORD)
    device = only_device(job)
    assert device["state"] == "read" and device["login_label"] == TYPED_LOGIN_LABEL
    assert recorder.auth_failures == 0                              # the stored (wrong) login was never sent


def test_without_any_login_the_device_asks_for_one_and_none_is_sent():
    with fakes.FakeHikvisionRecorder() as recorder:
        job = scan(make_service([recorder.port], logins=[]))
    device = only_device(job)
    assert device["state"] == "login_needed" and device["login_label"] is None
    assert recorder.auth_failures == 0 and recorder.unasked_logins == 0 and recorder.auth_successes == 0


def test_a_configured_device_gets_the_login_its_cameras_use():
    logins = [stored_login(WRONG_PASSWORD, "stored login 1"), stored_login(PASSWORD, "stored login 2")]
    known = [{"name": "Gate", "host": HOST, "port": 554, "path": "/Streaming/Channels/101",
              "login_label": "stored login 2"}]
    with fakes.FakeHikvisionRecorder() as recorder:
        job = scan(make_service([recorder.port], logins=logins, known=known))
    device = only_device(job)
    assert device["state"] == "read" and device["login_label"] == "stored login 2"
    assert recorder.auth_failures == 0


def test_read_devices_can_be_switched_off():
    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port])
        job_id = service.start(ScanRequest(targets=[HOST]), read_devices=False).job_id
        job = finished(service, job_id)
    device = only_device(job)
    assert device["state"] == "found" and device["vendor"] == "hikvision" and "switched off" in device["message"]
    assert recorder.auth_successes == 0 and recorder.auth_failures == 0
    assert job["progress"]["devices_identified"] == 1 and job["progress"]["devices_read"] == 0


def test_video_port_only_device_is_read_over_rtsp():
    with fakes.FakeRtsp(path="/") as device:                        # an unknown maker is asked for '/' only
        job = scan(make_service([device.port], roles={device.port: "rtsp"}))
    found = only_device(job)
    assert found["rtsp_port"] == device.port and found["http_port"] is None
    assert found["state"] == "read" and found["login_label"] == STORED_LABEL
    assert [channel["stream_path"] for channel in found["channels"]] == ["/"]
    assert device.auth_failures == 0


def test_nothing_listening_gives_an_empty_result():
    job = scan(make_service([fakes.free_port()]))
    assert job["state"] == "done" and job["devices"] == []
    assert job["progress"]["hosts_swept"] == 1 and job["progress"]["devices_found"] == 0


# ── discovery joins the sweep ────────────────────────────────────

class _LoopbackDiscovery(ScanService):
    """Sends the discovery call from 127.0.0.1 (which the interface table of a real machine never offers)."""

    def _plan(self, request, read_devices):
        plan = super()._plan(request, read_devices)
        plan.interfaces = [netinfo.Interface("lo", HOST, "127.0.0.0/8")]
        return plan


def test_discovered_onvif_device_is_read_with_the_login():
    scopes = "onvif://www.onvif.org/hardware/CAM-TEST-2MP onvif://www.onvif.org/name/CAM-TEST-2MP"
    with fakes.FakeOnvif() as device, fakes.FakeDiscoveryResponder(device.device_service, scopes) as responder:
        service = make_service([device.port], service_class=_LoopbackDiscovery,
                               discovery_group=(HOST, responder.port))
        job = scan(service, read_cameras="all")
        assert responder.probes
    found = only_device(job)
    assert set(found["found_by"]) == {FOUND_BY_DISCOVERY, FOUND_BY_SWEEP}
    assert found["kind"] == "camera" and found["model"]
    assert found["state"] == "read" and found["login_label"] == STORED_LABEL
    assert len(found["channels"]) == 1                              # one camera per video source, not per profile
    assert device.auth_failures == 0


def test_discovery_answers_from_addresses_nobody_asked_for_are_left_out():
    scopes = "onvif://www.onvif.org/hardware/CAM-TEST-2MP"
    with fakes.FakeDiscoveryResponder(f"http://{HOST}:8000/onvif/device_service", scopes) as responder:

        class Elsewhere(_LoopbackDiscovery):
            def _plan(self, request, read_devices):
                plan = super()._plan(request, read_devices)
                plan.hosts = ["127.0.0.9"]                          # the answer will come from 127.0.0.1
                return plan

        service = make_service([fakes.free_port()], service_class=Elsewhere, discovery_group=(HOST, responder.port))
        job = scan(service)
        assert responder.probes
    assert job["devices"] == []


# ── what to scan ─────────────────────────────────────────────────

def test_networks_come_from_interfaces_and_routes_without_hotspot_and_dead_links():
    answer = make_service().networks()
    assert answer["limit"] == 4096
    assert [(n["cidr"], n["interface"], n["source"], n["addresses"]) for n in answer["networks"]] == [
        ("10.9.8.0/24", "eth-test", "interface", 254), ("10.9.4.0/22", "eth-test", "route", 1022)]
    assert all(network["selected"] for network in answer["networks"])


def test_networks_of_configured_cameras_are_offered_too():
    known = [{"name": "Far", "host": "10.20.30.40", "port": 554, "path": "/a", "login_label": None}]
    networks = make_service(known=known).networks()["networks"]
    assert networks[-1] == {"cidr": "10.20.30.0/24", "interface": None, "source": "cameras", "addresses": 254,
                            "selected": True}


def test_default_targets_are_the_candidate_networks_without_the_machine_itself():
    plan = make_service()._plan(ScanRequest(), True)                # planned only - nothing is started
    assert len(plan.hosts) == 254 + 1022 - 1 and "10.9.8.2" not in plan.hosts
    assert plan.hosts[0] == "10.9.4.1" and plan.hosts[-1] == "10.9.8.254"
    assert [iface.name for iface in plan.interfaces] == ["eth-test"]
    assert sorted(plan.onlink) == ["10.9.4.0/22", "10.9.8.0/24"]


def test_a_single_address_scans_only_that_address():
    plan = make_service()._plan(ScanRequest(targets=["10.9.8.77"]), True)
    assert plan.hosts == ["10.9.8.77"] and plan.onlink == ["10.9.8.0/24"]
    far = make_service()._plan(ScanRequest(targets=["10.55.0.7"]), True)
    assert far.hosts == ["10.55.0.7"] and far.interfaces == [] and far.onlink == []


@pytest.mark.parametrize("targets, words", [
    (["not-an-address"], "not an address"),
    (["10.0.0.0/8"], "at most 4096"),
    (["10.9.0.0/21", "10.9.16.0/21", "10.9.32.0/24"], "at most 4096"),      # 4346 addresses together
    (["fe80::1"], "IPv4"),
    (["10.9.8.2"], "this machine's own"),
])
def test_bad_targets_are_refused_with_a_plain_sentence(targets, words):
    service = make_service()
    with pytest.raises(ValueError) as refused:
        service.start(ScanRequest(targets=targets))
    assert words in str(refused.value)
    assert service.running_job() is None


def test_no_network_and_no_target_is_refused():
    with pytest.raises(ValueError) as refused:
        make_service(ip_reader=no_ip_reader).start(ScanRequest())
    assert "Type an address" in str(refused.value)


def test_the_machines_own_addresses_are_never_scanned():
    with_loopback = json.dumps([LOOPBACK_ENTRY, *json.loads(ADDR_JSON)])
    service = make_service(ip_reader=lambda table: with_loopback if table == "addr" else ROUTE_JSON)
    with pytest.raises(ValueError):
        service.start(ScanRequest(targets=[HOST]))


def test_half_a_login_is_refused():
    service = make_service()
    with pytest.raises(ValueError) as refused:
        service.start(ScanRequest(targets=[HOST], password=PASSWORD))
    assert "without a user name" in str(refused.value) and PASSWORD not in str(refused.value)


def test_unreadable_interface_tables_still_allow_typed_targets():
    with fakes.FakeHikvisionRecorder() as recorder:
        job = scan(make_service([recorder.port], ip_reader=no_ip_reader))
    assert only_device(job)["state"] == "read"
    assert any("could not be read" in warning for warning in job["warnings"])


def test_failing_providers_become_warnings_not_failures():
    def broken():
        raise RuntimeError("provider down")

    with fakes.FakeHikvisionRecorder() as recorder:
        service = ScanService(settings_provider=broken, logins_provider=broken, known_cameras_provider=broken,
                              hotspot_interface_provider=broken, log=lambda _line: None,
                              ip_reader=no_ip_reader)
        # Defaults apply (ports 554/80/443), so nothing is found on this machine; the scan still runs.
        job = scan(service)
    assert job["state"] == "done" and len(job["warnings"]) >= 3
    assert recorder.requests == []


# ── one scan at a time, cancel, deadline, kept jobs ──────────────

SLOW = {"http_read_timeout_sec": 20.0, "device_deadline_sec": 30.0, "overall_deadline_sec": 60.0}


def test_second_scan_is_refused_while_one_runs_and_cancel_ends_it():
    with fakes.SilentHost() as silent:
        service = make_service([silent.port], settings=SLOW)
        job = service.start(ScanRequest(targets=[HOST]))
        assert in_phase(service, job.job_id, "identify")
        with pytest.raises(ScanBusy) as busy:
            service.start(ScanRequest(targets=[HOST]))
        assert busy.value.job_id == job.job_id
        assert job.to_public()["devices"][0]["ip"] == HOST          # partial result while it runs
        started = time.monotonic()
        assert service.cancel(job.job_id) is job
        public = finished(service, job.job_id, timeout=5.0)
        assert time.monotonic() - started < 3.0                     # not the 20 s the device would have taken
    assert public["state"] == "cancelled" and public["phase"] == "cancelled"
    device = only_device(public)
    assert device["state"] == "found" and "cancelled" in device["message"]
    # The service is free again.
    assert scan(make_service([fakes.free_port()]))["state"] == "done"
    assert service.running_job() is None
    assert scan(service, targets=[HOST])["state"] == "done"


def test_cancel_of_an_unknown_or_finished_job_changes_nothing():
    service = make_service([fakes.free_port()])
    assert service.cancel("no-such-job") is None and service.get("no-such-job") is None
    job = service.start(ScanRequest(targets=[HOST]))
    finished(service, job.job_id)
    assert service.cancel(job.job_id) is job and job.state == "done"


class _ShortDeadline(ScanService):
    """A scan with less time than the settings' lower bound allows, so the deadline is reached quickly."""

    deadline_sec = 0.7

    def _plan(self, request, read_devices):
        plan = super()._plan(request, read_devices)
        plan.settings = dataclasses.replace(plan.settings, overall_deadline_sec=self.deadline_sec)
        return plan


def test_the_scan_ends_at_its_deadline_and_keeps_what_it_found():
    with fakes.SilentHost() as silent:
        service = make_service([silent.port], settings=SLOW, service_class=_ShortDeadline)
        started = time.monotonic()
        job = scan(service)
        took = time.monotonic() - started
    assert job["state"] == "done" and job["deadline_sec"] == 0.7
    assert took < 0.7 + 2.5                                         # not the 20 s the device would have taken
    device = only_device(job)                                       # the silent device is still reported
    assert device["state"] in ("timeout", "found") and device["message"]
    assert job["progress"]["devices_read"] == 0


def test_devices_left_unread_say_why():
    plan = make_service()._plan(ScanRequest(targets=["10.9.8.20"]), True)
    devices = [Device(ip="10.9.8.20"), Device(ip="10.9.8.21", message="Not read: policy."),
               Device(ip="10.9.8.22", state=STATE_READ)]
    assert ScanService._explain_unread(devices, plan, cancelled=False, timed_out=True) == 1
    assert "time limit" in devices[0].message and devices[1].message == "Not read: policy."
    assert devices[2].message == ""
    devices[0].message = ""
    assert ScanService._explain_unread(devices, plan, cancelled=True, timed_out=False) == 0
    assert "cancelled" in devices[0].message


def test_finished_jobs_are_kept_up_to_the_limit_and_for_a_while_only():
    service = make_service([fakes.free_port()], settings={"jobs_kept": 2})
    ids = []
    for _ in range(3):
        job = service.start(ScanRequest(targets=[HOST], username=USERNAME, password=PASSWORD))
        finished(service, job.job_id)
        ids.append(job.job_id)
    # Never more than two finished jobs: the oldest went when the third had ended.
    assert service.get(ids[0]) is None
    assert service.get(ids[1]) is not None and service.get(ids[2]) is not None
    assert service.get(ids[2]).login_for(TYPED_LOGIN_LABEL) is not None
    # Time passes: a job older than job_keep_sec is gone, and its logins with it.
    service._entries[ids[1]].ended -= 1800 + 1
    assert service.get(ids[1]) is None and service.get(ids[2]) is not None
    assert ids[1] not in service._entries


def test_a_fault_inside_the_scan_fails_the_job_and_keeps_the_service_usable(monkeypatch):
    def broken_sweep(*_args, **_kwargs):
        raise RuntimeError(f"sweep exploded near {PASSWORD}")

    monkeypatch.setattr(discovery, "tcp_sweep", broken_sweep)
    service = make_service([fakes.free_port()])
    job = scan(service)
    assert job["state"] == "done"                                   # a failed finder is a warning; the scan goes on
    assert any("port sweep failed" in warning for warning in job["warnings"])
    assert PASSWORD not in json.dumps(job)                          # the stored password is blanked in fault texts

    def broken_phase(*_args, **_kwargs):
        raise RuntimeError("phase exploded")

    monkeypatch.setattr(service, "_find", broken_phase)
    job = scan(service)
    assert job["state"] == "failed" and any("internal fault" in warning for warning in job["warnings"])
    monkeypatch.undo()
    install_local_only_guard(monkeypatch)
    assert scan(service)["state"] == "done"


def test_shutdown_cancels_a_running_scan():
    with fakes.SilentHost() as silent:
        service = make_service([silent.port], settings=SLOW)
        job = service.start(ScanRequest(targets=[HOST]))
        assert in_phase(service, job.job_id, "identify")
        service.shutdown()
        assert finished(service, job.job_id, timeout=5.0)["state"] == "cancelled"
    service.shutdown()                                              # nothing running: nothing happens


# ── several devices: finders and readers replaced by scripts ─────

class Script:
    """Stands in for the network: which devices exist, and what reading them gives."""

    def __init__(self, monkeypatch, recorders: Dict[str, List[str]], cameras: List[str], unknown: List[str] = (),
                 answering: List[str] = ()):
        self.recorders, self.cameras, self.unknown = recorders, list(cameras), list(unknown)
        self.answering = list(answering)                    # devices that answer a probe of their own
        self.asked: List[str] = []                          # devices that were sent one
        self.identified: List[str] = []
        self.read: List[str] = []
        self.logins: Dict[str, Optional[str]] = {}
        self.identify_logins: List[Optional[Login]] = []
        self.threads: set = set()
        monkeypatch.setattr(discovery, "tcp_sweep", self.sweep)
        monkeypatch.setattr(discovery, "ws_discover", self.discover)
        monkeypatch.setattr(discovery, "ws_probe_hosts", self.probe_hosts)
        monkeypatch.setattr(vendors, "identify_device", self.identify)
        monkeypatch.setattr(vendors, "read_device", self.read_device)

    def sweep(self, hosts, ports, *, on_found=None, on_progress=None, **_rest):
        self.threads.add(threading.current_thread().name)
        hosts = list(hosts)
        for ip in [*self.recorders, *self.unknown, *self.cameras]:
            if ip in hosts:
                on_found(ip, 80)
                on_found(ip, 554)
        on_progress(len(hosts))
        return discovery.SweepResult(hosts_total=len(hosts), hosts_checked=len(hosts))

    def discover(self, interfaces, *, on_found=None, **_rest):
        self.threads.add(threading.current_thread().name)
        for ip in self.cameras:
            on_found(discovery.Announcement(ip=ip, xaddrs=[f"http://{ip}/onvif/device_service"], scopes=[],
                                            types=[], hardware="CAM-TEST-4MP", name="CAM-TEST-4MP"))
        return discovery.DiscoveryResult()

    def probe_hosts(self, hosts, *, on_found=None, **_rest):
        """In place of the directed probes: takes the hosts the way the real one does and sends nothing."""
        self.threads.add(threading.current_thread().name)
        for ip in hosts:
            if ip is None:
                time.sleep(0.01)                            # "none at the moment"
                continue
            self.asked.append(ip)
            if ip in self.answering:
                on_found(discovery.Announcement(ip=ip, xaddrs=[f"http://{ip}/onvif/device_service"], scopes=[],
                                                types=[], hardware="CAM-TEST-4MP", name="CAM-TEST-4MP"))
        return discovery.DiscoveryResult()

    def identify(self, device, http, ctx=None):
        self.threads.add(threading.current_thread().name)
        self.identified.append(device.ip)
        self.identify_logins.append(http.login)
        device.vendor = VENDOR_HIKVISION
        if device.ip in self.recorders:
            device.kind = KIND_RECORDER

    def read_device(self, device, http, ctx):
        self.threads.add(threading.current_thread().name)
        self.read.append(device.ip)
        self.logins[device.ip] = http.login.label if http.login else None
        if device.ip in self.recorders:
            device.model = "NVR-TEST-64"
            device.set_name("Yard Recorder")
            device.channels = [make_channel(number, f"Gate {number}", online=True, camera_ip=camera_ip,
                                            stream_path=f"/Streaming/Channels/{number}01")
                               for number, camera_ip in enumerate(self.recorders[device.ip], 1)]
        else:
            device.kind = KIND_CAMERA
            device.channels = [make_channel(1, "Lobby", online=True, stream_path="/Streaming/Channels/101")]
        device.login_label = http.login.label if http.login else None
        device.set_state(STATE_READ, "read")


RECORDER = "10.9.8.5"
BEHIND = ["10.9.8.11", "10.9.8.12"]
ALONE = "10.9.8.13"
ODD = "10.9.8.40"


def scripted_scan(monkeypatch, read_cameras=None, limit=40, **service_options):
    script = Script(monkeypatch, {RECORDER: BEHIND}, [*BEHIND, ALONE], [ODD])
    settings = {"auto_read_camera_limit": limit, "read_concurrency": 1}
    service = make_service(settings=settings, **service_options)
    job = service.start(ScanRequest(targets=["10.9.8.0/26"], read_cameras=read_cameras))
    public = finished(service, job.job_id)
    return script, public, {device["ip"]: device for device in public["devices"]}


def test_recorders_and_unknown_devices_are_read_first_then_the_cameras(monkeypatch):
    script, job, devices = scripted_scan(monkeypatch)
    assert job["state"] == "done" and sorted(devices) == sorted([RECORDER, *BEHIND, ALONE, ODD])
    assert sorted(script.identified) == sorted(devices)
    assert script.read == [RECORDER, ODD, ALONE]                    # cameras behind the recorder are not read
    assert set(script.identify_logins) == {None}                    # identifying never carries a login
    assert script.logins == {RECORDER: STORED_LABEL, ODD: STORED_LABEL, ALONE: STORED_LABEL}
    assert job["progress"]["devices_to_read"] == 3 and job["progress"]["devices_read"] == 3
    assert job["progress"]["hosts_total"] == 61 and job["progress"]["hosts_swept"] == 61   # /26 without itself


def test_cameras_behind_a_recorder_are_folded_under_its_channels(monkeypatch):
    _script, job, devices = scripted_scan(monkeypatch)
    for number, ip in enumerate(BEHIND, 1):
        camera = devices[ip]
        assert camera["behind_recorder"] == {"ip": RECORDER, "channel": number, "name": f"Gate {number}"}
        assert camera["name"] == f"Gate {number}" and camera["state"] == "found" and camera["channels"] == []
        assert f"channel {number} of the recorder" in camera["message"]
        assert set(camera["found_by"]) == {FOUND_BY_DISCOVERY, FOUND_BY_SWEEP}
    assert devices[ALONE]["behind_recorder"] is None and devices[ALONE]["state"] == "read"
    assert [channel["suggested_name"] for channel in devices[RECORDER]["channels"]] == ["Gate_1", "Gate_2"]
    # Folded cameras are counted once, as the recorder's channels.
    assert job["summary"]["recorders"] == 1 and job["summary"]["cameras"] == 4
    assert job["summary"]["channels"] == 2 + 1 + 1


def test_auto_leaves_single_cameras_unread_when_there_are_more_than_the_limit(monkeypatch):
    script, _job, devices = scripted_scan(monkeypatch, limit=0)
    assert script.read == [RECORDER, ODD]
    assert devices[ALONE]["state"] == "found" and "more than the 0" in devices[ALONE]["message"]
    assert devices[ALONE]["login_label"] is None                    # no login was offered to it


def test_read_cameras_all_reads_every_camera_and_none_reads_no_camera(monkeypatch):
    script, _job, devices = scripted_scan(monkeypatch, read_cameras="all", limit=0)
    assert script.read[:2] == [RECORDER, ODD] and sorted(script.read[2:]) == sorted([*BEHIND, ALONE])
    assert devices[BEHIND[0]]["behind_recorder"]["channel"] == 1    # still folded, and not suggested twice
    assert devices[BEHIND[0]]["channels"][0]["suggested_name"] == ""
    monkeypatch.undo()
    install_local_only_guard(monkeypatch)
    script, _job, devices = scripted_scan(monkeypatch, read_cameras="none")
    assert script.read == [RECORDER, ODD]
    assert "switched off" in devices[ALONE]["message"] and devices[ALONE]["state"] == "found"


def test_the_typed_login_goes_to_every_device_that_is_read(monkeypatch):
    script = Script(monkeypatch, {RECORDER: BEHIND}, [ALONE])
    service = make_service(logins=[stored_login(WRONG_PASSWORD)])
    job = service.start(ScanRequest(targets=[RECORDER, ALONE], username=USERNAME, password=PASSWORD))
    finished(service, job.job_id)
    assert script.logins == {RECORDER: TYPED_LOGIN_LABEL, ALONE: TYPED_LOGIN_LABEL}


def test_the_scan_runs_in_threads_of_its_own(monkeypatch):
    script, job, _devices = scripted_scan(monkeypatch)
    assert job["state"] == "done"
    assert script.threads and all(name.startswith("camera-scan") for name in script.threads)
    assert threading.current_thread().name not in script.threads
    # Nothing of the scan is left behind when it has ended.
    assert fakes.wait_for(lambda: not [thread for thread in threading.enumerate()
                                       if thread.name.startswith("camera-scan")])


def test_a_reader_that_raises_costs_one_device_not_the_scan(monkeypatch):
    script = Script(monkeypatch, {RECORDER: []}, [ALONE])

    def read_device(device, http, ctx):
        if device.ip == RECORDER:
            raise RuntimeError("reader exploded")
        script.read_device(device, http, ctx)

    monkeypatch.setattr(vendors, "read_device", read_device)
    service = make_service()
    job = finished(service, service.start(ScanRequest(targets=[RECORDER, ALONE])).job_id)
    assert job["state"] == "done"
    assert any(RECORDER in warning and "RuntimeError" in warning for warning in job["warnings"])
    states = {device["ip"]: device["state"] for device in job["devices"]}
    assert states == {RECORDER: STATE_FOUND, ALONE: STATE_READ}


def test_an_incomplete_sweep_is_said_in_a_warning(monkeypatch):
    def sweep(hosts, ports, **_rest):
        return discovery.SweepResult(hosts_total=61, hosts_checked=20, complete=False, errors=["socket limit"])

    monkeypatch.setattr(discovery, "tcp_sweep", sweep)
    monkeypatch.setattr(discovery, "ws_discover", lambda *_a, **_k: discovery.DiscoveryResult(errors=["no route"]))
    service = make_service()
    job = finished(service, service.start(ScanRequest(targets=["10.9.8.0/26"])).job_id)
    text = " | ".join(job["warnings"])
    assert "20 of 61 addresses" in text and "socket limit" in text and "no route" in text
    assert job["progress"]["hosts_swept"] == 20


def test_the_sweep_is_given_the_settings_and_a_share_of_the_time(monkeypatch):
    seen: Dict[str, Any] = {}

    def sweep(hosts, ports, **options):
        seen.update(options, hosts=list(hosts), ports=tuple(ports), now=time.monotonic())
        return discovery.SweepResult(hosts_total=1, hosts_checked=1)

    monkeypatch.setattr(discovery, "tcp_sweep", sweep)
    monkeypatch.setattr(discovery, "ws_discover", lambda *_a, **_k: discovery.DiscoveryResult())
    service = make_service([8080, 554], settings={"overall_deadline_sec": 30.0, "device_deadline_sec": 8.0,
                                                  "sweep_hosts_per_sec": 50, "sweep_concurrency": 64})
    finished(service, service.start(ScanRequest(targets=["10.9.8.20"])).job_id)
    assert seen["hosts"] == ["10.9.8.20"] and seen["ports"] == (8080, 554)
    assert seen["hosts_per_sec"] == 50 and seen["concurrency"] == 64 and seen["attempts"] == 1
    assert seen["onlink_networks"] == ["10.9.8.0/24"] and isinstance(seen["cancel"], threading.Event)
    # 30 s in all, of which the last 10 s (device time + 2 s) stay free for identifying and reading.
    assert 19.0 < seen["deadline"] - seen["now"] <= 20.0


# ── work goes on while the sweep is still running ────────────────

def _slow_sweep(found_at_once, release, late=()):
    """A sweep that settles some hosts at once and is then busy with the other addresses until released."""
    def sweep(hosts, ports, *, on_found=None, on_progress=None, on_settled=None, **_rest):
        hosts = list(hosts)
        for ip in found_at_once:
            on_found(ip, 80)
            on_found(ip, 554)
            on_settled(ip)
        on_progress(len(found_at_once))
        release.wait(10)
        for ip in late:                                             # a port stayed silent: never reported as settled
            on_found(ip, 80)
        on_progress(len(hosts))
        return discovery.SweepResult(hosts_total=len(hosts), hosts_checked=len(hosts))
    return sweep


def test_recorders_are_read_while_the_sweep_is_still_on_its_way(monkeypatch):
    script = Script(monkeypatch, {RECORDER: BEHIND}, [])
    release = threading.Event()
    monkeypatch.setattr(discovery, "tcp_sweep", _slow_sweep([RECORDER], release, late=[ODD]))
    service = make_service()
    job = service.start(ScanRequest(targets=["10.9.8.0/26"]))
    try:
        assert fakes.wait_for(lambda: job.device(RECORDER) is not None and job.device(RECORDER).state == STATE_READ,
                              timeout=5.0), "the recorder was not read before the sweep ended"
        running = job.to_public()
        assert running["state"] == "running" and running["phase"] == "find"
        assert running["progress"]["hosts_swept"] == 1 and running["progress"]["devices_read"] == 1
        assert [channel["name"] for channel in running["devices"][0]["channels"]] == ["Gate 1", "Gate 2"]
        assert script.read == [RECORDER]
    finally:
        release.set()
    public = finished(service, job.job_id)
    assert public["state"] == "done"
    # Each device was identified once and read once, whichever round took it.
    assert script.identified == [RECORDER, ODD] and script.read == [RECORDER, ODD]
    assert public["progress"]["devices_to_read"] == 2 and public["progress"]["devices_read"] == 2
    assert public["progress"]["devices_identified"] == 2


def test_with_the_real_sweep_a_recorder_is_read_long_before_the_sweep_has_ended(monkeypatch):
    # The sweep covers 127.0.0.0/24 here: all of it is this machine, but more than the one
    # address the guard of this file lets through.
    monkeypatch.undo()
    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port], settings={"sweep_hosts_per_sec": 100})    # 254 hosts: 2.5 s
        started = time.monotonic()
        job = service.start(ScanRequest(targets=["127.0.0.0/24"]))
        assert fakes.wait_for(lambda: job.device(HOST) is not None and job.device(HOST).state == STATE_READ,
                              timeout=5.0)
        read_after = time.monotonic() - started
        while_running = job.to_public()
        public = finished(service, job.job_id)
    assert read_after < 1.5, read_after
    assert while_running["phase"] == "find" and while_running["progress"]["hosts_swept"] < 254
    assert len(while_running["devices"][0]["channels"]) == 5
    assert public["state"] == "done" and public["warnings"] == [] and public["elapsed_sec"] >= 2.0
    assert public["progress"] == {"hosts_total": 254, "hosts_swept": 254, "devices_found": 1,
                                  "devices_identified": 1, "devices_read": 1, "devices_to_read": 1}
    assert recorder.auth_failures == 0


def test_no_device_is_worked_on_before_the_discovery_call_is_over(monkeypatch):
    """Its answer adds the maker, the model and the ONVIF address; identifying earlier would miss them."""
    script = Script(monkeypatch, {RECORDER: BEHIND}, [])
    sweep_release, listening, heard = threading.Event(), threading.Event(), threading.Event()

    def discover(interfaces, *, on_found=None, **_rest):
        listening.set()
        heard.wait(10)
        return discovery.DiscoveryResult()

    monkeypatch.setattr(discovery, "tcp_sweep", _slow_sweep([RECORDER], sweep_release))
    monkeypatch.setattr(discovery, "ws_discover", discover)
    service = make_service()
    job = service.start(ScanRequest(targets=["10.9.8.0/26"]))
    try:
        assert listening.wait(5.0)
        assert fakes.wait_for(lambda: job.device(RECORDER) is not None)
        time.sleep(0.6)                                             # several looks of the scan thread
        assert script.identified == [] and job.to_public()["progress"]["devices_identified"] == 0
        heard.set()
        assert fakes.wait_for(lambda: script.read == [RECORDER], timeout=5.0)
        assert job.to_public()["phase"] == "find"                   # the sweep is still running
    finally:
        heard.set()
        sweep_release.set()
    assert finished(service, job.job_id)["state"] == "done"


def test_single_cameras_wait_for_the_end_of_the_sweep(monkeypatch):
    """Whether they are read depends on how many there are, and that is known only then."""
    script = Script(monkeypatch, {}, [ALONE])
    release = threading.Event()
    monkeypatch.setattr(discovery, "tcp_sweep", _slow_sweep([ALONE], release))
    service = make_service()
    job = service.start(ScanRequest(targets=["10.9.8.0/26"]))
    try:
        assert fakes.wait_for(lambda: script.identified == [ALONE], timeout=5.0)
        time.sleep(0.5)
        assert script.read == [] and job.to_public()["phase"] == "find"
    finally:
        release.set()
    finished(service, job.job_id)
    assert script.read == [ALONE]


# ── a probe of its own for a device that did not announce itself ─

MODEL_SCOPES = "onvif://www.onvif.org/hardware/CAM-TEST-2MP onvif://www.onvif.org/name/CAM-TEST-2MP"


class _Timed(fakes.FakeHikvisionRecorder):
    """A recorder that notes when it was first asked anything."""

    first_request_at: Optional[float] = None

    def answer(self, method, path, headers, body):
        if self.first_request_at is None:
            self.first_request_at = time.monotonic()
        return super().answer(method, path, headers, body)


class _TimedProbes(fakes.FakeDiscoveryResponder):
    """A discovery responder that notes when each probe reached it."""

    def _serve(self):
        self.probe_times: List[float] = []
        real_sendto = self._socket.sendto
        while not self._stop.is_set():
            try:
                data, sender = self._socket.recvfrom(65535)
            except OSError:
                if self._stop.is_set():
                    return
                continue
            self.probe_times.append(time.monotonic())
            self.probes.append(data)
            if len(self.probes) >= self.answer_from_probe:
                real_sendto(self.answer, sender)


def test_a_device_the_discovery_call_did_not_hear_is_asked_alone_and_then_read():
    """Found by the sweep only. Without its own probe it stays "unknown": it speaks neither maker's interface."""
    with fakes.FakeOnvif() as device, fakes.FakeDiscoveryResponder(device.device_service, MODEL_SCOPES) as responder:
        service = make_service([device.port], direct_port=responder.port)
        job = scan(service, read_cameras="all")
        assert len(responder.probes) == 1                           # asked once
    found = only_device(job)
    assert job["warnings"] == [] and found["found_by"] == [FOUND_BY_SWEEP, FOUND_BY_DISCOVERY]
    assert (found["kind"], found["model"], found["vendor"]) == ("camera", "OV-TEST-2MP", "onvif")
    assert found["state"] == "read" and len(found["channels"]) == 1 and device.auth_failures == 0


def test_the_directed_probes_can_be_switched_off():
    with fakes.FakeOnvif() as device, fakes.FakeDiscoveryResponder(device.device_service, MODEL_SCOPES) as responder:
        service = make_service([device.port], direct_port=responder.port, settings={"discovery_direct": False})
        job = scan(service, read_cameras="all")
        assert responder.probes == []
    found = only_device(job)
    assert found["found_by"] == [FOUND_BY_SWEEP] and found["vendor"] == "unknown" and found["state"] != "read"


def test_a_device_that_announced_itself_is_not_asked_again():
    with fakes.FakeOnvif() as device, \
            fakes.FakeDiscoveryResponder(device.device_service, MODEL_SCOPES) as to_all, \
            fakes.FakeDiscoveryResponder(device.device_service, MODEL_SCOPES) as alone:
        service = make_service([device.port], service_class=_LoopbackDiscovery,
                               discovery_group=(HOST, to_all.port), direct_port=alone.port)
        job = scan(service, read_cameras="all")
        assert to_all.probes and alone.probes == []
    assert only_device(job)["state"] == "read" and job["warnings"] == []


def test_a_device_is_identified_when_its_answer_has_come_and_not_before_its_time_when_it_stays_silent():
    slow = {"discovery_direct_wait_sec": 0.6}
    with _Timed() as recorder, _TimedProbes("http://127.0.0.1/onvif/device_service", MODEL_SCOPES,
                                            answer_from_probe=99) as silent:
        job = scan(make_service([recorder.port], direct_port=silent.port, settings=slow))
        assert only_device(job)["state"] == "read" and len(silent.probes) == 1
        assert recorder.first_request_at - silent.probe_times[0] >= 0.5     # it was given its time to answer
    patient = {"discovery_direct_wait_sec": 3.0}
    with _Timed() as recorder, _TimedProbes(f"http://{HOST}:1/onvif/device_service", MODEL_SCOPES) as answering:
        job = scan(make_service([recorder.port], direct_port=answering.port, settings=patient))
        device = only_device(job)
        assert device["state"] == "read" and FOUND_BY_DISCOVERY in device["found_by"]
        assert recorder.first_request_at - answering.probe_times[0] < 1.5   # at once, not after the 3 s


def test_recorders_are_still_read_early_when_they_first_wait_for_their_own_probe(monkeypatch):
    """The overlap is kept: a recorder that did not announce itself is asked, waits its moment, and is
    read while the sweep is still on its way."""
    monkeypatch.undo()                                              # the sweep covers 127.0.0.0/24 (see above)
    with fakes.FakeHikvisionRecorder() as recorder, \
            _TimedProbes("http://127.0.0.1/onvif/device_service", MODEL_SCOPES, answer_from_probe=99) as silent:
        service = make_service([recorder.port], direct_port=silent.port,
                               settings={"sweep_hosts_per_sec": 100, "discovery_direct_wait_sec": 0.3})
        started = time.monotonic()
        job = service.start(ScanRequest(targets=["127.0.0.0/24"]))
        assert fakes.wait_for(lambda: job.device(HOST) is not None and job.device(HOST).state == STATE_READ,
                              timeout=5.0)
        read_after = time.monotonic() - started
        while_running = job.to_public()
        public = finished(service, job.job_id)
        assert len(silent.probes) == 1                              # only the address with an open port was asked
    assert 0.3 <= read_after < 1.8, read_after
    assert while_running["phase"] == "find" and while_running["progress"]["hosts_swept"] < 254
    assert public["state"] == "done" and public["warnings"] == []


def test_only_devices_that_did_not_announce_themselves_are_asked_each_once(monkeypatch):
    script = Script(monkeypatch, {RECORDER: BEHIND}, [*BEHIND, ALONE], [ODD], answering=[ODD])
    service = make_service(settings={"read_concurrency": 1})
    job = finished(service, service.start(ScanRequest(targets=["10.9.8.0/26"])).job_id)
    devices = {device["ip"]: device for device in job["devices"]}
    assert sorted(script.asked) == sorted([RECORDER, ODD])          # the cameras had answered the call to all
    assert devices[ODD]["found_by"] == [FOUND_BY_SWEEP, FOUND_BY_DISCOVERY] and devices[ODD]["model"] == "CAM-TEST-4MP"
    assert devices[RECORDER]["found_by"] == [FOUND_BY_SWEEP]
    assert sorted(script.identified) == sorted(devices) and job["warnings"] == []


def test_no_probe_goes_out_before_the_discovery_call_is_over(monkeypatch):
    script = Script(monkeypatch, {RECORDER: BEHIND}, [])
    listening, heard = threading.Event(), threading.Event()

    def discover(interfaces, *, on_found=None, **_rest):
        listening.set()
        heard.wait(10)
        return discovery.DiscoveryResult()

    monkeypatch.setattr(discovery, "ws_discover", discover)
    service = make_service()
    job = service.start(ScanRequest(targets=["10.9.8.0/26"]))
    try:
        assert listening.wait(5.0) and fakes.wait_for(lambda: job.device(RECORDER) is not None)
        time.sleep(0.4)
        assert script.asked == [] and script.identified == []      # who announced itself is not known yet
    finally:
        heard.set()
    assert finished(service, job.job_id)["state"] == "done" and script.asked == [RECORDER]


def test_probe_bookkeeping_asks_only_targets_and_nobody_who_announced_itself():
    job = service_module.ScanJob("job", ScanRequest(), 30.0)
    probes = service_module._DirectProbes(job, {"10.9.8.20", "10.9.8.21", "10.9.8.22"}, wait_sec=0.1)
    for ip in ("10.9.8.20", "10.9.8.21", "10.9.8.22"):
        job.add_device(ip, FOUND_BY_SWEEP)
    job.device("10.9.8.21").add_found_by(FOUND_BY_DISCOVERY)
    for ip in ("10.9.8.20", "10.9.8.20", "10.9.8.21", "10.9.9.9"):  # the last is no target of this scan
        probes.add(ip)
    assert next(probes) is None                                     # the call to all is not over yet
    assert not probes.due("10.9.8.20") and probes.due("10.9.8.21") and probes.due("10.9.9.9")
    probes.start()
    assert next(probes) == "10.9.8.20" and next(probes) is None     # .21 announced itself, .9.9 is no target
    assert not probes.due("10.9.8.20")
    assert fakes.wait_for(lambda: probes.due("10.9.8.20"), timeout=1.0)     # its time to answer is over
    probes.add("10.9.8.22")
    assert next(probes) == "10.9.8.22" and not probes.due("10.9.8.22")
    job.device("10.9.8.22").add_found_by(FOUND_BY_DISCOVERY)        # its answer came
    assert probes.due("10.9.8.22")
    probes.no_more()
    with pytest.raises(StopIteration):
        next(probes)
    late = service_module._DirectProbes(job, {"10.9.8.20"}, wait_sec=3.0)
    late.add("10.9.8.20")
    late.start()
    assert next(late) == "10.9.8.20" and not late.due("10.9.8.20")
    late.end()                                                      # the probing thread is over: nobody waits
    assert late.due("10.9.8.20")
    # The probes end with the scan, also while the sweep could still bring more addresses.
    expired = service_module._DirectProbes(service_module.ScanJob("late", ScanRequest(), 0.0), {"10.9.8.20"}, 0.1)
    expired.add("10.9.8.20")
    expired.start()
    with pytest.raises(StopIteration):
        next(expired)                                               # the scan's time is used up
    late.add("10.9.8.20")
    assert next(late) is None                                       # open: more may come
    job.cancel()
    with pytest.raises(StopIteration):
        next(late)                                                  # the scan was cancelled


def test_a_fault_in_the_directed_probes_is_a_warning_and_holds_nothing_up(monkeypatch):
    def broken(hosts, **_options):
        raise RuntimeError(f"probes exploded near {PASSWORD}")

    monkeypatch.setattr(discovery, "ws_probe_hosts", broken)
    with fakes.FakeHikvisionRecorder() as recorder:
        started = time.monotonic()
        job = scan(make_service([recorder.port], settings={"discovery_direct_wait_sec": 3.0}))
        took = time.monotonic() - started
    assert job["state"] == "done" and only_device(job)["state"] == "read" and took < 3.0
    assert any("directed discovery probes failed" in warning for warning in job["warnings"])
    assert PASSWORD not in json.dumps(job)
    # Also while the sweep is still on its way: a device nobody will ever ask is not kept waiting.
    script = Script(monkeypatch, {RECORDER: BEHIND}, [])
    monkeypatch.setattr(discovery, "ws_probe_hosts", broken)
    release = threading.Event()
    monkeypatch.setattr(discovery, "tcp_sweep", _slow_sweep([RECORDER], release))
    service = make_service()
    job = service.start(ScanRequest(targets=["10.9.8.0/26"]))
    try:
        assert fakes.wait_for(lambda: script.read == [RECORDER], timeout=5.0)
        assert job.to_public()["phase"] == "find"
    finally:
        release.set()
    assert finished(service, job.job_id)["state"] == "done"


def test_a_sweep_that_fails_does_not_leave_the_directed_probes_waiting_for_more(monkeypatch):
    def broken_sweep(*_args, **_kwargs):
        raise RuntimeError("sweep exploded")

    monkeypatch.setattr(discovery, "tcp_sweep", broken_sweep)
    started = time.monotonic()
    job = scan(make_service([fakes.free_port()]))
    assert job["state"] == "done" and time.monotonic() - started < 3.0     # not the scan's whole time limit
    assert any("port sweep failed" in warning for warning in job["warnings"])


def test_a_fault_in_the_scan_thread_ends_the_sweep_and_the_directed_probes_too(monkeypatch):
    """Both stop only at a cancel or at their own time limit; after a fault nobody else would tell them."""
    Script(monkeypatch, {RECORDER: BEHIND}, [])
    told = []

    def sweep(hosts, ports, *, on_found=None, on_settled=None, cancel=None, **_rest):
        on_found(RECORDER, 80)
        on_settled(RECORDER)
        told.append(cancel.wait(8.0))                               # like the real sweep: until cancel or its time
        return discovery.SweepResult(hosts_total=1, hosts_checked=1)

    def broken(*_args, **_kwargs):
        raise RuntimeError("work exploded")

    monkeypatch.setattr(discovery, "tcp_sweep", sweep)
    service = make_service()
    monkeypatch.setattr(service, "_work_on", broken)
    job = service.start(ScanRequest(targets=["10.9.8.0/26"]))
    try:
        public = finished(service, job.job_id, timeout=5.0)
        assert public["state"] == "failed" and any("internal fault" in warning for warning in public["warnings"])
        assert fakes.wait_for(lambda: told == [True], timeout=2.0)          # told to stop, not left to its 8 s
        assert fakes.wait_for(lambda: not [thread for thread in threading.enumerate()
                                           if thread.name.startswith("camera-scan")], timeout=2.0)
        # The fault is not shown as a cancel anywhere.
        assert "cancelled" not in json.dumps(public)
    finally:
        job.cancel()


def test_errors_of_the_directed_probes_are_shown_as_warnings(monkeypatch):
    monkeypatch.setattr(discovery, "ws_probe_hosts",
                        lambda hosts, **_options: discovery.DiscoveryResult(errors=["could not ask 10.9.8.66"]))
    job = scan(make_service([fakes.free_port()]))
    assert job["state"] == "done" and "Directed discovery: could not ask 10.9.8.66" in job["warnings"]


def test_cancel_ends_a_scan_that_waits_for_an_answer_to_a_directed_probe():
    with fakes.FakeHikvisionRecorder() as recorder, \
            fakes.FakeDiscoveryResponder("http://127.0.0.1/onvif/device_service", MODEL_SCOPES,
                                         answer_from_probe=99) as silent:
        service = make_service([recorder.port], direct_port=silent.port, settings={"discovery_direct_wait_sec": 3.0})
        job = service.start(ScanRequest(targets=[HOST]))
        assert fakes.wait_for(lambda: len(silent.probes) == 1)
        started = time.monotonic()
        service.cancel(job.job_id)
        public = finished(service, job.job_id, timeout=5.0)
        assert time.monotonic() - started < 2.0                     # not the 3 s the device was given
    assert public["state"] == "cancelled" and recorder.requests == []      # never identified, never read
    assert "cancelled" in only_device(public)["message"]
    assert fakes.wait_for(lambda: not [thread for thread in threading.enumerate()
                                       if thread.name.startswith("camera-scan")], timeout=3.0)


def test_the_scan_deadline_ends_the_directed_probes_too():
    with fakes.FakeHikvisionRecorder() as recorder, \
            fakes.FakeDiscoveryResponder("http://127.0.0.1/onvif/device_service", MODEL_SCOPES,
                                         answer_from_probe=99) as silent:
        service = make_service([recorder.port], direct_port=silent.port, service_class=_ShortDeadline,
                               settings={"discovery_direct_wait_sec": 3.0})
        started = time.monotonic()
        job = scan(service)
        took = time.monotonic() - started
        assert len(silent.probes) == 1
        # Nothing of the scan is left when it has ended: the probing thread did not sit out its 3 s.
        assert fakes.wait_for(lambda: not [thread for thread in threading.enumerate()
                                           if thread.name.startswith("camera-scan")], timeout=1.0)
    assert job["state"] == "done" and took < 0.7 + 1.0
    device = only_device(job)
    assert device["state"] == "found" and "time limit" in device["message"]
    assert not any("did not end in time" in warning for warning in job["warnings"]), job["warnings"]


def test_with_reading_switched_off_a_device_is_still_asked_and_identified():
    with fakes.FakeOnvif() as device, fakes.FakeDiscoveryResponder(device.device_service, MODEL_SCOPES) as responder:
        service = make_service([device.port], direct_port=responder.port)
        job_id = service.start(ScanRequest(targets=[HOST]), read_devices=False).job_id
        job = finished(service, job_id)
        assert len(responder.probes) == 1
    found = only_device(job)
    assert found["found_by"] == [FOUND_BY_SWEEP, FOUND_BY_DISCOVERY] and found["vendor"] == "onvif"
    assert found["state"] == "found" and "switched off" in found["message"] and device.auth_successes == 0


# ── nothing leaves the service stuck ─────────────────────────────

def test_a_scan_whose_thread_cannot_be_started_does_not_block_the_service(monkeypatch):
    real_start = threading.Thread.start

    def no_thread_for_the_scan(self):
        if self.name == "camera-scan":
            raise RuntimeError("can't start new thread")
        return real_start(self)

    lines: List[str] = []
    service = make_service([fakes.free_port()], log=lines.append)
    monkeypatch.setattr(threading.Thread, "start", no_thread_for_the_scan)
    with pytest.raises(RuntimeError):
        service.start(ScanRequest(targets=[HOST]))
    assert service.running_job() is None                            # not "running" for ever
    (entry,) = service._entries.values()
    assert entry.job.state == "failed" and entry.done.is_set() and entry.ended is not None
    assert any("could not be started" in warning for warning in entry.job.warnings)
    monkeypatch.setattr(threading.Thread, "start", real_start)
    assert scan(service)["state"] == "done"                         # the next scan runs


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")     # that fault is the test
def test_a_fault_that_is_not_an_ordinary_error_still_ends_the_job(monkeypatch):
    service = make_service([fakes.free_port()])

    def leaves_the_thread(*_args, **_kwargs):
        raise SystemExit("the thread is told to end")

    monkeypatch.setattr(service, "_phases", leaves_the_thread)
    job = service.start(ScanRequest(targets=[HOST]))
    assert service.wait(job.job_id, 5.0), "the job was never ended"
    assert job.state == "failed" and service.running_job() is None
    monkeypatch.undo()
    install_local_only_guard(monkeypatch)
    assert scan(service)["state"] == "done"


# ── a login only for devices that show video ─────────────────────

def test_a_box_that_only_asks_for_a_login_on_its_web_page_is_never_offered_the_camera_login():
    with fakes.FakeBasicDevice() as box:                            # "a managed switch": Basic on every page
        job = scan(make_service([box.port]))
        device = only_device(job)
        assert (device["vendor"], device["kind"], device["state"]) == ("unknown", "unknown", "unsupported")
        assert device["login_label"] is None
        assert box.auth_failures == 0 and box.auth_successes == 0
        assert all(not carried_login for _method, _path, carried_login in box.requests)
    assert PASSWORD not in json.dumps(job)


# ── a device that drips its answer ───────────────────────────────

def test_a_dripping_device_ends_as_timeout_and_leaves_no_thread_behind():
    with fakes.DrippingHost("head") as host:
        service = make_service([host.port], settings={"device_deadline_sec": 2.0, "http_read_timeout_sec": 2.0,
                                                      "overall_deadline_sec": 8.0})
        started = time.monotonic()
        job = scan(service)
        took = time.monotonic() - started
        device = only_device(job)
        assert job["state"] == "done" and device["state"] == "timeout" and took < 5.0, (device, took)
        assert job["warnings"] == []                                # no worker had to be given up
        # The worker ended with its device's time: nothing of the scan is left, and the device was let go.
        assert fakes.wait_for(lambda: not [thread.name for thread in threading.enumerate()
                                           if thread.name.startswith("camera-scan")], timeout=3.0)
        assert fakes.wait_for(lambda: host.dripping == 0)


# ── a worker that comes back late ────────────────────────────────

def test_a_reader_that_comes_back_after_the_scan_was_cancelled_changes_nothing(monkeypatch):
    script = Script(monkeypatch, {RECORDER: BEHIND}, [])
    entered, release = threading.Event(), threading.Event()

    def slow_read(device, http, ctx):
        entered.set()
        release.wait(10)                                            # inside the device's answer
        script.read_device(device, http, ctx)

    monkeypatch.setattr(vendors, "read_device", slow_read)
    known = [{"name": "Gate", "host": RECORDER, "port": 554, "path": "/Streaming/Channels/101",
              "login_label": STORED_LABEL}]
    service = make_service(known=known)
    job = service.start(ScanRequest(targets=[RECORDER]))
    try:
        assert entered.wait(5.0)
        service.cancel(job.job_id)
        public = finished(service, job.job_id, timeout=5.0)
    finally:
        release.set()
    assert fakes.wait_for(lambda: script.read == [RECORDER])        # the reader did come back
    time.sleep(0.2)
    device = only_device(job.to_public())
    assert public["state"] == "cancelled" and device == only_device(public)
    assert device["state"] == "found" and device["channels"] == [] and "cancelled" in device["message"]
    assert job.to_public()["progress"]["devices_read"] == 0


# ── suggested names the system will take ─────────────────────────

def test_suggested_names_never_share_the_key_of_the_surrounding_system():
    slug = lambda name: "".join(char if char in "abcdefghijklmnopqrstuvwxyz0123456789_" else "_"
                                for char in name.strip().lower()) or "cam"
    channels = [(1, "Gate 1", "10.9.8.11", True), (2, "Gate-1", "10.9.8.12", True),
                (3, "Склад", "10.9.8.13", True), (4, "Дверь", "10.9.8.14", True)]
    known = [{"name": "gate_1", "host": "10.9.7.7", "port": 554, "path": "/x", "login_label": None}]
    with fakes.FakeHikvisionRecorder(channels=channels) as recorder:
        job = scan(make_service([recorder.port], known=known, name_key=slug))
    suggested = [channel["suggested_name"] for channel in only_device(job)["channels"]]
    assert len({slug(name) for name in [*suggested, "gate_1"]}) == 5, suggested


# ── the command line ─────────────────────────────────────────────

def run_cli(service: ScanService, argv: List[str], environ: Dict[str, str]):
    args = cli.build_parser().parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    code = cli.run(service, cli.request_from(args, environ), read_devices=not args.no_read, as_json=args.json,
                   out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_prints_the_public_job_and_takes_the_login_from_the_environment(capsys):
    log = io.StringIO()
    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port], logins=[], log=lambda line: log.write(line + "\n"))
        environ = {cli.USERNAME_VARIABLE: USERNAME, cli.PASSWORD_VARIABLE: PASSWORD}
        code, out, err = run_cli(service, ["--targets", HOST, "--login-env", "--json"], environ)
        table_code, table, _ = run_cli(service, ["--targets", HOST, "--login-env"], environ)
        bare_code, bare, _ = run_cli(service, ["--targets", HOST, "--no-read"], {})
    job = json.loads(out)                                           # stdout holds the job and nothing else
    assert code == cli.EXIT_OK and job["state"] == "done"
    assert only_device(job)["state"] == "read" and only_device(job)["login_label"] == TYPED_LOGIN_LABEL
    assert table_code == cli.EXIT_OK and "Gate 1" in table and "-> Gate_1_2" in table and "offline" in table
    assert bare_code == cli.EXIT_OK and "found" in bare and recorder.auth_failures == 0
    printed = capsys.readouterr()
    for text in (out, err, table, bare, log.getvalue(), printed.out, printed.err):
        assert PASSWORD not in text


def test_cli_refuses_a_missing_login_and_bad_targets(capsys):
    args = cli.build_parser().parse_args(["--targets", HOST, "--login-env"])
    with pytest.raises(ValueError) as missing:
        cli.request_from(args, {cli.USERNAME_VARIABLE: USERNAME})
    assert cli.PASSWORD_VARIABLE in str(missing.value)
    code, out, err = run_cli(make_service(), ["--targets", "nonsense"], {})
    assert code == cli.EXIT_USAGE and out == "" and "not an address" in err
    assert cli.main(["--targets", HOST, "--login-env"], environ={}) == cli.EXIT_USAGE
    assert cli.main(["--targets", HOST, "--settings", "/no/such/file.json"], environ={}) == cli.EXIT_USAGE
    assert PASSWORD not in capsys.readouterr().err


def test_cli_settings_file_and_timeout(tmp_path):
    path = tmp_path / "scanner.json"
    path.write_text(json.dumps({"overall_deadline_sec": 20, "sweep_attempts": 1}))
    assert cli.read_settings(str(path), None) == {"overall_deadline_sec": 20, "sweep_attempts": 1}
    assert cli.read_settings(str(path), 12.5)["overall_deadline_sec"] == 12.5
    assert cli.read_settings(None, None) == {}
    path.write_text("[1, 2]")
    with pytest.raises(ValueError):
        cli.read_settings(str(path), None)


def test_service_module_imports_nothing_from_the_rest_of_the_backend():
    import ast
    import pathlib

    package = pathlib.Path(service_module.__file__).parent
    for name in ("service.py", "api.py", "__main__.py", "__init__.py"):
        tree = ast.parse((package / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            for module in modules:
                assert not module.startswith("backend") or module.startswith("backend.scanner"), (name, module)


def test_importing_the_scanner_loads_nothing_of_the_application_beyond_the_package_root():
    """The scanner's files import nothing of the backend. Python still imports the parent package
    `backend` first; this pins what that brings along, so that nobody is surprised by more
    (the web framework, the camera pipeline, the application itself) when the command line is used."""
    code = ("import sys, json\n"
            "import backend.scanner\n"
            "import backend.scanner.__main__\n"
            "print(json.dumps(sorted(name for name in sys.modules if name == 'backend' or "
            "name.startswith('backend.') or name in ('fastapi', 'starlette', 'cv2', 'torch'))))\n")
    root = pathlib.Path(service_module.__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    loaded = set(json.loads(done.stdout.strip().splitlines()[-1]))
    outside = {name for name in loaded if not name.startswith("backend.scanner")}
    assert outside == {"backend", "backend.core", "backend.core.config", "backend.core.env",
                       "backend.core.error_tracker"}, sorted(outside)
    described = (pathlib.Path(service_module.__file__).parent / "__main__.py").read_text(encoding="utf-8")
    assert "backend/__init__.py" in described                       # the command's own text says so
