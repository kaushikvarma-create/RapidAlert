"""Scanner core: settings, networks and targets, discovery, the per-device client and the vendor readers.

No real network: every device is a fake on 127.0.0.1 (tests/scanner_fakes.py).
"""
import errno
import json
import pathlib
import re
import select
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from backend.scanner import discovery, naming, netinfo, settings
from backend.scanner.http import (
    DeadlineExceeded,
    DeviceHttp,
    DeviceTimeout,
    HttpError,
    LoginNeeded,
    LoginRejected,
    LoginUnconfirmed,
    ScanCancelled,
    Unsupported,
    parse_challenge,
)
from backend.scanner import http as scanner_http
from backend.scanner.models import (
    Channel,
    Device,
    Login,
    ScanContext,
    ScanJob,
    ScanRequest,
    fold_behind_recorders,
    make_channel,
    port_role,
)
from backend.scanner.vendors import (
    apply_announcement,
    dahua,
    guess_kind,
    guess_vendor,
    hikvision,
    identify_device,
    onvif,
    read_device,
    rtsp,
)
from backend.scanner.xmlutil import deep_text, every, parse_xml
from tests import scanner_fakes as fakes
from tests.scanner_fakes import HOST, PASSWORD, USERNAME, WRONG_PASSWORD

SETTINGS = settings.load({})
CTX = ScanContext(SETTINGS)
GOOD = Login("stored login 1", USERNAME, PASSWORD)
BAD = Login("typed login", USERNAME, WRONG_PASSWORD)


def client(port, login=GOOD, seconds=5.0, **extra):
    return DeviceHttp(HOST, http_port=port, login=login, deadline=time.monotonic() + seconds, **extra)


def read(device, login=GOOD):
    """Read the device the way a scan does; returns the client so its counters can be checked."""
    http = DeviceHttp.for_device(device, login=login, settings=SETTINGS)
    with http:
        read_device(device, http, CTX)
    return http


def identify(device):
    http = DeviceHttp.for_device(device, login=None, settings=SETTINGS)
    with http:
        identify_device(device, http, CTX)
    return http


# ── settings ─────────────────────────────────────────────────────

def test_settings_defaults_are_the_brief_numbers():
    s = settings.load(None)
    assert (s.overall_deadline_sec, s.device_deadline_sec) == (30.0, 8.0)
    assert s.sweep_ports == (554, 80, 443)
    assert (s.sweep_timeout_sec, s.sweep_attempts, s.sweep_concurrency) == (0.4, 2, 256)
    assert (s.read_cameras, s.auto_read_camera_limit, s.max_addresses) == ("auto", 40, 4096)
    assert (s.discovery_direct, s.discovery_direct_per_sec, s.discovery_direct_wait_sec) == (True, 100, 0.5)
    assert set(s.to_dict()) == set(settings.DEFAULTS)


def test_directed_probe_settings_are_clamped_and_the_switch_takes_only_true_or_false():
    low = settings.load({"discovery_direct_per_sec": 1, "discovery_direct_wait_sec": 0, "discovery_direct": False})
    assert (low.discovery_direct, low.discovery_direct_per_sec, low.discovery_direct_wait_sec) == (False, 10, 0.1)
    high = settings.load({"discovery_direct_per_sec": 10 ** 6, "discovery_direct_wait_sec": 99, "discovery_direct": 0})
    assert (high.discovery_direct, high.discovery_direct_per_sec, high.discovery_direct_wait_sec) == (True, 400, 3.0)
    assert settings.load({"discovery_direct": "no"}).discovery_direct is True      # a word is not a switch
    shipped = pathlib.Path(__file__).resolve().parents[1] / "config" / "scanner.json"
    assert settings.load(json.loads(shipped.read_text(encoding="utf-8"))) == settings.load(None)


def test_settings_are_clamped_and_wrong_kinds_fall_back():
    s = settings.load({
        "overall_deadline_sec": 0, "device_deadline_sec": 9999, "sweep_concurrency": 10 ** 9,
        "sweep_timeout_sec": -1, "sweep_attempts": 99, "max_addresses": 10 ** 6, "sweep_hosts_per_sec": 0,
        "http_read_timeout_sec": "soon", "read_concurrency": True, "discovery_listen_sec": float("nan"),
        "read_cameras": "everything", "auto_read_camera_limit": -5,
        "sweep_ports": [80, "x", 70000, 80, 0, 8000.0, 554.5],
        "not_a_setting": 1,
    })
    assert s.overall_deadline_sec == 5.0
    assert s.device_deadline_sec == 5.0            # never more than the whole scan has
    assert s.sweep_concurrency == 512
    assert s.sweep_timeout_sec == 0.1
    assert s.sweep_attempts == 4
    assert s.max_addresses == 4096                 # the ceiling cannot be raised from a file
    assert s.sweep_hosts_per_sec == 10
    assert s.http_read_timeout_sec == settings.DEFAULTS["http_read_timeout_sec"]
    assert s.read_concurrency == settings.DEFAULTS["read_concurrency"]
    assert s.discovery_listen_sec == settings.DEFAULTS["discovery_listen_sec"]
    assert s.read_cameras == "auto"
    assert s.auto_read_camera_limit == 0
    assert s.sweep_ports == (80, 8000)
    assert not hasattr(s, "not_a_setting")


def test_settings_accept_valid_values_and_ignore_a_non_dict():
    s = settings.load({"overall_deadline_sec": 45, "read_cameras": "ALL", "sweep_ports": [8554]})
    assert (s.overall_deadline_sec, s.read_cameras, s.sweep_ports) == (45.0, "all", (8554,))
    assert settings.load("nonsense") == settings.load({})
    assert settings.load({"sweep_ports": []}).sweep_ports == (554, 80, 443)


# ── networks from `ip -j` text ───────────────────────────────────

ADDR_JSON = json.dumps([
    {"ifname": "lo", "flags": ["LOOPBACK", "UP", "LOWER_UP"], "operstate": "UNKNOWN",
     "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]},
    {"ifname": "eth0", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.9.1.74", "prefixlen": 24, "broadcast": "10.9.1.255"}]},
    {"ifname": "eth1", "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"], "operstate": "DOWN",
     "addr_info": [{"family": "inet", "local": "10.30.0.2", "prefixlen": 24}]},
    {"ifname": "wlan0", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.77.0.1", "prefixlen": 24}]},
    {"ifname": "docker0", "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"], "operstate": "DOWN",
     "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16}]},
    {"ifname": "br-1a2b3c", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "172.18.0.1", "prefixlen": 16}]},
    {"ifname": "veth9f", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "172.19.0.1", "prefixlen": 16}]},
    {"ifname": "l4tbr0", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.55.0.1", "prefixlen": 24}]},
])
ROUTE_JSON = json.dumps([
    {"dst": "default", "gateway": "10.9.1.1", "dev": "eth0", "protocol": "dhcp", "flags": []},
    {"dst": "10.9.0.0/21", "dev": "eth0", "scope": "link", "flags": []},
    {"dst": "10.9.1.0/24", "dev": "eth0", "protocol": "kernel", "scope": "link", "prefsrc": "10.9.1.74", "flags": []},
    {"dst": "10.88.0.0/24", "gateway": "10.9.1.1", "dev": "eth0", "flags": []},
    {"dst": "169.254.0.0/16", "dev": "eth0", "scope": "link", "flags": []},
    {"dst": "10.77.0.0/24", "dev": "wlan0", "protocol": "kernel", "scope": "link", "flags": []},
    {"dst": "172.17.0.0/16", "dev": "docker0", "protocol": "kernel", "scope": "link", "flags": ["linkdown"]},
    {"dst": "10.60.0.0/24", "dev": "eth0", "scope": "link", "flags": ["linkdown"]},
])


def test_interfaces_skip_loopback_containers_bridges_hotspot_and_down_links():
    found = netinfo.parse_interfaces(ADDR_JSON, hotspot_interface="wlan0")
    assert found == [netinfo.Interface(name="eth0", address="10.9.1.74", cidr="10.9.1.0/24")]
    # Without being told which interface is the hotspot, it is an ordinary interface.
    assert [item.name for item in netinfo.parse_interfaces(ADDR_JSON)] == ["eth0", "wlan0"]


def test_candidate_networks_come_from_interfaces_onlink_routes_and_cameras():
    networks = netinfo.candidate_networks(ADDR_JSON, ROUTE_JSON, camera_hosts=["10.9.2.5", "10.20.30.7", "cam.local"],
                                          hotspot_interface="wlan0")
    assert [(n.cidr, n.interface, n.source, n.addresses) for n in networks] == [
        ("10.9.1.0/24", "eth0", "interface", 254),
        ("10.9.0.0/21", "eth0", "route", 2046),
        ("10.20.30.0/24", None, "cameras", 254),       # 10.9.2.5 is already inside the /21
    ]
    assert all(n.selected for n in networks)
    assert networks[0].to_public() == {"cidr": "10.9.1.0/24", "interface": "eth0", "source": "interface",
                                       "addresses": 254, "selected": True}


def test_candidate_networks_do_not_preselect_more_than_the_limit():
    addr = json.dumps([{"ifname": "eth0", "flags": ["UP", "LOWER_UP"], "operstate": "UP",
                        "addr_info": [{"family": "inet", "local": "10.9.1.74", "prefixlen": 16}]}])
    networks = netinfo.candidate_networks(addr, "[]", camera_hosts=["10.20.30.7"])
    assert [(n.cidr, n.addresses, n.selected) for n in networks] == [
        ("10.9.0.0/16", 65534, False), ("10.20.30.0/24", 254, True)]


def test_netinfo_survives_unusable_text():
    assert netinfo.parse_interfaces("") == []
    assert netinfo.parse_interfaces("not json") == []
    assert netinfo.candidate_networks("{}", "[1, 2]") == []
    assert netinfo.own_addresses(ADDR_JSON)[:2] == ["127.0.0.1", "10.9.1.74"]


# ── targets ──────────────────────────────────────────────────────

def test_a_single_address_scans_only_that_address():
    assert netinfo.expand_targets(["10.9.8.20"]) == ["10.9.8.20"]


def test_targets_accept_networks_of_any_prefix_lists_ranges_and_free_text():
    assert netinfo.expand_targets(["10.9.8.0/30"]) == ["10.9.8.1", "10.9.8.2"]
    assert netinfo.expand_targets(["10.9.8.4/31"]) == ["10.9.8.4", "10.9.8.5"]
    assert netinfo.expand_targets(["10.9.8.74/29"])[0] == "10.9.8.73"            # host bits are tolerated
    assert len(netinfo.expand_targets(["10.9.8.0/24"])) == 254
    assert len(netinfo.expand_targets(["10.9.8"])) == 254
    assert netinfo.expand_targets(["10.9.8.9, 10.9.8.10 10.9.8.9"]) == ["10.9.8.9", "10.9.8.10"]   # by number
    assert netinfo.expand_targets(["10.9.8.250 - 10.9.9.1"]) == ["10.9.8.250", "10.9.8.251", "10.9.8.252",
                                                                "10.9.8.253", "10.9.8.254", "10.9.8.255",
                                                                "10.9.9.0", "10.9.9.1"]
    assert netinfo.expand_targets(["10.9.8.10-12"]) == ["10.9.8.10", "10.9.8.11", "10.9.8.12"]
    assert netinfo.expand_targets(["10.9.8.0/30", "10.9.8.2"], exclude=["10.9.8.1"]) == ["10.9.8.2"]
    assert netinfo.expand_targets([]) == []


def test_targets_refuse_more_than_4096_addresses_with_a_clear_message():
    assert len(netinfo.expand_targets(["10.9.0.0/20"])) == 4094
    for too_many in (["10.9.0.0/19"], ["10.0.0.0/8"], ["10.9.0.0/20", "10.10.0.0/24"],
                     ["10.9.0.0-10.9.20.0"]):
        with pytest.raises(netinfo.TargetError) as refused:
            netinfo.expand_targets(too_many)
        assert "4096" in str(refused.value)
    # Overlapping targets are counted once.
    assert len(netinfo.expand_targets(["10.9.0.0/20", "10.9.1.0/24", "10.9.0.0/21"])) == 4094
    with pytest.raises(netinfo.TargetError):
        netinfo.expand_targets(["10.9.8.0/24"], limit=100)


@pytest.mark.parametrize("bad", ["camera", "10.9.8.300", "10.9.8.0/33", "fe80::1", "10.9.8.9-10.9.8.1", "1.2.3.4/x"])
def test_targets_refuse_what_is_not_an_ipv4_address_or_network(bad):
    with pytest.raises(netinfo.TargetError):
        netinfo.expand_targets([bad])


def test_a_target_that_is_not_text_is_refused():
    with pytest.raises(netinfo.TargetError):
        netinfo.expand_targets([42])


# ── names ────────────────────────────────────────────────────────

@pytest.mark.parametrize("display, expected", [
    ("Gate 1", "Gate_1"),
    ("  Gate   1  ", "Gate_1"),
    ("Dock & Yard", "Dock_Yard"),
    ("Склад №2", "Склад_2"),
    ("倉庫 2", "倉庫_2"),
    ("Gate-1_north", "Gate-1_north"),
    ("a/b:c", "abc"),
    ("", "Camera"), (None, "Camera"), ("///", "Camera"), ("_-_", "Camera"),
])
def test_config_name(display, expected):
    assert naming.config_name(display) == expected


def test_config_name_is_never_longer_than_the_limit():
    assert len(naming.config_name("x" * 200)) == naming.MAX_NAME_LENGTH


@pytest.mark.parametrize("name", ["Camera 01", "IPCamera 01", "IPdome", "IP DOME", "Channel 1", "CH3", "CAM 3",
                                  "IP CAMERA", "ipc", "", "   ", None, "Embedded Net DVR", "Network Video Recorder"])
def test_factory_names_are_detected(name):
    assert naming.is_default_name(name)


@pytest.mark.parametrize("name", ["Gate 1", "Camera Gate", "Channel North", "Склад №2", "Cam at dock"])
def test_real_names_are_not_taken_for_defaults(name):
    assert not naming.is_default_name(name)


