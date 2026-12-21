"""Dahua and its rebrands (CP Plus and others), through the device's CGI interface.

The answers are lines of key=value text. They are decoded as UTF-8: channel
titles are often written in the local language.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

from backend.scanner.http import (
    DeviceHttp,
    HttpError,
    HttpReply,
    LoginRejected,
    LoginUnconfirmed,
    ScanCancelled,
    Unsupported,
)
from backend.scanner.models import (
    KIND_CAMERA,
    KIND_RECORDER,
    STATE_READ,
    VENDOR_DAHUA,
    Device,
    Identity,
    ScanContext,
    make_channel,
)

SYSTEM_INFO = "/cgi-bin/magicBox.cgi?action=getSystemInfo"
DEVICE_TYPE = "/cgi-bin/magicBox.cgi?action=getDeviceType"
MACHINE_NAME = "/cgi-bin/magicBox.cgi?action=getMachineName"
CHANNEL_TITLES = "/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle"

_REALM_MARKS = re.compile(r"^(login to |dahua|dh_)", re.IGNORECASE)
_TITLE_KEY = re.compile(r"^table\.ChannelTitle\[(\d+)\]\.Name$")
_RECORDER_WORDS = ("nvr", "dvr", "xvr", "hcvr", "hdvr")


def parse_pairs(text: str) -> Dict[str, str]:
    """key=value lines -> dict. A value keeps every '=' after the first; blank ends are trimmed."""
    pairs: Dict[str, str] = {}
    for line in text.splitlines():
        key, found, value = line.partition("=")
        if found and key.strip():
            pairs[key.strip()] = value.strip()
    return pairs


# ── identify (no login) ──────────────────────────────────────────

def identify(http: DeviceHttp) -> Optional[Identity]:
    """One request without a login to a Dahua-only address; None when this is not a Dahua device."""
    reply = http.get(DEVICE_TYPE)
    server = reply.header("server")
    if reply.status == 200:
        model = parse_pairs(reply.text()).get("type", "")
        if not model:
            return None
        return Identity(vendor=VENDOR_DAHUA, needs_login=False, model=model, kind=_kind_of(model, 0),
                        server=server, evidence="device type without login")
    realm = reply.challenge.realm
    if reply.status == 401 and _REALM_MARKS.match(realm):
        return Identity(vendor=VENDOR_DAHUA, needs_login=True, realm=realm, server=server, evidence="login realm")
    return None


def _kind_of(model: str, channel_count: int) -> str:
    lowered = model.lower()
    if channel_count > 1 or any(word in lowered for word in _RECORDER_WORDS):
        return KIND_RECORDER
    return KIND_CAMERA


# ── read (with login) ────────────────────────────────────────────

def read(device: Device, http: DeviceHttp, ctx: ScanContext) -> None:
    """Fill the device from its CGI answers. Raises HttpError kinds; the caller turns them into a state."""
    info = _required_pairs(http, SYSTEM_INFO)
    missing: List[str] = []
    device.vendor = VENDOR_DAHUA
    device.serial = info.get("serialNumber", "")
    model = _optional_pairs(device, http, DEVICE_TYPE, "device type", missing).get("type", "")
    device.model = model or info.get("deviceType", "") or device.model
    device.set_name(_optional_pairs(device, http, MACHINE_NAME, "device name", missing).get("name", ""))
    titles = _channel_titles(_optional_pairs(device, http, CHANNEL_TITLES, "channel names", missing))
    device.kind = _kind_of(device.model, len(titles))
    if not titles:
        # A camera without a title list still has its one picture.
        titles = {1: device.name}
    device.channels = [
        # Index 0 in the list is channel 1. Whether a channel is online is not part of this answer.
        make_channel(number, titles[number], device.model,
                     online=True if device.kind == KIND_CAMERA else None,
                     stream_path=f"/cam/realmonitor?channel={number}&subtype=0")
        for number in sorted(titles)
    ]
    device.set_state(STATE_READ, _summary(device, missing))


def _pairs_of(reply: HttpReply) -> Optional[Dict[str, str]]:
    if reply.status != 200:
        return None
    pairs = parse_pairs(reply.text())
    return pairs or None


def _required_pairs(http: DeviceHttp, path: str) -> Dict[str, str]:
    reply = http.get(path, auth=True)
    pairs = _pairs_of(reply)
    if pairs is None:
        raise Unsupported(f"The device did not give its system information (HTTP {reply.status}).")
    return pairs


def _optional_pairs(device: Device, http: DeviceHttp, path: str, what: str, missing: List[str]) -> Dict[str, str]:
    """An answer the result can do without; a failure is written on the device and named in the message."""
    try:
        reply = http.get(path, auth=True)
    except (ScanCancelled, LoginRejected, LoginUnconfirmed):
        # These end the read; they are not "an answer that is missing". A cancelled scan stops.
        # A refused login must show as refused, also when the first answers needed no login.
        # And a login the device neither took nor refused is not sent to it once more.
        raise
    except HttpError as exc:
        why = str(exc)
    else:
        pairs = _pairs_of(reply)
        if pairs is not None:
            return pairs
        why = f"HTTP {reply.status}"
    device.note(f"{what}: {why}")
    missing.append(what)
    return {}


def _channel_titles(pairs: Dict[str, str]) -> Dict[int, str]:
    """channel number -> title."""
    titles: Dict[int, str] = {}
    for key, value in pairs.items():
        matched = _TITLE_KEY.match(key)
        if matched:
            titles[int(matched.group(1)) + 1] = value
    return titles


def _summary(device: Device, missing: List[str]) -> str:
    if device.kind == KIND_RECORDER:
        total = len(device.channels)
        text = f"Recorder read: {total} channel{'s' if total != 1 else ''}."
    else:
        text = "Camera read."
    if missing:
        text += " Could not be read: " + ", ".join(missing) + "."
    return text
