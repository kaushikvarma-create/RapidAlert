"""Network ports and addresses come from the settings or from the machine, not from the code."""
from __future__ import annotations

import asyncio
import types

import pytest

from backend.services import network_service as ns
from backend.services import watchdog_emailer as we


def _network(monkeypatch, wired="", wifi="", links=()):
    monkeypatch.setattr(ns.NetworkService, "_auto_detect_interfaces", lambda self: None)
    monkeypatch.setattr(ns.NetworkService, "_get_sysfs_carrier", lambda self, name: name in links)
    net = types.SimpleNamespace(ethernet_interface=wired, wifi_interface=wifi, hotspot_ssid="Test", hotspot_password="x",
                                hotspot_mode="auto", wifi_client_ssid="")
    manager = types.SimpleNamespace(get=lambda: types.SimpleNamespace(network=net))
    return ns.NetworkService(config_manager=manager, dashboard_port=7123)


@pytest.mark.parametrize("named, present, links, expected", [
    ("eth7", ["eth0", "eth7"], ["eth0"], "eth7"),       # the settings decide
    ("eth7", ["eth1", "eth0"], ["eth1"], "eth1"),       # not on this machine: the one with a link
    ("eth7", ["eth1", "eth0"], [], "eth0"),
    ("eth7", [], [], "eth7"),
])
def test_the_interface_is_the_one_in_the_settings_or_one_that_exists(monkeypatch, named, present, links, expected):
    service = _network(monkeypatch, wired=named, links=links)
    assert service.eth_interface == named
    assert service._pick(service.eth_interface, present) == expected


def test_the_hotspot_address_is_the_one_it_really_has(monkeypatch):
    service = _network(monkeypatch, wired="eth0", wifi="wl0")
    service.hotspot_profile_name = "Test"
    state = {"line": "wl0:wifi:connected:Test"}

    async def run(*args, **_kw):
        return (0, state["line"], "") if "DEVICE,TYPE,STATE,CONNECTION" in args else (0, "enabled", "")

    async def info(name):
        return {"ip": "172.16.8.1" if name == "wl0" else None}

    async def clients():
        return 0
    monkeypatch.setattr(service, "_run_cmd", run)
    monkeypatch.setattr(service, "_get_ip_info", info)
    monkeypatch.setattr(service, "_get_connected_hotspot_clients", clients)
    shown = asyncio.run(service.get_status())
    assert shown["hotspot"]["ip"] == "172.16.8.1" and shown["hotspot"]["access_url"] == "http://172.16.8.1:7123"
    state["line"] = "wl0:wifi:connected:Office"          # a Wi-Fi client now: its address is not the hotspot's
    assert asyncio.run(service.get_status())["hotspot"]["ip"] == ns.NetworkService.HOTSPOT_DEFAULT_IP


def test_mails_link_to_this_machine(monkeypatch, tmp_path):
    (tmp_path / "s.json").write_text('{"dashboard_port": 7123}')
    mailer = we.WatchdogEmailer(db_path=tmp_path / "t.db", config_path=tmp_path / "s.json")
    monkeypatch.setattr("backend.core.net.own_address", lambda: "172.16.4.2")
    assert mailer._dashboard_url() == "http://172.16.4.2:7123"
    assert "href='http://localhost" not in open(we.__file__, encoding="utf-8").read()