def test_a_name_that_is_only_the_model_is_a_default():
    assert naming.is_default_name("CAM-TEST-4MP", "CAM-TEST-4MP")
    assert naming.is_default_name("cam test 4mp", "CAM-TEST-4MP")
    assert not naming.is_default_name("CAM-TEST-4MP", "OTHER-MODEL")
    assert naming.name_source("CAM-TEST-4MP", "CAM-TEST-4MP") == "default"
    assert naming.name_source("Gate 1", "CAM-TEST-4MP") == "device"
    assert naming.name_source("", "X") == "default"
    assert naming.name_source(None, "X") == "none"


def test_unique_name_counts_up_and_ignores_case():
    assert naming.unique_name("Gate_1", []) == "Gate_1"
    assert naming.unique_name("Gate_1", ["gate_1"]) == "Gate_1_2"
    assert naming.unique_name("Gate_1", ["Gate_1", "GATE_1_2"]) == "Gate_1_3"
    long_name = naming.unique_name("x" * 64, ["x" * 64])
    assert long_name.endswith("_2") and len(long_name) == naming.MAX_NAME_LENGTH


def _named_recorder(name="Main Recorder", model="NVR-TEST-64"):
    recorder = Device(ip="10.9.8.5", kind="recorder", model=model)
    recorder.set_name(name)
    recorder.channels = [make_channel(1, "Gate 1"), make_channel(2, "Camera 01"), make_channel(3, "Gate 1"),
                         make_channel(4, ""), make_channel(12, None)]
    return recorder


def test_suggested_names_are_unique_and_nameless_channels_are_named_after_the_recorder():
    recorder = _named_recorder()
    naming.suggest_names([recorder], existing_names=["GATE_1"])
    assert [c.suggested_name for c in recorder.channels] == [
        "Gate_1_2", "Main_Recorder_CH02", "Gate_1_3", "Main_Recorder_CH04", "Main_Recorder_CH12"]
    assert [c.name_source for c in recorder.channels] == ["device", "default", "device", "default", "none"]


def test_a_recorder_without_a_real_name_lends_its_model_to_nameless_channels():
    recorder = _named_recorder(name="Network Video Recorder")
    naming.suggest_names([recorder], existing_names=[])
    assert recorder.channels[1].suggested_name == "NVR-TEST-64_CH02"


def _unnamed_recorder(ip, model="NVR-TEST-64", name="Network Video Recorder"):
    recorder = Device(ip=ip, kind="recorder", model=model)
    recorder.set_name(name)
    recorder.channels = [make_channel(1, "Gate 1"), make_channel(47, "Camera 01"), make_channel(48, "")]
    return recorder


def test_several_recorders_of_one_model_put_their_address_number_into_nameless_channels():
    first, second = _unnamed_recorder("10.9.8.31"), _unnamed_recorder("10.9.8.32")
    other_model = _unnamed_recorder("10.9.8.33", model="XVR-TEST-04")
    named = _unnamed_recorder("10.9.8.34", name="Yard Recorder")
    naming.suggest_names([first, second, other_model, named], existing_names=[])
    # The name tells which recorder; before, the second one's channels were "NVR-TEST-64_CH47_2".
    assert [c.suggested_name for c in first.channels] == ["Gate_1", "NVR-TEST-64_31_CH47", "NVR-TEST-64_31_CH48"]
    assert [c.suggested_name for c in second.channels] == ["Gate_1_2", "NVR-TEST-64_32_CH47", "NVR-TEST-64_32_CH48"]
    # A recorder that is alone with its model, or has a name of its own, is named as before.
    assert [c.suggested_name for c in other_model.channels][1:] == ["XVR-TEST-04_CH47", "XVR-TEST-04_CH48"]
    assert [c.suggested_name for c in named.channels][1:] == ["Yard_Recorder_CH47", "Yard_Recorder_CH48"]
    # Names read from the device are untouched by the address number.
    assert [recorder.channels[0].suggested_name for recorder in (first, second, other_model, named)] == [
        "Gate_1", "Gate_1_2", "Gate_1_3", "Gate_1_4"]


def test_recorders_with_the_same_address_number_are_told_apart_by_two_numbers_and_stay_unique():
    # Two networks, the same last number: "_31_" would not say which recorder, so the last two numbers do.
    first, second = _unnamed_recorder("10.9.8.31"), _unnamed_recorder("10.9.7.31")
    naming.suggest_names([first, second], existing_names=["nvr-test-64_8_31_ch48"])
    assert [c.suggested_name for c in first.channels][1:] == ["NVR-TEST-64_8_31_CH47", "NVR-TEST-64_8_31_CH48_2"]
    assert [c.suggested_name for c in second.channels][1:] == ["NVR-TEST-64_7_31_CH47", "NVR-TEST-64_7_31_CH48"]
    # Even the last two numbers alike: the names are still unique.
    first, second = _unnamed_recorder("10.9.8.31"), _unnamed_recorder("10.7.8.31")
    naming.suggest_names([first, second], existing_names=[])
    assert [c.suggested_name for c in first.channels][1:] == ["NVR-TEST-64_8_31_CH47", "NVR-TEST-64_8_31_CH48"]
    assert [c.suggested_name for c in second.channels][1:] == ["NVR-TEST-64_8_31_CH47_2", "NVR-TEST-64_8_31_CH48_2"]
    # One recorder of the model in the job: no address number, as before.
    alone = _unnamed_recorder("10.9.8.31")
    naming.suggest_names([alone], existing_names=[])
    assert [c.suggested_name for c in alone.channels][1:] == ["NVR-TEST-64_CH47", "NVR-TEST-64_CH48"]


def test_a_long_recorder_name_is_cut_and_never_the_address_number_or_the_channel_number():
    long_name = "Warehouse North Building Second Floor Recorder Room Unit"      # 56 characters, on both recorders
    first, second = _unnamed_recorder("10.9.8.131", name=long_name), _unnamed_recorder("10.9.8.132", name=long_name)
    naming.suggest_names([first, second], existing_names=[])
    names = [c.suggested_name for recorder in (first, second) for c in recorder.channels[1:]]
    assert [name[-9:] for name in names] == ["_131_CH47", "_131_CH48", "_132_CH47", "_132_CH48"]
    assert all(name.startswith("Warehouse_North_") and len(name) <= naming.MAX_NAME_LENGTH for name in names)
    assert naming.fallback_name("x" * 200, 7) == "x" * 59 + "_CH07"
    assert naming.fallback_name("Yard-" + "_" * 80, 7, "31") == "Yard_31_CH07"     # no "__" where the name was cut


def test_suggestions_skip_configured_channels_and_cameras_behind_a_recorder():
    recorder = _named_recorder()
    recorder.channels[0].configured_as = "FrontGate"
    camera = Device(ip="10.9.8.11", kind="camera", behind_recorder={"ip": "10.9.8.5", "channel": 1, "name": "Gate 1"})
    camera.channels = [make_channel(1, "Gate 1")]
    naming.suggest_names([recorder, camera], existing_names=["FrontGate"])
    assert recorder.channels[0].suggested_name == "FrontGate"
    assert recorder.channels[2].suggested_name == "Gate_1"        # the name is free: channel 1 goes by another
    assert camera.channels[0].suggested_name == ""


# ── same stream or not ───────────────────────────────────────────

@pytest.mark.parametrize("other", [
    ("10.9.8.5", 554, "/Streaming/Channels/101"),
    ("10.9.8.5", None, "Streaming/Channels/101"),
    ("10.9.8.5", "554", "/Streaming/Channels/1%301"),             # %30 is the digit 0
    ("10.9.8.5", 554, "/Streaming%2FChannels%2F101/"),
    ("10.9.8.5", 554, "/streaming/channels/101"),
])
def test_same_stream_whatever_the_percent_encoding(other):
    assert naming.same_stream(("10.9.8.5", 554, "/Streaming/Channels/101"), other)


@pytest.mark.parametrize("other", [
    ("10.9.8.6", 554, "/Streaming/Channels/101"),
    ("10.9.8.5", 8554, "/Streaming/Channels/101"),
    ("10.9.8.5", 554, "/Streaming/Channels/102"),
    ("10.9.8.5", 554, "/Streaming/Channels/1011"),
])
def test_different_streams_are_not_matched(other):
    assert not naming.same_stream(("10.9.8.5", 554, "/Streaming/Channels/101"), other)


def test_query_order_and_login_fields_do_not_matter_for_matching():
    first = ("10.9.8.7", 554, "/cam/realmonitor?channel=2&subtype=0")
    assert naming.same_stream(first, ("10.9.8.7", 554, "/cam/realmonitor?subtype=0&channel=2"))
    assert naming.same_stream(first, ("10.9.8.7", 554, "/cam/realmonitor?channel=2&subtype=0&user=a&password=b"))
    assert not naming.same_stream(first, ("10.9.8.7", 554, "/cam/realmonitor?channel=3&subtype=0"))


def test_configured_as_is_matched_on_address_port_and_path_not_on_name():
    recorder = Device(ip="10.9.8.5", kind="recorder", rtsp_port=554)
    recorder.channels = [make_channel(1, "Gate 1", stream_path="/Streaming/Channels/101"),
                         make_channel(2, "Yard", stream_path="/Streaming/Channels/201")]
    other = Device(ip="10.9.8.6", kind="recorder")                # no video port seen: the usual one is assumed
    other.channels = [make_channel(1, "Gate 1", stream_path="/Streaming/Channels/101")]
    known = [
        {"name": "Renamed_By_Operator", "host": "10.9.8.5", "port": 554, "path": "/Streaming/Channels/1%301",
         "login_label": "stored login 1"},
        {"name": "Yard", "host": "10.9.8.5", "port": 8554, "path": "/Streaming/Channels/201"},   # another port
        {"name": "Elsewhere", "host": "10.9.8.6", "port": None, "path": "/streaming/channels/101"},
        {"name": "", "host": "10.9.8.5", "path": "/Streaming/Channels/201"},                      # unusable entry
    ]
    assert naming.mark_configured([recorder, other], known) == 2
    assert [c.configured_as for c in recorder.channels] == ["Renamed_By_Operator", None]
    assert other.channels[0].configured_as == "Elsewhere"


# ── XML ──────────────────────────────────────────────────────────

def test_xml_is_read_whatever_default_namespace_the_device_uses():
    for namespace in ("http://www.isapi.org/ver20/XMLSchema", "http://www.hikvision.com/ver20/XMLSchema",
                      "http://www.std-cgi.com/ver20/XMLSchema"):
        root = parse_xml(f'<?xml version="1.0" encoding="UTF-8"?><DeviceInfo version="2.0" xmlns="{namespace}">'
                         "<deviceName> Gate &amp; Yard </deviceName><model>M1</model></DeviceInfo>".encode())
        assert root.tag == "DeviceInfo"
        assert deep_text(root, "deviceName") == "Gate & Yard"
    prefixed = parse_xml(b'<a:List xmlns:a="urn:x" xmlns:b="urn:y"><b:Item b:id="1">x</b:Item><b:Item>y</b:Item></a:List>')
    assert [item.text for item in every(prefixed, "Item")] == ["x", "y"]
    assert next(every(prefixed, "Item")).get("id") == "1"


def test_xml_honours_the_declared_encoding():
    data = '<?xml version="1.0" encoding="ISO-8859-1"?><n>Café</n>'.encode("iso-8859-1")
    assert parse_xml(data).text == "Café"


def test_unusable_xml_is_none_and_document_types_are_refused():
    assert parse_xml(b"") is None
    assert parse_xml(None) is None
    assert parse_xml(b"<html><body>not closed") is None
    assert parse_xml(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]><x>&e;</x>') is None
    # Wherever the document type stands and in whatever encoding: it is the parser that refuses it.
    document = '<!DOCTYPE x [<!ENTITY e "boom">]><x>&e;</x>'
    assert parse_xml(b" " * 5000 + document.encode()) is None
    assert parse_xml(b"<!--" + b"-" * 5000 + b" -->" + document.encode()) is None
    assert parse_xml(('<?xml version="1.0" encoding="UTF-16"?>' + document).encode("utf-16")) is None
    assert parse_xml(b"<!DOCTYPE x><x>plain</x>") is None
    assert parse_xml('<?xml version="1.0" encoding="UTF-16"?><x>plain</x>'.encode("utf-16")).text == "plain"
    assert parse_xml(b" " * 5000 + b"<x>plain</x>").text == "plain"


# ── discovery ────────────────────────────────────────────────────

SCOPES = ("onvif://www.onvif.org/type/video_encoder onvif://www.onvif.org/Profile/Streaming "
          "onvif://www.onvif.org/hardware/CAM-TEST-4MP onvif://www.onvif.org/name/CAM%20TEST%204MP "
          "onvif://www.onvif.org/location/")


def test_probe_carries_a_valid_fresh_message_id():
    first, second = discovery.build_probe().decode(), discovery.build_probe().decode()
    ids = [parse_xml(text).find("Header/MessageID").text for text in (first, second)]
    assert all(value.startswith("urn:uuid:") and len(value) == len("urn:uuid:") + 36 for value in ids)
    assert ids[0] != ids[1]
    assert "NetworkVideoTransmitter" in first


def test_probe_match_gives_service_addresses_hardware_and_name():
    data = fakes.probe_match("http://10.9.8.21/onvif/device_service http://169.254.3.4/onvif/device_service "
                             "ftp://10.9.8.21/x", SCOPES)
    (found,) = discovery.parse_probe_matches(data, "10.9.8.21")
    assert found.ip == "10.9.8.21"
    assert found.xaddrs == ["http://10.9.8.21/onvif/device_service", "http://169.254.3.4/onvif/device_service"]
    assert (found.hardware, found.name) == ("CAM-TEST-4MP", "CAM TEST 4MP")
    assert discovery.parse_probe_matches(b"garbage", "10.9.8.21") == []
    assert discovery.parse_probe_matches(discovery.build_probe(), "10.9.8.21") == []     # a probe is not an answer


def test_discovery_hears_a_device_and_repeats_the_probe():
    seen = []
    with fakes.FakeDiscoveryResponder(f"http://{HOST}:8000/onvif/device_service", SCOPES, answer_from_probe=2) as device:
        result = discovery.ws_discover([HOST], listen_sec=0.6, sends=3, gap_sec=0.05, on_found=seen.append,
                                       group=(HOST, device.port))
        assert len(device.probes) == 3                 # the first one "was lost"; the device answered a later one
    assert result.errors == []
    assert list(result.found) == [HOST] and seen == [result.found[HOST]]
    assert result.found[HOST].hardware == "CAM-TEST-4MP"
    assert result.found[HOST].xaddrs == [f"http://{HOST}:8000/onvif/device_service"]


def test_discovery_reports_an_unusable_interface_and_goes_on():
    with fakes.FakeDiscoveryResponder("http://127.0.0.1/onvif/device_service", SCOPES) as device:
        result = discovery.ws_discover(["203.0.113.250", netinfo.Interface("lo", HOST, "127.0.0.0/8")],
                                       listen_sec=0.3, sends=1, group=(HOST, device.port))
    assert HOST in result.found
    assert len(result.errors) == 1 and "203.0.113.250" in result.errors[0]


def test_discovery_stops_when_cancelled():
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    result = discovery.ws_discover([HOST], listen_sec=5.0, cancel=cancel, group=(HOST, fakes.free_port()))
    assert time.monotonic() - started < 1.0 and result.found == {}


def test_announcement_fills_the_device_record():
    (found,) = discovery.parse_probe_matches(fakes.probe_match("http://10.9.8.21/onvif/device_service", SCOPES),
                                             "10.9.8.21")
    device = Device(ip="10.9.8.21")
    apply_announcement(device, found)
    assert device.found_by == ["ws-discovery"] and device.onvif_urls == ["http://10.9.8.21/onvif/device_service"]
    assert (device.model, device.name, device.name_source) == ("CAM-TEST-4MP", "CAM TEST 4MP", "default")
    assert (device.vendor, device.kind) == ("unknown", "camera")


def test_maker_and_kind_guesses():
    assert guess_vendor(["onvif://www.onvif.org/name/HIKVISION%20DS-2CD"]) == "hikvision"
    assert guess_vendor([], hardware="X", name="Dahua IPC") == "dahua"
    assert guess_vendor(["onvif://www.onvif.org/name/CP%20PLUS"]) == "dahua"
    assert guess_vendor(SCOPES.split()) == "unknown"
    assert guess_kind("DS-9664NI-I8") == "recorder" and guess_kind("XVR-TEST-04") == "recorder"
    assert guess_kind("CAM-TEST-4MP") == "unknown" and guess_kind("") == "unknown"


# ── port sweep ───────────────────────────────────────────────────

def test_sweep_finds_open_ports_and_reports_progress():
    found, progress = [], []
    with fakes.SilentHost() as listener, fakes.SilentHost() as second:
        closed = fakes.free_port()
        result = discovery.tcp_sweep([HOST, HOST], [listener.port, closed, second.port], timeout=0.5,
                                     on_found=lambda host, port: found.append((host, port)),
                                     on_progress=progress.append)
    assert result.open_ports == {HOST: {listener.port, second.port}}
    assert sorted(found) == sorted([(HOST, listener.port), (HOST, second.port)])
    assert (result.hosts_total, result.hosts_checked, result.complete, progress) == (1, 1, True, [1])
    assert result.errors == []


def test_sweep_with_nothing_to_do_and_with_nothing_open():
    assert discovery.tcp_sweep([], [80]).open_ports == {}
    assert discovery.tcp_sweep([HOST], []).hosts_checked == 0
    result = discovery.tcp_sweep([HOST], [fakes.free_port()], timeout=0.3)
    assert result.open_ports == {} and result.hosts_checked == 1 and result.complete


def test_sweep_stops_at_cancel_and_at_the_deadline():
    cancel = threading.Event()
    cancel.set()
    with fakes.SilentHost() as listener:
        cancelled = discovery.tcp_sweep([HOST], [listener.port], cancel=cancel)
        late = discovery.tcp_sweep([HOST], [listener.port], deadline=time.monotonic() - 1)
    assert not cancelled.complete and cancelled.open_ports == {}
    assert not late.complete and late.hosts_checked == 0


def test_sweep_starts_hosts_no_faster_than_the_given_pace_and_respects_the_socket_ceiling():
    closed = fakes.free_port()
    outcomes = []
    connects = discovery._Connects(timeout=0.5, capacity=2)
    try:
        started = time.monotonic()
        finished, _last = discovery._run_pass(connects, [(HOST, (closed,))] * 30, 0.01, lambda: False,
                                              lambda host, port, outcome: outcomes.append(outcome))
        elapsed = time.monotonic() - started
    finally:
        connects.close()
    assert finished and outcomes == [discovery.CLOSED] * 30
    assert elapsed >= 0.18                           # 30 starts, 10 ms apart, a small burst allowed
    with fakes.SilentHost() as a, fakes.SilentHost() as b, fakes.SilentHost() as c:
        result = discovery.tcp_sweep([HOST], [a.port, b.port, c.port, closed], concurrency=1, timeout=0.5)
    assert result.open_ports == {HOST: {a.port, b.port, c.port}} and result.hosts_checked == 1


def test_second_attempt_asks_only_hosts_that_can_still_be_there():
    onlink = discovery._networks(["10.9.8.0/24"])
    outcomes = {
        ("10.9.8.1", 554): discovery.SILENT, ("10.9.8.1", 80): discovery.SILENT,      # no sign of life
        ("10.9.8.2", 554): discovery.SILENT, ("10.9.8.2", 80): discovery.CLOSED,      # there, one port silent
        ("10.9.8.3", 554): discovery.OPEN, ("10.9.8.3", 80): discovery.OPEN,          # nothing to ask again
        ("10.9.8.4", 554): discovery.SILENT, ("10.9.8.4", 80): discovery.SILENT,      # silent but known to the machine
        ("10.20.0.9", 554): discovery.SILENT, ("10.20.0.9", 80): discovery.SILENT,    # behind a router: unknown
    }
    again = dict(discovery.retry_work(outcomes, onlink, present={"10.9.8.4"}))
    assert again == {"10.9.8.2": (554,), "10.9.8.4": (554, 80), "10.20.0.9": (554, 80)}
    # Without a readable neighbour table nothing can be ruled out.
    assert set(dict(discovery.retry_work(outcomes, onlink, present=None))) == {
        "10.9.8.1", "10.9.8.2", "10.9.8.4", "10.20.0.9"}


def test_neighbour_table_text_is_parsed():
    text = ("IP address       HW type     Flags       HW address            Mask     Device\n"
            "10.9.8.4         0x1         0x2         02:00:00:00:00:04     *        eth0\n"
            "10.9.8.1         0x1         0x0         00:00:00:00:00:00     *        eth0\n"
            "broken line\n")
    assert discovery.parse_neighbours(text) == {"10.9.8.4"}
    assert discovery.read_neighbours("/nonexistent/table") is None


# ── the per-device client ────────────────────────────────────────

def test_challenges_are_parsed():
    digest = parse_challenge('Digest realm="NVR-TEST-64", domain="/", qop="auth", nonce="abc", stale="FALSE"')
    assert digest.schemes == ("digest",) and digest.realm == "NVR-TEST-64" and digest.wants_digest
    assert digest.digest["qop"] == "auth" and digest.digest["nonce"] == "abc"
    both = parse_challenge('Basic realm="b", Digest realm="d", nonce="n"')
    assert both.schemes == ("basic", "digest") and both.realm == "d" and both.wants_digest and both.wants_basic
    assert parse_challenge('Basic realm="Test Basic"').wants_basic
    empty = parse_challenge(None)
    assert empty.schemes == () and not empty.wants_digest and not empty.wants_basic
    assert not parse_challenge("Negotiate").wants_basic


def test_no_login_is_sent_without_being_asked_and_never_when_not_wanted():
    with fakes.FakeHikvisionRecorder() as recorder, client(recorder.port) as http:
        reply = http.get("/ISAPI/System/deviceInfo")              # auth=False: a 401 is just an answer
        assert reply.status == 401 and reply.challenge.wants_digest
        assert not http.login_sent
        assert recorder.requests == [("GET", "/ISAPI/System/deviceInfo", False)]
        assert http.get("/ISAPI/System/deviceInfo", auth=True).status == 200
        assert http.login_sent and recorder.unasked_logins == 0
        assert [carried for _m, _p, carried in recorder.requests] == [False, False, True]


def test_digest_with_qop_follows_the_challenge():
    with fakes.FakeHikvisionRecorder() as recorder, client(recorder.port) as http:
        for path in ("/ISAPI/System/deviceInfo", "/ISAPI/ContentMgmt/InputProxy/channels"):
            assert http.get(path, auth=True).status == 200
        assert (recorder.auth_successes, recorder.auth_failures, recorder.unasked_logins) == (2, 0, 0)


def test_basic_is_sent_only_after_a_basic_challenge():
    with fakes.FakeBasicDevice() as device, client(device.port) as http:
        assert http.get("/anything").status == 401
        reply = http.get("/anything", auth=True)
        assert (reply.status, reply.body, reply.login_sent) == (200, b"ok", True)
        assert device.unasked_logins == 0 and device.auth_successes == 1
        assert [carried for _m, _p, carried in device.requests] == [False, False, True]


def test_a_device_without_a_login_available_reports_login_needed():
    with fakes.FakeHikvisionRecorder() as recorder, client(recorder.port, login=None) as http:
        with pytest.raises(LoginNeeded):
            http.get("/ISAPI/System/deviceInfo", auth=True)
        assert recorder.auth_failures == 0


def test_lockout_budget_one_refused_login_then_no_further_attempt():
    with fakes.FakeHikvisionRecorder() as recorder, client(recorder.port, login=BAD) as http:
        with pytest.raises(LoginRejected):
            http.get("/ISAPI/System/deviceInfo", auth=True)
        assert (recorder.auth_failures, http.authenticated_failures, http.login_rejected) == (1, 1, True)
        seen, sent = len(recorder.requests), http.requests_sent
        for path in ("/ISAPI/System/deviceInfo", "/ISAPI/ContentMgmt/InputProxy/channels", "/other"):
            with pytest.raises(LoginRejected):
                http.get(path, auth=True)
            with pytest.raises(LoginRejected):
                http.post(path, b"x", auth=True)
        with pytest.raises(LoginRejected):
            http.spend_login()
        # Not one more packet went to the device.
        assert (len(recorder.requests), http.requests_sent, recorder.auth_failures) == (seen, sent, 1)
        # Questions without a login are still allowed.
        assert http.get("/").status == 200


def test_a_403_that_means_not_supported_is_not_a_refused_login():
    with fakes.FakeHikvisionRecorder() as recorder, client(recorder.port) as http:
        reply = http.get("/ISAPI/System/Video/inputs/channels", auth=True)
        assert reply.status == 403 and not http.login_rejected
        assert http.get("/ISAPI/System/deviceInfo", auth=True).status == 200


def test_redirect_to_another_port_of_the_same_device_is_followed_once():
    with fakes.FakeHikvisionCamera() as camera, fakes.FakeRedirector(camera.port) as front, \
            client(front.port) as http:
        reply = http.get("/ISAPI/System/deviceInfo", auth=True)
        assert reply.status == 200 and b"<DeviceInfo" in reply.body
        assert http.port == camera.port
        assert len(front.requests) == 1 and front.unasked_logins == 0       # the login never went to the old port
        http.get("/ISAPI/Streaming/channels", auth=True)
        assert len(front.requests) == 1                                     # later requests go straight there


def test_a_second_redirect_and_a_redirect_to_another_host_are_not_followed():
    with fakes.FakeHikvisionCamera() as camera, fakes.FakeRedirector(camera.port) as inner, \
            fakes.FakeRedirector(inner.port) as outer, client(outer.port) as http:
        assert http.get("/ISAPI/System/deviceInfo").status == 302
        assert camera.requests == []
    with fakes.FakeRedirector(80, target_host="elsewhere.invalid") as front, client(front.port) as http:
        assert http.get("/x").status == 302
        assert http.port == front.port
        with pytest.raises(HttpError):
            http.get("http://elsewhere.invalid/onvif/device_service")       # refused before any connection
        assert http.requests_sent == 1


def test_deadline_on_a_host_that_accepts_and_never_answers():
    with fakes.SilentHost() as silent:
        http = DeviceHttp(HOST, http_port=silent.port, login=GOOD, deadline=time.monotonic() + 0.4,
                          read_timeout=4.0)
        started = time.monotonic()
        with pytest.raises(DeviceTimeout):
            http.get("/ISAPI/System/deviceInfo", auth=True)
        assert time.monotonic() - started < 1.5
        time.sleep(max(0.0, 0.45 - (time.monotonic() - started)))
        connections, sent = silent.connections, http.requests_sent
        with pytest.raises(DeadlineExceeded):
            http.get("/")
        assert (silent.connections, http.requests_sent) == (connections, sent)   # nothing started after the deadline
        assert not http.login_sent                                               # the login never left
        http.close()


def test_a_silent_device_ends_as_timeout_not_as_a_hang():
    with fakes.SilentHost() as silent:
        fast = settings.load({"http_read_timeout_sec": 0.5, "device_deadline_sec": 2})
        device = Device(ip=HOST, http_port=silent.port, vendor="hikvision")
        started = time.monotonic()
        with DeviceHttp.for_device(device, login=GOOD, settings=fast) as http:
            read_device(device, http, ScanContext(fast))
        assert time.monotonic() - started < 2.0
        assert device.state == "timeout" and device.message
        unknown = Device(ip=HOST, http_port=silent.port)
        with DeviceHttp.for_device(unknown, login=None, settings=fast) as http:
            identify_device(unknown, http)
        assert (unknown.state, unknown.vendor) == ("timeout", "unknown") and unknown.notes


def test_cancel_stops_before_the_next_request():
    cancel = threading.Event()
    with fakes.FakeHikvisionRecorder() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="hikvision")
        cancel.set()
        with DeviceHttp.for_device(device, login=GOOD, settings=SETTINGS, cancel=cancel) as http:
            with pytest.raises(ScanCancelled):
                http.get("/")
            read_device(device, http, CTX)
        assert recorder.requests == [] and device.state == "found" and "cancel" in device.message


def test_an_oversized_answer_is_refused():
    with fakes.FakeBasicDevice(body=b"x" * 5000) as device, client(device.port, max_bytes=1000) as http:
        with pytest.raises(HttpError):
            http.get("/big", auth=True)


def test_a_closed_port_is_an_error_not_a_crash():
    device = Device(ip=HOST, http_port=fakes.free_port(), vendor="hikvision")
    read(device)
    assert device.state == "error" and device.message


# ── Hikvision ────────────────────────────────────────────────────

def test_hikvision_is_identified_without_a_login():
    with fakes.FakeHikvisionRecorder() as recorder:
        device = Device(ip=HOST, http_port=recorder.port)
        with DeviceHttp.for_device(device, login=GOOD, settings=SETTINGS) as http:      # a login is at hand ...
            identity = hikvision.identify(http)
            assert not http.login_sent                                                  # ... and is not used
        assert (identity.vendor, identity.needs_login, identity.sure) == ("hikvision", True, True)
        identify(device)
        assert (device.vendor, device.needs_login, device.state) == ("hikvision", True, "found")
        assert all(not carried for _m, _p, carried in recorder.requests)
        assert recorder.auth_failures == 0


def test_recorder_channels_names_offline_and_camera_addresses():
    with fakes.FakeHikvisionRecorder() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="hikvision")
        http = read(device)
        assert (device.state, device.kind, device.model) == ("read", "recorder", "NVR-TEST-64")
        assert (device.name, device.name_source, device.login_label) == ("Main Recorder", "device", "stored login 1")
        assert device.message == "Recorder read: 5 channels, 4 online, 1 offline."
        assert [(c.number, c.name, c.name_source, c.online, c.camera_ip) for c in device.channels] == [
            (1, "Gate 1", "device", True, "10.9.8.11"),            # trailing blanks trimmed
            (2, "Camera 01", "default", True, "10.9.8.12"),
            (3, "Склад №2", "device", True, "10.9.8.13"),
            (4, "Dock & Yard", "device", False, "10.9.8.14"),      # offline, and still listed
            (5, "Gate 1", "device", True, "10.9.8.15"),
        ]
        assert [c.stream_path for c in device.channels][:2] == ["/Streaming/Channels/101", "/Streaming/Channels/201"]
        assert {(c.codec, c.resolution) for c in device.channels} == {("H.265", "2560x1440")}
        # A pure network recorder is not asked for analogue inputs, and no login failed.
        assert "/ISAPI/System/Video/inputs/channels" not in recorder.paths()
        assert (recorder.auth_failures, recorder.unasked_logins, http.authenticated_failures) == (0, 0, 0)


def test_recorder_with_a_wrong_login_one_failure_and_the_device_is_still_reported():
    with fakes.FakeHikvisionRecorder() as recorder, fakes.FakeRtsp() as video:
        device = Device(ip=HOST, http_port=recorder.port, rtsp_port=video.port, vendor="hikvision")
        http = read(device, login=BAD)
        assert device.state == "login_rejected" and device.login_label == "typed login"
        assert "typed login" in device.message and "once" in device.message
        assert (recorder.auth_failures, http.authenticated_failures) == (1, 1)
        # The refused login was not carried on to the device's video port.
        assert video.requests == [] and video.auth_failures == 0


def test_recorder_without_channel_status_is_still_read_and_says_what_is_missing():
    class NoStatus(fakes.FakeHikvisionRecorder):
        def answer(self, method, path, headers, body):
            if path.endswith("/channels/status") and "Authorization" in headers:
                return 500, {}, b"internal error"
            return super().answer(method, path, headers, body)

    with NoStatus() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="hikvision")
        read(device)
        assert device.state == "read" and len(device.channels) == 5
        assert all(c.online is None for c in device.channels)
        assert "which channels are online" in device.message and device.notes


def test_single_camera_follows_the_redirect_and_takes_its_own_name():
    with fakes.FakeHikvisionCamera(name="Loading Bay", channel_name="Camera 01") as camera, \
            fakes.FakeRedirector(camera.port) as front:
        device = Device(ip=HOST, http_port=front.port)
        identify(device)
        assert (device.vendor, device.http_port) == ("hikvision", camera.port)
        read(device)
        assert (device.state, device.kind, device.name, device.name_source) == ("read", "camera", "Loading Bay", "device")
        (channel,) = device.channels
        assert (channel.number, channel.name, channel.name_source, channel.online) == (1, "Loading Bay", "device", True)
        assert (channel.stream_path, channel.codec, channel.resolution) == ("/Streaming/Channels/101", "H.265", "2560x1440")
        assert front.unasked_logins == 0 and camera.auth_failures == 0


def test_a_device_that_does_not_state_its_type_is_judged_by_its_model():
    assert hikvision._kind_of("NVR") == "recorder" and hikvision._kind_of("IPCamera") == "camera"
    assert hikvision._kind_of("", "DS-7608NI-K2") == "recorder" and hikvision._kind_of("", "CAM-TEST-4MP") == "camera"


def test_a_camera_nobody_named_is_flagged_as_default():
    with fakes.FakeHikvisionCamera(name="CAM-TEST-4MP", channel_name="Camera 01") as camera:
        device = Device(ip=HOST, http_port=camera.port, vendor="hikvision")
        read(device)
        assert (device.name_source, device.channels[0].name_source) == ("default", "default")
        naming.suggest_names([device], [])
        assert device.channels[0].suggested_name == "CAM-TEST-4MP_CH01"


# ── Dahua ────────────────────────────────────────────────────────

def test_dahua_identify_and_read_with_utf8_titles():
    with fakes.FakeDahua() as recorder:
        device = Device(ip=HOST, http_port=recorder.port)
        identify(device)
        assert (device.vendor, device.needs_login) == ("dahua", True)
        assert all(not carried for _m, _p, carried in recorder.requests)
        read(device)
        assert (device.state, device.kind, device.model, device.name) == ("read", "recorder", "XVR-TEST-04", "Yard Recorder")
        assert [(c.number, c.name, c.name_source) for c in device.channels] == [
            (1, "Gate 1", "device"), (2, "Café Entrée", "device"), (3, "CAM 3", "default"), (4, "倉庫 2", "device")]
        assert device.channels[1].stream_path == "/cam/realmonitor?channel=2&subtype=0"
        assert (recorder.auth_failures, recorder.unasked_logins) == (0, 0)


def test_dahua_with_a_wrong_login_fails_once():
    with fakes.FakeDahua() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="dahua")
        read(device, login=BAD)
        assert device.state == "login_rejected" and recorder.auth_failures == 1


def test_dahua_pairs_keep_equal_signs_in_values():
    assert dahua.parse_pairs("a=1\r\nname=x=y \r\nnoise\r\n=z\r\n") == {"a": "1", "name": "x=y"}


# ── ONVIF ────────────────────────────────────────────────────────

def _onvif_device(fake):
    device = Device(ip=HOST, http_port=fake.port)
    device.onvif_urls = ["http://other.invalid/onvif/device_service", fake.device_service]
    return device


def test_onvif_uses_the_device_clock_and_lists_one_camera_per_video_source():
    with fakes.FakeOnvif(clock_skew_sec=7200) as camera:           # the device clock is two hours off
        device = _onvif_device(camera)
        identify(device)
        assert device.vendor == "onvif"
        http = read(device)
        assert (device.state, device.kind, device.model) == ("read", "camera", "OV-TEST-2MP")
        (channel,) = device.channels                               # two profiles, one source: one camera
        assert (channel.resolution, channel.codec, channel.online) == ("1920x1080", "H.264", True)
        assert channel.stream_path == "/live/main?track=1&mode=hd"  # &amp; in the answer was un-escaped
        assert device.rtsp_port == 8554
        assert camera.calls.count("GetStreamUri") == 1              # the sub-stream was not even asked for
        assert (camera.auth_failures, http.authenticated_failures) == (0, 0)


def test_onvif_with_a_wrong_login_fails_once_and_stops():
    with fakes.FakeOnvif() as camera:
        device = _onvif_device(camera)
        http = read(device, login=BAD)
        assert device.state == "login_rejected"
        assert (camera.auth_failures, http.authenticated_failures) == (1, 1)
        assert "GetProfiles" not in camera.calls


def test_onvif_without_a_login_reports_login_needed():
    with fakes.FakeOnvif() as camera:
        device = _onvif_device(camera)
        read(device, login=None)
        assert device.state == "login_needed" and camera.auth_failures == 0


def test_onvif_stream_address_never_keeps_a_login_the_device_wrote_into_it():
    with fakes.FakeOnvif(embed_login_in_uri=True) as camera:
        device = _onvif_device(camera)
        read(device)
        assert device.channels[0].stream_path == "/live/main?track=1&mode=hd"
    port, path = onvif.stream_location(f"rtsp://{USERNAME}:{PASSWORD}@10.9.8.30:554/live?user={USERNAME}"
                                       f"&password={PASSWORD}&ch=1&k={PASSWORD}", GOOD)
    assert (port, path) == (554, "/live?ch=1")
    with pytest.raises(ValueError):
        onvif.stream_location("http://10.9.8.30/live")


def test_onvif_clock_offset_and_profile_choice():
    now = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    answer = parse_xml(b'<E xmlns:tt="urn:t"><tt:UTCDateTime><tt:Time><tt:Hour>14</tt:Hour><tt:Minute>0</tt:Minute>'
                       b"<tt:Second>30</tt:Second></tt:Time><tt:Date><tt:Year>2030</tt:Year><tt:Month>1</tt:Month>"
                       b"<tt:Day>1</tt:Day></tt:Date></tt:UTCDateTime></E>")
    assert onvif.clock_offset(answer, now) == timedelta(hours=2, seconds=30)
    assert onvif.clock_offset(parse_xml(b"<E/>"), now) is None
    profiles = parse_xml(
        b'<R><Profiles token="a"><VideoSourceConfiguration><SourceToken>s1</SourceToken></VideoSourceConfiguration>'
        b"<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>640</Width><Height>360</Height>"
        b"</Resolution></VideoEncoderConfiguration></Profiles>"
        b'<Profiles token="b"><VideoSourceConfiguration><SourceToken>s1</SourceToken></VideoSourceConfiguration>'
        b"<VideoEncoderConfiguration><Encoding>H264</Encoding><Resolution><Width>1920</Width><Height>1080</Height>"
        b"</Resolution></VideoEncoderConfiguration></Profiles>"
        b'<Profiles token="c"><VideoSourceConfiguration><SourceToken>s2</SourceToken></VideoSourceConfiguration>'
        b"<VideoEncoderConfiguration><Encoding>JPEG</Encoding><Resolution><Width>800</Width><Height>600</Height>"
        b"</Resolution></VideoEncoderConfiguration></Profiles>"
        b'<Profiles token="audio-only"/></R>')
    assert [(p["token"], p["source"], p["resolution"]) for p in onvif.best_profiles(profiles)] == [
        ("b", "s1", "1920x1080"), ("c", "s2", "800x600")]


# ── RTSP ─────────────────────────────────────────────────────────

def test_rtsp_only_device_is_identified_with_one_options_and_read_with_one_describe():
    with fakes.FakeRtsp(server_name="Hikvision Rtsp Server") as video:
        device = Device(ip=HOST, rtsp_port=video.port)
        identify(device)
        assert (device.vendor, device.kind) == ("hikvision", "camera")
        assert [(method, carried) for method, _url, carried in video.requests] == [("OPTIONS", False)]
        http = read(device)
        assert device.state == "read"
        (channel,) = device.channels
        assert (channel.stream_path, channel.codec, channel.resolution) == ("/Streaming/Channels/101", "H.265", "2560x1440")
        assert (channel.name_source, channel.online) == ("none", True)
        assert [(method, carried) for method, _url, carried in video.requests[1:]] == [
            ("DESCRIBE", False), ("DESCRIBE", True)]
        assert all(PASSWORD not in url and USERNAME not in url for _m, url, _c in video.requests)
        assert (video.auth_failures, http.authenticated_failures) == (0, 0)


def test_rtsp_with_a_wrong_login_fails_once():
    with fakes.FakeRtsp() as video:
        device = Device(ip=HOST, rtsp_port=video.port, vendor="hikvision")
        http = read(device, login=BAD)
        assert device.state == "login_rejected" and video.auth_failures == 1
        with pytest.raises(LoginRejected):
            rtsp.describe(http, "/Streaming/Channels/101")
        assert video.auth_failures == 1


def test_rtsp_stream_without_video_or_at_an_unknown_path_is_unsupported():
    audio_only = "v=0\r\nm=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
    with fakes.FakeRtsp(sdp=audio_only) as video:
        device = Device(ip=HOST, rtsp_port=video.port, vendor="hikvision")
        read(device)
        assert device.state == "unsupported" and "video" in device.message
    with fakes.FakeRtsp(path="/somewhere/else") as video:
        device = Device(ip=HOST, rtsp_port=video.port, vendor="dahua")
        read(device)
        assert device.state == "unsupported"
        assert video.requests[-1][1].endswith("/cam/realmonitor?channel=1&subtype=0")


def test_a_silent_video_port_ends_as_timeout():
    with fakes.SilentHost() as silent:
        fast = settings.load({"device_deadline_sec": 2})
        device = Device(ip=HOST, rtsp_port=silent.port, vendor="hikvision")
        started = time.monotonic()
        with DeviceHttp.for_device(device, login=GOOD, settings=fast, deadline=time.monotonic() + 0.5) as http:
            read_device(device, http, ScanContext(fast))
            assert not http.login_sent
        assert device.state == "timeout" and time.monotonic() - started < 1.5


def test_sdp_parsing():
    info = rtsp.parse_sdp("v=0\r\nm=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
                          "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=framesize:96 1920-1080\r\n")
    assert (info.has_video, info.codec, info.resolution) == (True, "H.264", "1920x1080")
    assert rtsp.parse_sdp("m=video 0 RTP/AVP 26\r\n").codec == "MJPEG"
    assert not rtsp.parse_sdp("m=audio 0 RTP/AVP 0\r\n").has_video


def test_a_device_with_no_known_service_is_unsupported():
    device = Device(ip=HOST)
    read(device)
    assert device.state == "unsupported" and device.message


# ── nothing that leaves the scanner contains a login ─────────────

def test_no_login_in_public_output_in_notes_or_on_the_console(capsys):
    lines = []
    ctx = ScanContext(SETTINGS, log=lines.append)
    job = ScanJob("job-1", ScanRequest(targets=["10.9.8.0/24"], username=USERNAME, password=WRONG_PASSWORD), 30)
    job.remember_login(GOOD)
    job.remember_login(job.request.typed_login())
    with fakes.FakeHikvisionRecorder() as recorder, fakes.FakeDahua() as other, \
            fakes.FakeOnvif(embed_login_in_uri=True) as camera, fakes.FakeRtsp() as video, \
            fakes.SilentHost() as silent:
        plans = [("10.9.8.5", dict(http_port=recorder.port, vendor="hikvision"), GOOD),
                 ("10.9.8.6", dict(http_port=recorder.port, vendor="hikvision"), BAD),
                 ("10.9.8.7", dict(http_port=other.port, vendor="dahua"), GOOD),
                 ("10.9.8.8", dict(http_port=other.port, vendor="dahua"), BAD),
                 ("10.9.8.9", dict(http_port=camera.port, onvif_urls=[camera.device_service]), GOOD),
                 ("10.9.8.10", dict(http_port=camera.port, onvif_urls=[camera.device_service]), BAD),
                 ("10.9.8.11", dict(rtsp_port=video.port, vendor="hikvision"), GOOD),
                 ("10.9.8.12", dict(rtsp_port=video.port, vendor="hikvision"), BAD),
                 ("10.9.8.13", dict(http_port=fakes.free_port(), vendor="hikvision"), GOOD),
                 ("10.9.8.14", dict(http_port=silent.port, vendor="dahua"), GOOD)]
        fast = settings.load({"http_read_timeout_sec": 0.5})
        for address, fields, login in plans:
            device = job.add_device(address, "port-sweep")
            for key, value in fields.items():
                setattr(device, key, value)
            # The fakes all live on 127.0.0.1; the record keeps its invented address.
            http = DeviceHttp(HOST, http_port=device.http_port, rtsp_port=device.rtsp_port,
                              onvif_urls=device.onvif_urls, login=login, deadline=time.monotonic() + 3,
                              read_timeout=fast.http_read_timeout_sec)
            with http:
                read_device(device, http, ctx)
            print(device, http.login, job, job.request)            # what a careless log line would show
        seen_urls = [str(item) for fake in (recorder, other, camera, video) for item in fake.requests]
    states = {device.ip: device.state for device in job.devices()}
    assert states == {"10.9.8.5": "read", "10.9.8.6": "login_rejected", "10.9.8.7": "read",
                      "10.9.8.8": "login_rejected", "10.9.8.9": "read", "10.9.8.10": "login_rejected",
                      "10.9.8.11": "read", "10.9.8.12": "login_rejected", "10.9.8.13": "error",
                      "10.9.8.14": "timeout"}
    public = json.dumps(job.to_public(), ensure_ascii=False)
    notes = json.dumps([device.notes for device in job.devices()])
    printed = capsys.readouterr()
    for place in (public, notes, printed.out, printed.err, " ".join(lines), " ".join(seen_urls),
                  repr(GOOD), str(BAD), repr(job.request), repr(job), json.dumps(job.request.to_public())):
        for secret in (PASSWORD, WRONG_PASSWORD, USERNAME):
            assert secret not in place
    assert '"login_label": "stored login 1"' in public and '"login_label": "typed login"' in public
    assert job.login_for("stored login 1") is GOOD and job.login_for("nobody") is None


def test_scrub_blanks_the_password_also_percent_encoded():
    login = Login("x", "user", "p@ss word/1")
    text = login.scrub("failed for rtsp://user:p%40ss%20word%2F1@10.9.8.5/ and p@ss word/1")
    assert "p@ss" not in text and "p%40ss" not in text and text.count("***") == 2


# ── request, devices, job ────────────────────────────────────────

def test_scan_request_refuses_half_a_login_and_unknown_words():
    ScanRequest().validate()
    ScanRequest(targets=["10.9.8.0/24"], username="u", password="p", read_cameras="all").validate()
    for broken in (ScanRequest(password="p"), ScanRequest(username="  ", password="p"), ScanRequest(username="u"),
                   ScanRequest(read_cameras="some"), ScanRequest(targets="10.9.8.0/24"), ScanRequest(targets=[5])):
        with pytest.raises(ValueError):
            broken.validate()
    assert ScanRequest().typed_login() is None
    typed = ScanRequest(username=" u ", password="p").typed_login()
    assert (typed.label, typed.username, typed.password) == ("typed login", "u", "p")


def test_open_ports_decide_how_a_device_is_addressed():
    device = Device(ip="10.9.8.5")
    for port in (443, 554, 80):
        device.note_open_port(port)
    assert (device.http_port, device.https, device.rtsp_port, device.open_ports) == (80, False, 554, {80, 443, 554})
    secure_only = Device(ip="10.9.8.6")
    secure_only.note_open_port(443)
    assert (secure_only.http_port, secure_only.https, secure_only.rtsp_port) == (443, True, None)
    odd = Device(ip=HOST)
    odd.note_open_port(18554, role="rtsp")
    odd.note_open_port(18080)
    assert (odd.http_port, odd.rtsp_port) == (18080, 18554)
    assert port_role(18554, {18554: "rtsp"}) == "rtsp" and port_role(8443) == "https" and port_role(8000) == "http"
    by_hand = Device(ip=HOST, http_port=18080, rtsp_port=18554)       # what tests set is never overruled
    for port in (80, 554):
        by_hand.note_open_port(port)
    assert (by_hand.http_port, by_hand.rtsp_port) == (18080, 18554)


def test_device_and_channel_public_shape_is_exactly_the_agreed_one():
    device = Device(ip="10.9.8.5", serial="S", mac="M", needs_login=True)
    device.note("something failed")
    device.channels = [Channel(number=1)]
    public = device.to_public()
    assert list(public) == ["ip", "kind", "vendor", "model", "name", "name_source", "http_port", "https",
                            "rtsp_port", "found_by", "state", "message", "login_label", "behind_recorder", "channels"]
    assert list(public["channels"][0]) == ["number", "name", "name_source", "suggested_name", "online", "codec",
                                           "resolution", "stream_path", "camera_ip", "configured_as"]
    assert (public["state"], public["kind"], public["vendor"], public["name_source"]) == (
        "found", "unknown", "unknown", "none")


def test_cameras_behind_a_recorder_are_folded_under_its_channel():
    recorder = Device(ip="10.9.8.5", kind="recorder")
    recorder.channels = [make_channel(1, "Gate 1", camera_ip="10.9.8.11"), make_channel(2, "Camera 01", camera_ip="10.9.8.12"),
                         make_channel(3, "Yard", camera_ip="10.9.8.99"), make_channel(4, "Self", camera_ip="10.9.8.5")]
    second = Device(ip="10.9.8.6", kind="recorder")
    second.channels = [make_channel(7, "Gate 1 again", camera_ip="10.9.8.11")]
    named, unnamed, free = (Device(ip="10.9.8.11", kind="camera"), Device(ip="10.9.8.12", kind="camera"),
                            Device(ip="10.9.8.13", kind="camera"))
    assert fold_behind_recorders([recorder, second, named, unnamed, free]) == 2
    assert named.behind_recorder == {"ip": "10.9.8.5", "channel": 1, "name": "Gate 1"}
    assert (named.name, named.name_source) == ("Gate 1", "device")
    assert unnamed.behind_recorder["channel"] == 2 and unnamed.name_source == "default"
    assert free.behind_recorder is None and recorder.behind_recorder is None and second.behind_recorder is None


def test_job_keeps_devices_in_address_order_and_counts_them():
    job = ScanJob("job-2", ScanRequest(), deadline_sec=30)
    for address in ("10.9.8.10", "10.9.8.9", "10.9.8.5", "10.9.8.11"):
        job.add_device(address, "port-sweep")
    assert job.add_device("10.9.8.9", "ws-discovery").found_by == ["port-sweep", "ws-discovery"]
    recorder, camera, folded, broken = (job.device("10.9.8.5"), job.device("10.9.8.9"), job.device("10.9.8.10"),
                                        job.device("10.9.8.11"))
    recorder.kind = "recorder"
    recorder.channels = [make_channel(1, "Gate 1", online=True, camera_ip="10.9.8.10"),
                         make_channel(2, "Yard", online=False)]
    recorder.channels[0].configured_as = "Gate_1"
    camera.kind, camera.channels = "camera", [make_channel(1, "Dock", online=True)]
    folded.kind, folded.channels = "camera", [make_channel(1, "Gate 1", online=True)]
    broken.set_state("login_rejected", "refused")
    fold_behind_recorders(job.devices())
    job.set_phase("read")
    job.set_progress(hosts_total=254, hosts_swept=100, unknown_key=5)
    job.bump("devices_read")
    job.warn("the sweep did not finish")
    job.warn("the sweep did not finish")
    public = job.to_public()
    assert list(public) == ["job_id", "state", "phase", "started_at", "elapsed_sec", "deadline_sec", "progress",
                            "summary", "warnings", "devices"]
    assert [d["ip"] for d in public["devices"]] == ["10.9.8.5", "10.9.8.9", "10.9.8.10", "10.9.8.11"]
    assert public["progress"] == {"hosts_total": 254, "hosts_swept": 100, "devices_found": 4,
                                  "devices_identified": 0, "devices_read": 1, "devices_to_read": 0}
    assert public["summary"] == {"recorders": 1, "cameras": 2, "channels": 3, "online": 2, "already_added": 1,
                                 "need_attention": 1}
    assert (public["state"], public["phase"], public["warnings"]) == ("running", "read", ["the sweep did not finish"])
    assert job.remaining() > 25 and not job.cancelled
    job.cancel()
    job.finish("cancelled")
    job.finish("done")                                            # the first outcome stands
    done = job.to_public()
    assert (done["state"], done["phase"], job.cancelled, job.running) == ("cancelled", "cancelled", True, False)
    time.sleep(0.05)
    assert job.to_public()["elapsed_sec"] == done["elapsed_sec"]  # the clock stopped with the job
    json.dumps(done)


# ══════════════════════════════════════════════════════════════════
#  Cases found in review
# ══════════════════════════════════════════════════════════════════

# ── a web page that asks for a login is not yet a camera ─────────

def test_a_web_page_that_only_asks_for_a_login_gets_no_login():
    """A switch, a router, a printer: every page behind a login, nothing that shows video."""
    with fakes.FakeBasicDevice() as box:
        device = Device(ip=HOST, http_port=box.port)
        device.add_found_by("port-sweep")
        identify(device)
        assert device.vendor == "unknown" and device.needs_login is True
        assert any("no login is offered" in note for note in device.notes)
        http = read(device)
        assert device.state == "unsupported" and device.login_label is None
        assert "No login was offered" in device.message
        assert not http.login_sent and box.auth_failures == 0 and box.auth_successes == 0
        assert all(not carried_login for _method, _path, carried_login in box.requests)


@pytest.mark.parametrize("sign", ["video port", "discovery answer"])
def test_the_same_page_on_a_device_that_shows_video_is_read(sign):
    with fakes.FakeBasicDevice() as web, fakes.FakeRtsp() as video:
        device = Device(ip=HOST, http_port=web.port)
        if sign == "video port":
            device.rtsp_port = video.port
        else:
            device.add_found_by("ws-discovery")
        identify(device)
        assert device.vendor == "hikvision" and device.needs_login is True


# ── one login try per device, whatever the device answers ────────

class _OddRecorder(fakes.FakeHttpDevice):
    """Asks for a Digest login like a recorder, then answers the request that carries it with `after_login`."""

    server_name = "App-webs/"

    def __init__(self, after_login) -> None:
        super().__init__()
        self.checker = fakes.DigestChecker("DS-TEST")
        self.after_login = after_login
        self.with_login = 0

    def answer(self, method, path, headers, body):
        if "Authorization" not in headers:
            self.count("challenges_sent")
            return 401, {"WWW-Authenticate": self.checker.challenge()}, b""
        self.count("with_login")
        return self.after_login


def _web_and_video(web, video, login):
    device = Device(ip=HOST, http_port=web.port, rtsp_port=video.port, vendor="hikvision")
    return device, read(device, login)


def test_a_login_answered_with_a_bare_403_is_not_sent_to_the_video_port_as_well():
    forbidden = (403, {"Content-Type": "text/html"}, b"<html>Forbidden</html>")
    with _OddRecorder(forbidden) as web, fakes.FakeRtsp() as video:
        device, http = _web_and_video(web, video, BAD)
        assert web.with_login == 1                                  # the one request that carried the login
        assert all(not carried_login for _method, _url, carried_login in video.requests)
        assert video.auth_failures == 0 and http.authenticated_failures == 0
        assert device.state == "unsupported" and device.login_label == BAD.label
        assert "once only" in device.message and "not tried another way" in device.message
        assert WRONG_PASSWORD not in device.message


def test_a_login_that_was_taken_may_go_on_to_the_next_reader():
    """"No permission for this" and "no such page" come after the login was accepted."""
    low = (403, {"Content-Type": "application/xml"}, b"<ResponseStatus><subStatusCode>lowPrivilege</subStatusCode>"
                                                     b"</ResponseStatus>")
    for after_login in (low, (404, {}, b"not here")):
        with _OddRecorder(after_login) as web, fakes.FakeRtsp() as video:
            device, http = _web_and_video(web, video, GOOD)
            assert http.login_accepted and device.state == "read", device.message
            assert web.with_login == 1 and video.auth_successes == 1 and video.auth_failures == 0


def test_onvif_token_refused_in_other_words_is_one_refusal_and_no_second_try():
    refused = fakes.soap_fault("wsse:InvalidSecurityToken", "An invalid security token was provided")
    with fakes.FakeOnvif(bad_token_answer=refused) as camera, fakes.FakeRtsp() as video:
        device = _onvif_device(camera)
        device.rtsp_port = video.port
        http = read(device, BAD)
        assert device.state == "login_rejected" and http.authenticated_failures == 1
        assert camera.auth_failures == 1
        assert all(not carried_login for _method, _url, carried_login in video.requests)


def test_onvif_token_answered_with_an_unknown_fault_is_not_tried_on_the_video_port():
    odd = fakes.soap_fault("ter:Action", "Something else went wrong")
    with fakes.FakeOnvif(bad_token_answer=odd) as camera, fakes.FakeRtsp() as video:
        device = _onvif_device(camera)
        device.rtsp_port = video.port
        http = read(device, BAD)
        assert camera.auth_failures == 1 and http.login_sent and not http.login_accepted
        assert all(not carried_login for _method, _url, carried_login in video.requests)
        assert device.state == "unsupported" and "not tried another way" in device.message


# ── a cancelled scan ends the read ───────────────────────────────

def test_cancel_during_an_optional_answer_ends_the_read_and_leaves_the_device_untouched():
    cancel = threading.Event()

    class CancelledMidway(fakes.FakeHikvisionRecorder):
        def _status(self):
            cancel.set()                                            # the operator cancels while this is answered
            return super()._status()

    with CancelledMidway() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="hikvision")
        with DeviceHttp.for_device(device, login=GOOD, settings=SETTINGS, cancel=cancel) as http:
            read_device(device, http, CTX)
        assert device.state == "found" and "cancelled" in device.message
        assert device.channels == []
        assert "/ISAPI/Streaming/channels" not in recorder.paths()   # nothing was asked after the cancel


def test_cancel_during_an_optional_answer_of_a_dahua_device_ends_the_read():
    cancel = threading.Event()

    class CancelledMidway(fakes.FakeDahua):
        def _text(self, path):
            if "getDeviceType" in path:
                cancel.set()
            return super()._text(path)

    with CancelledMidway() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="dahua")
        with DeviceHttp.for_device(device, login=GOOD, settings=SETTINGS, cancel=cancel) as http:
            read_device(device, http, CTX)
        assert device.state == "found" and "cancelled" in device.message and device.channels == []
        assert not any("ChannelTitle" in path for path in recorder.paths())


# ── a device that drips its answer ───────────────────────────────

def _stopper_threads():
    return [thread for thread in threading.enumerate() if thread.name == "camera-scan-stopper"]


@pytest.mark.parametrize("drip", ["head", "body"])
def test_a_dripping_answer_is_cut_at_the_device_deadline(drip):
    with fakes.DrippingHost(drip) as host:
        started = time.monotonic()
        with client(host.port, seconds=0.8, read_timeout=2.0) as http:
            with pytest.raises(DeadlineExceeded):
                http.get("/ISAPI/System/deviceInfo")
        took = time.monotonic() - started
        assert 0.7 < took < 2.0, took                               # the deadline, not "whenever the device stops"
        assert fakes.wait_for(lambda: host.dripping == 0)           # the connection is gone on the device's side too
    assert fakes.wait_for(lambda: not _stopper_threads(), timeout=3.0)   # nothing is left running


def test_a_dripping_answer_is_cut_when_the_scan_is_cancelled():
    cancel = threading.Event()
    with fakes.DrippingHost("head") as host:
        threading.Timer(0.4, cancel.set).start()
        started = time.monotonic()
        with client(host.port, seconds=20.0, read_timeout=5.0, cancel=cancel) as http:
            with pytest.raises(ScanCancelled):
                http.get("/")
        assert time.monotonic() - started < 1.5


def test_a_dripping_device_is_reported_as_timeout_by_identify_and_read():
    with fakes.DrippingHost("head") as host:
        device = Device(ip=HOST, http_port=host.port, vendor="hikvision")
        settings_short = settings.load({"device_deadline_sec": 2.0})
        started = time.monotonic()
        with DeviceHttp.for_device(device, login=GOOD, settings=settings_short) as http:
            read_device(device, http, CTX)
        assert device.state == "timeout" and time.monotonic() - started < 3.5


def test_an_exchange_that_ended_in_time_is_not_disturbed_by_the_stopper():
    with fakes.FakeHikvisionRecorder() as recorder:
        with client(recorder.port, seconds=5.0) as http:
            for _ in range(3):
                assert http.get("/ISAPI/System/deviceInfo", auth=True).status == 200
        assert scanner_http._stopper._watched == set()


# ── a stream address with the login in its path ──────────────────

def test_onvif_stream_address_with_the_login_in_its_path_is_refused():
    for uri in (f"rtsp://10.9.8.20:554/user={USERNAME}&password={PASSWORD}&channel=1&stream=0.sdp?real_stream",
                f"rtsp://10.9.8.20:554/live/{PASSWORD}/ch1",
                "rtsp://10.9.8.20:554/live/" + PASSWORD.replace("-", "%2D") + "/ch1"):
        try:
            _port, path = onvif.stream_location(uri, GOOD)
        except ValueError as refused:
            assert PASSWORD not in str(refused)
        else:
            assert PASSWORD not in path, path                       # an encoded form the device made up: still not it
    with pytest.raises(ValueError):
        onvif.stream_location(f"rtsp://10.9.8.20:554/live/{PASSWORD}/ch1", GOOD)
    # A port that is no number is refused in this function's own words (the library's quote the address).
    with pytest.raises(ValueError) as refused:
        onvif.stream_location(f"rtsp://10.9.8.20:{PASSWORD}/live", GOOD)
    assert PASSWORD not in str(refused.value)
    # Without a login to look for, and for ordinary paths, nothing changes.
    assert onvif.stream_location("rtsp://10.9.8.20:554/live/main?track=1", GOOD) == (554, "/live/main?track=1")


def test_onvif_device_that_writes_the_login_into_the_path_is_not_offered():
    with fakes.FakeOnvif(login_in_path=True) as camera:
        device = _onvif_device(camera)
        read(device)
        assert device.channels == [] and device.state == "unsupported"
        assert any("login into the stream path" in note for note in device.notes)
        assert PASSWORD not in json.dumps(device.to_public()) and PASSWORD not in " ".join(device.notes)


# ── names ────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["HIKVISION DS-2CD1023G0E-I", "hikvision ds 2cd1023g0e i", "DS-2CD1023G0E-I (Hikvision)",
                                  "Dahua_DS-2CD1023G0E-I"])
def test_maker_plus_model_is_a_default_name(name):
    assert naming.is_default_name(name, "DS-2CD1023G0E-I")
    assert naming.name_source(name, "DS-2CD1023G0E-I") == "default"


@pytest.mark.parametrize("name, model", [
    ("Gate cam 12", "CAM1"),                    # the model does not stand there as a whole
    ("Gate DS-2CD1023G0E-IX", "DS-2CD1023G0E-I"),
    ("Speed Dome East", "Speed Dome"),          # a model word without a digit is too ordinary
    ("IPC lobby", "IPC"),                       # too short
    ("Gate 1", "DS-2CD1023G0E-I"),
])
def test_a_given_name_that_resembles_the_model_stays_a_name(name, model):
    assert not naming.is_default_name(name, model)


def test_a_camera_announced_as_maker_plus_model_gets_the_flagged_fallback_name():
    scopes = ("onvif://www.onvif.org/hardware/DS-2CD1023G0E-I onvif://www.onvif.org/name/HIKVISION%20DS-2CD1023G0E-I")
    (found,) = discovery.parse_probe_matches(fakes.probe_match("http://10.9.8.21/onvif/device_service", scopes),
                                             "10.9.8.21")
    device = Device(ip="10.9.8.21")
    apply_announcement(device, found)
    assert device.name == "HIKVISION DS-2CD1023G0E-I" and device.name_source == "default"
    device.channels = [make_channel(1, device.name, device.model, stream_path="/a")]
    naming.suggest_names([device], [])
    assert device.channels[0].name_source == "default"
    assert device.channels[0].suggested_name == "DS-2CD1023G0E-I_CH01"


@pytest.mark.parametrize("display, expected", [
    ("गेट १", "गेट_१"),                          # Devanagari: the vowel sign belongs to the word
    ("கேட் 2", "கேட்_2"),                         # Tamil
    ("Café Sud", "Café_Sud"),        # a letter and its accent as two characters
    ("́Gate", "Gate"),                      # a mark with no letter before it is dropped
    ("Gate⃣!", "Gate⃣"),               # kept only right after a letter or digit
    ("Gate -́ 1", "Gate_-_1"),
])
def test_config_name_keeps_combining_marks_that_belong_to_a_letter(display, expected):
    assert naming.config_name(display) == expected


def test_names_with_the_same_key_count_as_taken():
    slug = lambda name: "".join(char if char.isascii() and (char.isalnum() or char == "_") else "_"
                                for char in name.lower())
    assert naming.unique_name("Gate-1", ["Gate_1"]) == "Gate-1"                       # without a key rule
    assert naming.unique_name("Gate-1", ["Gate_1"], slug) == "Gate-1_2"
    taken = naming.TakenNames(["Склад"], slug)
    assert "Двор_" in taken and "Gate" not in taken                                   # five letters each: one key
    recorder = Device(ip="10.9.8.5", kind="recorder", model="NVR-TEST-64")
    recorder.set_name("Main Recorder")
    recorder.channels = [make_channel(number, name, stream_path=f"/Streaming/Channels/{number}01")
                         for number, name in enumerate(["Gate 1", "Gate-1", "Склад", "Дверь"], 1)]
    naming.suggest_names([recorder], ["gate_1"], slug)
    suggested = [channel.suggested_name for channel in recorder.channels]
    assert len({slug(name) for name in [*suggested, "gate_1"]}) == 5, suggested       # no two share a key
    assert suggested[0] == "Gate_1_2" and suggested[2] == "Склад"


# ── already added, the other way round ───────────────────────────

def test_a_recorder_channel_whose_camera_was_added_by_its_own_address_is_marked():
    recorder = Device(ip="10.9.8.5", kind="recorder", rtsp_port=554)
    recorder.channels = [
        make_channel(5, "Gate", stream_path="/Streaming/Channels/501", camera_ip="10.9.8.21"),
        make_channel(6, "Yard", stream_path="/Streaming/Channels/601", camera_ip="10.9.8.22"),
        make_channel(7, "Own", stream_path="/Streaming/Channels/701", camera_ip="10.9.8.5"),
        make_channel(8, "Chained", stream_path="/Streaming/Channels/801", camera_ip="10.9.8.6"),
    ]
    second = Device(ip="10.9.8.6", kind="recorder", rtsp_port=554)
    known = [{"name": "Gate_1", "host": "10.9.8.21", "port": 554, "path": "/Streaming/Channels/101"},
             {"name": "Hall", "host": "10.9.8.5", "port": 554, "path": "/Streaming/Channels/901"},
             {"name": "Far_3", "host": "10.9.8.6", "port": 554, "path": "/Streaming/Channels/301"}]
    assert naming.mark_configured([recorder, second], known) == 1
    assert [channel.configured_as for channel in recorder.channels] == ["Gate_1", None, None, None]
    naming.suggest_names([recorder, second], [camera["name"] for camera in known])
    assert recorder.channels[0].suggested_name == "Gate_1"          # kept, not "Gate_1_2"
    assert naming.camera_behind("10.9.8.5", "10.9.8.21", ["10.9.8.5"]) == "10.9.8.21"
    assert naming.camera_behind("10.9.8.5", None, []) is None


# ── which networks are offered ───────────────────────────────────

def test_camera_networks_leave_out_public_addresses_and_networks_that_are_never_scanned():
    skipped = {str(network) for network in netinfo.skipped_networks(ADDR_JSON, "wlan0")}
    assert {"172.17.0.0/16", "10.77.0.0/24"} <= skipped and "10.9.1.0/24" not in skipped
    hosts = ["93.184.216.34",      # a public address: somebody else's network
             "172.17.0.3",         # on the container bridge (its link is down; that changes nothing)
             "10.77.0.9",          # on the hotspot
             "100.64.3.4",         # carrier range: not a local camera network either
             "10.20.30.7"]         # a private network this machine has no interface in: offered
    networks = netinfo.candidate_networks(ADDR_JSON, ROUTE_JSON, camera_hosts=hosts, hotspot_interface="wlan0")
    assert [n.cidr for n in networks if n.source == "cameras"] == ["10.20.30.0/24"]
    # Typed by hand, such a network can still be scanned.
    assert len(netinfo.expand_targets(["10.77.0.0/24"])) == 254


@pytest.mark.parametrize("target", ["10.9.8.1:554", "http://10.9.8.1", "10.9.8.1/", "1::2::3"])
def test_a_target_with_a_port_or_from_a_browser_is_not_called_ipv6(target):
    with pytest.raises(netinfo.TargetError) as refused:
        netinfo.expand_targets([target])
    assert "IPv4" not in str(refused.value)
    assert "not an address or a network" in str(refused.value) and "without a port" in str(refused.value)


@pytest.mark.parametrize("target", ["fe80::1", "::1", "2001:db8::/64", "2001:db8::5/128"])
def test_a_real_ipv6_target_is_refused_as_such(target):
    with pytest.raises(netinfo.TargetError) as refused:
        netinfo.expand_targets([target])
    assert str(refused.value) == "Only IPv4 addresses can be scanned."


def test_a_refused_target_is_repeated_without_a_login_and_cut_short():
    with pytest.raises(netinfo.TargetError) as refused:
        netinfo.expand_targets([f"rtsp://{USERNAME}:{PASSWORD}@10.9.8.1/stream" + "x" * 200])
    assert PASSWORD not in str(refused.value) and len(str(refused.value)) < 200
    with pytest.raises(netinfo.TargetError) as refused:
        netinfo.expand_targets(["10.9.8.300" + "0" * 200])
    assert "'10.9.8.300" in str(refused.value) and len(str(refused.value)) < 200     # no login: repeated, cut short


@pytest.mark.parametrize("password", ["Zx9/quiet", "Zx9@quiet", "Zx9 quiet", "Zx9,quiet;harbor", "Zx9:quiet"])
def test_no_part_of_a_pasted_login_is_repeated_whatever_the_password_holds(password):
    for target in (f"rtsp://{USERNAME}:{password}@10.9.8.1/x", f"{USERNAME}:{password}@10.9.8.1",
                   f"10.9.8.7, rtsp://{USERNAME}:{password}@10.9.8.1/x"):
        with pytest.raises(netinfo.TargetError) as refused:
            netinfo.expand_targets([target])
        text = str(refused.value)
        assert "not an address or a network" in text
        for piece in (USERNAME, password, "Zx9", "quiet", "harbor"):
            assert piece not in text, (target, text)
        # The page cuts what was typed at blanks, commas and semicolons before it sends it: the
        # pieces of a login then arrive as targets of their own, and none of them is repeated either.
        pieces = [piece for piece in re.split(r"[\s,;]+", target) if piece]
        with pytest.raises(netinfo.TargetError) as refused:
            netinfo.expand_targets(pieces)
        text = str(refused.value)
        assert "not an address or a network" in text
        for piece in (USERNAME, password, "Zx9", "quiet", "harbor"):
            assert piece not in text, (pieces, text)


# ── the sweep says when a host is settled ────────────────────────

def test_sweep_reports_a_host_as_settled_once_every_port_has_said_yes_or_no():
    settled = []
    with fakes.SilentHost() as listener:
        closed = fakes.free_port()
        result = discovery.tcp_sweep([HOST], [listener.port, closed], timeout=0.3, attempts=2,
                                     on_settled=settled.append)
    assert result.open_ports == {HOST: {listener.port}} and settled == [HOST]


def test_every_open_port_is_handed_over_before_the_host_is_reported_as_settled():
    """Whoever takes a settled host must find all its ports on it - also the one that answered last."""
    events = []
    state = discovery._SweepState(["10.9.8.20"], (80, 443, 554), lambda host, port: events.append(("found", port)),
                                  None, lambda host: events.append(("settled", host)))
    state.record("10.9.8.20", 80, discovery.OPEN)
    state.record("10.9.8.20", 443, discovery.CLOSED)
    state.record("10.9.8.20", 554, discovery.OPEN)                  # the last port to answer is an open one
    assert events == [("found", 80), ("found", 554), ("settled", "10.9.8.20")]
    # The same through a real sweep, whichever port answers last.
    events.clear()
    with fakes.SilentHost() as first, fakes.SilentHost() as second:
        discovery.tcp_sweep([HOST], [first.port, fakes.free_port(), second.port], timeout=0.3,
                            on_found=lambda host, port: events.append(("found", port)),
                            on_settled=lambda host: events.append(("settled", host)))
    assert sorted(events[:2]) == sorted([("found", first.port), ("found", second.port)])
    assert events[2:] == [("settled", HOST)]


def test_a_host_with_a_silent_port_is_settled_only_when_that_port_answers():
    settled = []
    state = discovery._SweepState(["10.9.8.20", "10.9.8.21"], (554, 80), None, None, settled.append)
    state.record("10.9.8.20", 554, discovery.OPEN)
    state.record("10.9.8.20", 80, discovery.SILENT)                 # may still be open on the next attempt
    state.record("10.9.8.21", 554, discovery.CLOSED)
    assert settled == []
    state.record("10.9.8.21", 80, discovery.CLOSED)
    assert settled == ["10.9.8.21"]
    state.record("10.9.8.20", 80, discovery.OPEN)                   # second attempt
    assert settled == ["10.9.8.21", "10.9.8.20"]
    assert state.result.hosts_checked == 2 and state.result.open_ports["10.9.8.20"] == {554, 80}


# ── a worker's result is taken only while the job is open ────────

def test_a_draft_is_taken_into_the_job_until_the_job_is_sealed():
    job = ScanJob("job", ScanRequest(), 30.0)
    device = job.add_device("10.9.8.5", "port-sweep")
    device.note_open_port(80)
    draft = device.draft()
    draft.kind, draft.vendor, draft.state, draft.message = "recorder", "hikvision", "read", "Recorder read."
    draft.channels.append(make_channel(1, "Gate", stream_path="/Streaming/Channels/101"))
    draft.notes.append("a note")
    assert device.channels == [] and device.notes == [] and device.state == "found"   # the draft is its own
    device.add_found_by("ws-discovery")                             # the scan learns more meanwhile
    assert job.take(device, draft) is True
    assert (device.kind, device.state, len(device.channels)) == ("recorder", "read", 1)
    assert device.found_by == ["port-sweep", "ws-discovery"]        # what the scan owns is not overwritten
    late = device.draft()
    late.channels, late.state = [], "error"
    job.seal()
    assert job.take(device, late) is False
    assert device.state == "read" and len(device.channels) == 1


# ══════════════════════════════════════════════════════════════════
#  Cases found in the second review
# ══════════════════════════════════════════════════════════════════

# ── one login try, kept where the login goes on the wire ─────────

_BARE_403 = (403, {"Content-Type": "text/html"}, b"<html>Forbidden</html>")


def _carried_login(fake):
    return [path for _method, path, carried in fake.requests if carried]


class _BareForbidden(fakes.FakeHikvisionCamera):
    """Gives its device information without a login; every request that carries a login gets a bare 403."""

    def answer(self, method, path, headers, body):
        if "Authorization" in headers:
            return _BARE_403
        return super().answer(method, path, headers, body)


@pytest.mark.parametrize("device_type", ["IPCamera", "NVR", "DVR"])
def test_a_login_the_device_neither_took_nor_refused_goes_out_once_inside_one_reader(device_type):
    with _BareForbidden(open_info=True, device_type=device_type) as web:
        device = Device(ip=HOST, http_port=web.port, vendor="hikvision")
        http = read(device, BAD)
        assert len(_carried_login(web)) == 1, web.requests           # not once per address the reader asks
        assert http.login_sent and not http.login_accepted and http.authenticated_failures == 0
        assert device.state == "unsupported" and device.login_label == BAD.label
        assert "once only" in device.message and WRONG_PASSWORD not in device.message


def test_onvif_stream_addresses_refused_in_unknown_words_get_the_login_once():
    """Three video sources; only the stream addresses want the token, and answer it with a fault no rule knows."""
    odd = fakes.soap_fault("ter:OperationProhibited", "Operation prohibited")
    open_calls = ("GetDeviceInformation", "GetCapabilities", "GetProfiles")
    with fakes.FakeOnvif(sources=3, open_calls=open_calls, bad_token_answer=odd) as camera:
        device = _onvif_device(camera)
        http = read(device, BAD)
        assert camera.calls.count("GetStreamUri") == 2               # asked without the token, then once with it
        assert camera.auth_failures == 1 and camera.auth_successes == 0
        assert http.login_sent and not http.login_accepted and http.authenticated_failures == 0
        assert device.state == "unsupported" and device.channels == []
        assert "once only" in device.message and WRONG_PASSWORD not in device.message


def test_dahua_login_answered_with_a_bare_403_goes_out_once():
    class OpenInfo(fakes.FakeDahua):
        def answer(self, method, path, headers, body):
            if "getSystemInfo" in path:
                return 200, {"Content-Type": "text/plain;charset=utf-8"}, self._text(path).encode("utf-8")
            if "Authorization" in headers:
                return _BARE_403
            return super().answer(method, path, headers, body)

    with OpenInfo() as web:
        device = Device(ip=HOST, http_port=web.port, vendor="dahua")
        http = read(device, BAD)
        assert len(_carried_login(web)) == 1, web.requests
        assert device.state == "unsupported" and "once only" in device.message
        assert http.authenticated_failures == 0


def test_the_rule_is_kept_by_spend_login_itself():
    http = DeviceHttp(HOST, login=GOOD)
    assert http.spend_login() is GOOD and http.login_sent
    with pytest.raises(LoginUnconfirmed):
        http.spend_login()                                          # sent, and neither taken nor refused
    http.confirm_login()
    assert http.spend_login() is GOOD and http.spend_login() is GOOD     # taken: as often as needed
    http.reject_login()
    with pytest.raises(LoginRejected):
        http.spend_login()


def test_a_login_that_was_taken_goes_out_as_often_as_the_reading_needs():
    """Every call of a normal read is: a request without the login, the device's 401, the signed request."""
    with fakes.FakeHikvisionRecorder() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="hikvision")
        http = read(device)
        signed = _carried_login(recorder)
        assert device.state == "read" and len(device.channels) == 5
        assert signed == [hikvision.DEVICE_INFO, hikvision.PROXY_CHANNELS, hikvision.PROXY_STATUS,
                          hikvision.STREAMING_CHANNELS]
        assert recorder.auth_successes == 4 and recorder.auth_failures == 0 and http.login_accepted
    with fakes.FakeOnvif(sources=3) as camera:
        device = _onvif_device(camera)
        http = read(device)
        assert device.state == "read" and len(device.channels) == 3
        assert camera.auth_successes == 6 and camera.auth_failures == 0      # 3 questions and 3 stream addresses
    with fakes.FakeDahua() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="dahua")
        read(device)
        assert device.state == "read" and recorder.auth_successes == 4 and recorder.auth_failures == 0


# ── a refused login shows as refused, wherever it was refused ────

def test_a_login_refused_on_a_later_address_is_reported_as_refused_not_as_read():
    with fakes.FakeHikvisionCamera(open_info=True) as camera:        # the first answer needs no login
        device = Device(ip=HOST, http_port=camera.port, vendor="hikvision")
        http = read(device, BAD)
        assert device.state == "login_rejected" and device.login_label == BAD.label
        assert camera.auth_failures == 1 and http.authenticated_failures == 1
        assert len(_carried_login(camera)) == 1


def test_a_dahua_login_refused_on_a_later_address_is_reported_as_refused():
    class OpenInfo(fakes.FakeDahua):
        def answer(self, method, path, headers, body):
            if "getSystemInfo" in path:
                return 200, {"Content-Type": "text/plain;charset=utf-8"}, self._text(path).encode("utf-8")
            return super().answer(method, path, headers, body)

    with OpenInfo() as recorder:
        device = Device(ip=HOST, http_port=recorder.port, vendor="dahua")
        http = read(device, BAD)
        assert device.state == "login_rejected" and device.channels == []
        assert recorder.auth_failures == 1 and http.authenticated_failures == 1


# ── a login that could not be put into a request was not sent ────

class _UnsignableDigest(fakes.FakeHttpDevice):
    """Asks for a Digest login in a variant that cannot be answered here."""

    server_name = "App-webs/"

    def __init__(self, challenge) -> None:
        super().__init__()
        self.challenge = challenge

    def answer(self, method, path, headers, body):
        return 401, {"WWW-Authenticate": self.challenge}, b""


@pytest.mark.parametrize("challenge", ['Digest realm="IP Camera", qop="auth-int", nonce="0a1b2c3d"',
                                       'Digest realm="IP Camera", algorithm=WHIRLPOOL, nonce="0a1b2c3d"'])
def test_a_digest_challenge_that_cannot_be_signed_does_not_count_as_a_sent_login(challenge):
    with _UnsignableDigest(challenge) as web, fakes.FakeRtsp() as video:
        with client(web.port) as http:
            with pytest.raises(Unsupported):
                http.get("/ISAPI/System/deviceInfo", auth=True)
            assert not http.login_sent and not http.login_unconfirmed
        device, http = _web_and_video(web, video, GOOD)
        assert _carried_login(web) == []                            # nothing with a login ever left for the web port
        # So the video port may still be asked, and the device is read there.
        assert device.state == "read" and video.auth_successes == 1 and video.auth_failures == 0
        assert [channel.stream_path for channel in device.channels] == ["/Streaming/Channels/101"]


# ── the discovery call: receive first, look later ────────────────

def test_discovery_answers_are_all_received_before_the_first_one_is_looked_at(monkeypatch):
    """Looking at an answer takes long; what waits on the socket meanwhile is what the kernel drops."""
    sockets, waiting_when_looked_at, told = [], [], []
    real_parse = discovery.parse_probe_matches

    def burst(probe_sockets, types, group, result):                 # in place of the probe: 40 answers at once
        sockets[:] = probe_sockets
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for number in range(40):
                sender.sendto(fakes.probe_match(f"http://{HOST}:{8000 + number}/onvif/device_service", SCOPES),
                              probe_sockets[0].getsockname())

    def parse(data, source_ip):
        waiting_when_looked_at.append(bool(select.select(sockets, [], [], 0)[0]))
        return real_parse(data, source_ip)

    monkeypatch.setattr(discovery, "_send_probe", burst)
    monkeypatch.setattr(discovery, "parse_probe_matches", parse)
    result = discovery.ws_discover([HOST], listen_sec=0.4, sends=1, on_found=told.append)
    assert waiting_when_looked_at == [False] * 40                   # nothing was left waiting while one was parsed
    assert len(result.found[HOST].xaddrs) == 40 and told == [result.found[HOST]]


def test_stored_answers_are_looked_at_only_after_a_quiet_moment(monkeypatch):
    """Answers arrive in a burst with tiny gaps; a gap is not yet the end of the burst."""
    class Clock:
        now = 100.0

        def monotonic(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr(discovery, "time", clock)
    result = discovery.DiscoveryResult()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        receiver.bind((HOST, 0))
        receiver.setblocking(False)
        selector = discovery.selectors.DefaultSelector()
        selector.register(receiver, discovery.selectors.EVENT_READ)
        answers = discovery._Answers(selector, result, None)
        for number in range(3):                                     # three answers, 5 ms apart
            sender.sendto(fakes.probe_match(f"http://{HOST}:{8000 + number}/onvif/device_service", SCOPES),
                          receiver.getsockname())
            answers.step(0.0)                                       # received ...
            clock.now += 0.005
            answers.step(0.0)                                       # ... and, with nothing waiting, still not looked at
            assert result.found == {} and answers.pending
        clock.now += 0.01                                           # 15 ms after the last one: not yet
        answers.step(0.0)
        assert result.found == {}
        clock.now += 0.006                                          # more than 20 ms of quiet
        answers.step(0.0)
        assert len(result.found[HOST].xaddrs) == 1                  # one at a time,
        sender.sendto(fakes.probe_match(f"http://{HOST}:9000/onvif/device_service", SCOPES), receiver.getsockname())
        answers.step(0.0)                                           # and a new arrival goes first again
        assert len(result.found[HOST].xaddrs) == 1
        answers.finish()
        selector.close()
    assert len(result.found[HOST].xaddrs) == 4


def test_stored_answers_are_bounded_and_an_exact_duplicate_is_kept_once():
    stored = discovery._Stored(max_count=3, max_bytes=100)
    stored.add("10.9.8.21", b"one")
    stored.add("10.9.8.21", b"one")                                 # the same bytes from the same sender
    stored.add("10.9.8.22", b"one")                                 # another sender: another answer
    assert len(stored) == 2 and not stored.full
    stored.add("10.9.8.21", b"two")
    assert stored.full                                              # by number
    assert stored.take() == ("10.9.8.21", b"one") and not stored.full
    stored.add("10.9.8.23", b"x" * 100)
    assert stored.full                                              # by bytes
    assert [stored.take(), stored.take(), stored.take()] == [("10.9.8.22", b"one"), ("10.9.8.21", b"two"),
                                                             ("10.9.8.23", b"x" * 100)]
    assert len(stored) == 0 and not stored.full


def test_a_full_store_is_worked_off_instead_of_growing():
    result = discovery.DiscoveryResult()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        receiver.bind((HOST, 0))
        receiver.setblocking(False)
        selector = discovery.selectors.DefaultSelector()
        selector.register(receiver, discovery.selectors.EVENT_READ)
        answers = discovery._Answers(selector, result, None)
        answers._stored = discovery._Stored(max_count=2)
        for number in range(5):
            sender.sendto(fakes.probe_match(f"http://{HOST}:{8000 + number}/onvif/device_service", SCOPES),
                          receiver.getsockname())
        answers.step(0.0)
        assert len(answers._stored) == 2                            # no more than may be stored were taken
        answers.step(0.0)                                           # full: one is looked at, though more are waiting
        assert len(answers._stored) == 1 and len(result.found[HOST].xaddrs) == 1
        for _ in range(200):
            answers.step(0.0)
            if not answers.pending and not select.select([receiver], [], [], 0)[0]:
                break
            time.sleep(0.001)
        selector.close()
    assert len(result.found[HOST].xaddrs) == 5                      # nothing was thrown away


# ── directed probes ──────────────────────────────────────────────

def test_a_directed_probe_is_answered_and_the_wait_ends_when_everybody_has_answered():
    told = []
    with fakes.FakeDiscoveryResponder(f"http://{HOST}:8000/onvif/device_service", SCOPES) as device:
        started = time.monotonic()
        result = discovery.ws_probe_hosts([HOST, HOST], wait_sec=3.0, on_found=told.append, port=device.port)
        took = time.monotonic() - started
        assert len(device.probes) == 1                              # one probe per host, however often it is named
    assert result.errors == [] and list(result.found) == [HOST] and told == [result.found[HOST]]
    assert result.found[HOST].hardware == "CAM-TEST-4MP"
    assert took < 1.5                                               # not the 3 s a silent device would be given
    message_id = parse_xml(device.probes[0]).find("Header/MessageID").text
    assert message_id.startswith("urn:uuid:") and b"NetworkVideoTransmitter" in device.probes[0]


def test_answers_to_directed_probes_are_looked_at_while_more_keep_coming():
    """They are waited for: a steady stream of answers must not put off the look at the first one."""
    told_at, probe_at = [], []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as device:
        device.bind((HOST, 0))
        device.settimeout(2.0)

        def answer_for_a_while():
            _probe, sender = device.recvfrom(65535)
            probe_at.append(time.monotonic())
            for number in range(40):                                # 0.4 s without a gap of 20 ms
                device.sendto(fakes.probe_match(f"http://{HOST}:{8000 + number}/onvif/device_service", SCOPES), sender)
                time.sleep(0.01)

        helper = threading.Thread(target=answer_for_a_while, daemon=True)
        helper.start()
        result = discovery.ws_probe_hosts([HOST], wait_sec=1.0, port=device.getsockname()[1],
                                          on_found=lambda _found: told_at.append(time.monotonic()))
        helper.join(2.0)
    assert len(told_at) == 1 and told_at[0] - probe_at[0] < 0.2, told_at[0] - probe_at[0]
    assert HOST in result.found


def test_a_silent_host_is_waited_for_and_no_longer():
    with fakes.FakeDiscoveryResponder("http://127.0.0.1/onvif/device_service", SCOPES, answer_from_probe=99) as device:
        started = time.monotonic()
        result = discovery.ws_probe_hosts([HOST], wait_sec=0.3, port=device.port)
        took = time.monotonic() - started
        assert len(device.probes) == 1
    assert result.found == {} and result.errors == [] and 0.3 <= took < 1.0


def test_an_answer_from_a_host_that_was_not_asked_does_not_count():
    """The probe goes to 127.0.0.1; the answer comes back from 127.0.0.2."""
    answered = threading.Event()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as asked, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
        asked.bind((HOST, 0))
        asked.settimeout(2.0)
        stranger.bind(("127.0.0.2", 0))

        def answer_from_elsewhere():
            _probe, sender = asked.recvfrom(65535)
            stranger.sendto(fakes.probe_match("http://127.0.0.2/onvif/device_service", SCOPES), sender)
            answered.set()

        helper = threading.Thread(target=answer_from_elsewhere, daemon=True)
        helper.start()
        result = discovery.ws_probe_hosts([HOST], wait_sec=0.4, port=asked.getsockname()[1])
        helper.join(2.0)
    assert answered.is_set() and result.found == {} and result.errors == []


def test_directed_probes_are_paced_and_take_hosts_as_they_come(monkeypatch):
    sent = []
    monkeypatch.setattr(discovery, "_send_directed",
                        lambda sock, host, port, result: sent.append((time.monotonic(), host, port)))

    def feed():                                                     # a list that is still being filled
        yield "10.9.8.21"
        for _ in range(3):
            yield None                                              # "none at the moment"
        for number in range(22, 32):
            yield f"10.9.8.{number}"
        yield "10.9.8.21"                                           # named again: not asked again

    started = time.monotonic()
    result = discovery.ws_probe_hosts(feed(), per_sec=50.0, wait_sec=0.2, port=3702)
    ended = time.monotonic()
    assert [host for _when, host, _port in sent] == [f"10.9.8.{number}" for number in range(21, 32)]
    assert {port for _when, _host, port in sent} == {3702}
    times = [when for when, _host, _port in sent]
    assert times[1] - times[0] >= 0.1                               # three times "none at the moment"
    gaps = [later - earlier for earlier, later in zip(times[1:], times[2:])]
    assert min(gaps) >= 0.019                                       # no faster than 50 a second
    assert ended - times[-1] >= 0.2 and ended - started < 3.0       # the last one asked gets its full time
    assert result.found == {}


def test_a_probe_that_cannot_be_sent_is_recorded_and_the_others_still_go_out(monkeypatch):
    class NoRouteToOne(socket.socket):
        def sendto(self, data, address):
            if address[0] == "10.9.8.66":
                raise OSError(errno.EHOSTUNREACH, "No route to host")
            return super().sendto(data, address)

    def open_socket():
        sock = NoRouteToOne(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((HOST, 0))
        sock.setblocking(False)
        return sock

    monkeypatch.setattr(discovery, "_open_direct_socket", open_socket)
    with fakes.FakeDiscoveryResponder(f"http://{HOST}:8000/onvif/device_service", SCOPES) as device:
        result = discovery.ws_probe_hosts(["10.9.8.66", "not-an-address", HOST], per_sec=400, wait_sec=0.5,
                                          port=device.port)
    assert HOST in result.found
    assert len(result.errors) == 2 and any("10.9.8.66" in text and "No route" in text for text in result.errors)
    assert any("not an IPv4 address" in text for text in result.errors)


def test_directed_probes_stop_when_cancelled_and_do_nothing_without_hosts():
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    assert discovery.ws_probe_hosts([HOST], wait_sec=3.0, cancel=cancel, port=fakes.free_port()).found == {}
    assert discovery.ws_probe_hosts([], wait_sec=3.0).found == {}
    assert time.monotonic() - started < 1.0


def test_directed_probes_end_at_their_deadline():
    with fakes.FakeDiscoveryResponder("http://127.0.0.1/onvif/device_service", SCOPES, answer_from_probe=99) as device:
        started = time.monotonic()
        discovery.ws_probe_hosts([HOST], wait_sec=3.0, deadline=started + 0.3, port=device.port)
        assert 0.3 <= time.monotonic() - started < 1.0              # not the 3 s the silent device was given
        assert len(device.probes) == 1
        discovery.ws_probe_hosts([HOST], wait_sec=3.0, deadline=time.monotonic() - 1.0, port=device.port)
        assert len(device.probes) == 1                              # past the deadline nobody is asked


# ── the sweep's pace and the machine's neighbour table ───────────

def test_the_size_of_the_neighbour_table_is_read_and_1024_is_assumed_when_it_cannot_be(tmp_path):
    path = tmp_path / "gc_thresh3"
    path.write_text("256\n")
    assert discovery.read_neighbour_limit(str(path)) == 256
    for unusable in ("", "many\n", "0\n", "-5\n"):
        path.write_text(unusable)
        assert discovery.read_neighbour_limit(str(path)) == 1024
    assert discovery.read_neighbour_limit(str(tmp_path / "missing")) == 1024


def test_the_sweep_goes_no_faster_than_the_neighbour_table_has_room_for(monkeypatch):
    assert discovery.onlink_pace(120, 1024) == pytest.approx(112.0)
    assert discovery.onlink_pace(120, 256) == pytest.approx(28.0)
    assert discovery.onlink_pace(50, 1024) == 50.0                  # the setting stays the upper limit
    assert discovery.onlink_pace(120, 10 ** 6) == 120.0             # a large table never makes it faster
    assert discovery.onlink_pace(120, 0) >= 1.0
    paces, table_reads = [], []

    def run_pass(connects, work, interval, stop, record):           # nothing is connected to in this test
        paces.append(1.0 / interval)
        return True, time.monotonic()

    def small_table():
        table_reads.append(1)
        return 256

    monkeypatch.setattr(discovery, "_run_pass", run_pass)
    onlink = ["10.9.8.0/24"]
    discovery.tcp_sweep(["10.9.8.20"], [80], hosts_per_sec=120, attempts=1, onlink_networks=onlink,
                        neighbour_limit=small_table)
    discovery.tcp_sweep(["10.9.8.20"], [80], hosts_per_sec=20, attempts=1, onlink_networks=onlink,
                        neighbour_limit=small_table)
    # Behind a router no address of the sweep lands in this machine's table: it is not read, the pace not lowered.
    discovery.tcp_sweep(["10.9.8.20"], [80], hosts_per_sec=120, attempts=1, neighbour_limit=small_table)
    assert paces == pytest.approx([28.0, 20.0, 120.0]) and len(table_reads) == 2


# ══════════════════════════════════════════════════════════════════
#  Cases found in the third review
# ══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("page", [b"<html><body>Forbidden</body></html>", b"<error><text>Bad Request</text></error>"])
def test_onvif_token_answered_with_an_error_page_is_not_taken_for_an_accepted_login(page):
    """An error status with a well-formed page that is no SOAP fault says nothing about the login."""
    with fakes.FakeOnvif(sources=3, bad_token_answer=page) as camera, fakes.FakeRtsp() as video:
        device = _onvif_device(camera)
        device.rtsp_port = video.port
        http = read(device, BAD)
        assert camera.auth_failures == 1                            # the token went out once, not once per question
        assert _carried_login(video) == []                          # and the login not to the video port as well
        assert http.login_sent and not http.login_accepted and http.authenticated_failures == 0
        assert device.state == "unsupported" and WRONG_PASSWORD not in device.message


# Words outside Latin-1, which is all an HTTP header line can carry.
_WIDE_USER, _WIDE_PASSWORD = "оператор", "пароль"


@pytest.mark.parametrize("username, password", [(_WIDE_USER, _WIDE_PASSWORD), (_WIDE_USER, PASSWORD)])
def test_a_login_that_cannot_be_written_into_a_header_does_not_count_as_sent(username, password):
    login = Login("typed login", username, password)
    with fakes.FakeHikvisionRecorder() as web, fakes.FakeRtsp(username=username, password=password) as video:
        with client(web.port, login=login) as http:
            with pytest.raises(Unsupported):
                http.get("/ISAPI/System/deviceInfo", auth=True)
            assert not http.login_sent and not http.login_unconfirmed
        device, http = _web_and_video(web, video, login)
        assert _carried_login(web) == []
        # Nothing was sent, so the video port (its login lines are UTF-8) is still asked.
        assert len(_carried_login(video)) == 1 and device.state != "error", device.message
        assert "UnicodeEncodeError" not in device.message
    for basic_login in (login, Login("typed login", USERNAME, _WIDE_PASSWORD)):      # Basic carries the password too
        with fakes.FakeBasicDevice() as web, client(web.port, login=basic_login) as http:
            with pytest.raises(Unsupported):
                http.get("/anything", auth=True)
            assert not http.login_sent and _carried_login(web) == []


def test_a_digest_login_whose_password_alone_is_outside_latin_1_is_still_sent():
    """Digest puts only the user name into the header; the password is hashed."""
    with fakes.FakeHikvisionRecorder(password=_WIDE_PASSWORD) as web:
        with client(web.port, login=Login("typed login", USERNAME, _WIDE_PASSWORD)) as http:
            assert http.get("/ISAPI/System/deviceInfo", auth=True).status == 200
            assert http.login_accepted and web.auth_successes == 1
