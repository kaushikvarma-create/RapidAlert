"""Hikvision and its rebrands, through the device's own ISAPI interface.

identify() uses no login. read() asks, with the login:
  device information -> for a recorder its channels, which of them are
  online, and the stream formats; for a single camera its own name.

Answers are XML with a default namespace that differs between firmware
generations, so they are parsed properly (xmlutil) and never with patterns.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

from backend.scanner import naming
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
    VENDOR_HIKVISION,
    Channel,
    Device,
    Identity,
    ScanContext,
    make_channel,
)
from backend.scanner.xmlutil import deep_text, every, first, parse_xml

DEVICE_INFO = "/ISAPI/System/deviceInfo"
PROXY_CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
PROXY_STATUS = "/ISAPI/ContentMgmt/InputProxy/channels/status"
STREAMING_CHANNELS = "/ISAPI/Streaming/channels"
VIDEO_INPUTS = "/ISAPI/System/Video/inputs/channels"

_SERVER_MARKS = ("app-webs", "dnvrs-webs", "dvrdvs-webs", "hikvision")
_BODY_MARKS = ("hikvision.com/ver", "isapi.org/ver", "std-cgi.com/ver", "<usercheck", "<responsestatus")
_REALM_MARKS = re.compile(r"^(i?ds-|ip ?camera|ip ?dome|hikvision)", re.IGNORECASE)
_RECORDER_MODEL = re.compile(r"(nvr|dvr)|^i?ds-[789]\d", re.IGNORECASE)
_OTHER_MAKER_REALM = re.compile(r"^login to ", re.IGNORECASE)      # how Dahua devices name their realm


# ── identify (no login) ──────────────────────────────────────────

def identify(http: DeviceHttp) -> Optional[Identity]:
    """One request without a login to the device-information address; None when this is not a Hikvision device."""
    reply = http.get(DEVICE_INFO)
    server = reply.header("server")
    if reply.status == 200:
        info = first(parse_xml(reply.body), "DeviceInfo")
        if info is None:
            return None                       # some web servers answer every address with their start page
        model = deep_text(info, "model")
        return Identity(vendor=VENDOR_HIKVISION, needs_login=False, sure=True, model=model, server=server,
                        kind=_kind_of(deep_text(info, "deviceType"), model), evidence="device information without login")
    if reply.status != 401:
        return None
    challenge = reply.challenge
    if _OTHER_MAKER_REALM.match(challenge.realm):
        return None
    mark = _mark_of(reply, challenge.realm)
    return Identity(vendor=VENDOR_HIKVISION, needs_login=True, sure=bool(mark), realm=challenge.realm,
                    server=server, evidence=mark or "asks for a login at the Hikvision address")


def _mark_of(reply: HttpReply, realm: str) -> str:
    """Which sign says Hikvision; '' when the only sign is that the address exists and wants a login."""
    server = reply.header("server").lower()
    if any(mark in server for mark in _SERVER_MARKS):
        return "web server name"
    body = reply.body[:4096].decode("utf-8", errors="replace").lower()
    if any(mark in body for mark in _BODY_MARKS):
        return "answer format"
    if _REALM_MARKS.match(realm):
        return "login realm"
    return ""


def _kind_of(device_type: str, model: str = "") -> str:
    """NVR, DVR, HDVR ... are recorders; everything else with a picture is a camera.

    A device that does not state its type is judged by its model number.
    """
    if device_type.strip():
        return KIND_RECORDER if "vr" in device_type.lower() else KIND_CAMERA
    return KIND_RECORDER if _RECORDER_MODEL.search(model or "") else KIND_CAMERA


# ── read (with login) ────────────────────────────────────────────

def read(device: Device, http: DeviceHttp, ctx: ScanContext) -> None:
    """Fill the device from its ISAPI answers. Raises HttpError kinds; the caller turns them into a state."""
    info = _device_info(http)
    device.vendor = VENDOR_HIKVISION
    device.model = deep_text(info, "model") or device.model
    device.serial = deep_text(info, "serialNumber")
    device.mac = deep_text(info, "macAddress")
    device.set_name(deep_text(info, "deviceName"))
    device_type = deep_text(info, "deviceType")
    device.kind = _kind_of(device_type, device.model)
    missing: List[str] = []
    if device.kind == KIND_RECORDER:
        _read_recorder(device, http, device_type.strip().upper() == "NVR", missing)
    else:
        _read_camera(device, http)
    _add_stream_formats(device, http, missing)
    device.set_state(STATE_READ, _summary(device, missing))


def _device_info(http: DeviceHttp) -> ET.Element:
    reply = http.get(DEVICE_INFO, auth=True)
    info = first(parse_xml(reply.body), "DeviceInfo") if reply.status == 200 else None
    if info is None:
        raise Unsupported(f"The device did not give its device information (HTTP {reply.status}).")
    return info


def _optional_xml(device: Device, http: DeviceHttp, path: str, what: str,
                  missing: Optional[List[str]] = None) -> Optional[ET.Element]:
    """An answer the result can do without. A failure is written on the device, not hidden.

    `missing` collects what the operator should be told is absent; leave it
    out for an answer that many devices rightly do not have.
    """
    try:
        reply = http.get(path, auth=True)
    except (ScanCancelled, LoginRejected, LoginUnconfirmed):
        # These end the read; they are not "an answer that is missing". A cancelled scan stops.
        # A refused login must show as refused, also when the first answers needed no login.
        # And a login the device neither took nor refused is not sent to it once more.
        raise
    except HttpError as exc:
        _missed(device, what, str(exc), missing)
        return None
    if reply.status != 200:
        _missed(device, what, f"HTTP {reply.status}", missing)
        return None
    root = parse_xml(reply.body)
    if root is None:
        _missed(device, what, "the answer was not readable", missing)
    return root


def _missed(device: Device, what: str, why: str, missing: Optional[List[str]]) -> None:
    device.note(f"{what}: {why}")
    if missing is not None and what not in missing:
        missing.append(what)


def _number(text: str) -> Optional[int]:
    try:
        return int(text.strip())
    except (AttributeError, ValueError):
        return None


def _read_recorder(device: Device, http: DeviceHttp, plain_nvr: bool, missing: List[str]) -> None:
    """Channels of a recorder: network cameras (InputProxy) and, on a DVR, its analogue inputs."""
    reply = http.get(PROXY_CHANNELS, auth=True)
    root = parse_xml(reply.body) if reply.status == 200 else None
    if root is None:
        device.note(f"channel list: HTTP {reply.status}")
    channels: Dict[int, Channel] = {}
    if root is not None:
        status = _proxy_status(_optional_xml(device, http, PROXY_STATUS, "which channels are online", missing))
    else:
        status = {}
    for item in every(root, "InputProxyChannel"):
        channel = _proxy_channel(item, status, device.model)
        if channel is not None:
            channels.setdefault(channel.number, channel)
    if not plain_nvr or not channels:
        # A DVR has analogue inputs, listed elsewhere. A pure NVR answers
        # this with "not supported", so it is not asked.
        for channel in _video_inputs(_optional_xml(device, http, VIDEO_INPUTS, "video inputs"), device.model):
            channels.setdefault(channel.number, channel)
    if root is None and not channels:
        raise Unsupported(f"The recorder did not give its channel list (HTTP {reply.status}).")
    device.channels = [channels[number] for number in sorted(channels)]


def _proxy_status(root: Optional[ET.Element]) -> Dict[int, ET.Element]:
    found: Dict[int, ET.Element] = {}
    for item in every(root, "InputProxyChannelStatus"):
        number = _number(item.findtext("id") or "")
        if number is not None:
            found[number] = item
    return found


def _main_stream_id(number: int, status: Optional[ET.Element]) -> int:
    """The stream id of a channel's main stream: the one the recorder lists that ends in 01, else N01."""
    for item in every(status, "streamingProxyChannelId"):
        stream_id = _number(item.text or "")
        if stream_id is not None and stream_id % 100 == 1:
            return stream_id
    return number * 100 + 1


def _proxy_channel(item: ET.Element, status: Dict[int, ET.Element], recorder_model: str) -> Optional[Channel]:
    number = _number(item.findtext("id") or "")
    if number is None:
        return None
    state = status.get(number)
    online_text = (state.findtext("online") or "").strip().lower() if state is not None else ""
    online = {"true": True, "false": False}.get(online_text)
    stream_id = _main_stream_id(number, state)
    source = item.find("sourceInputPortDescriptor")
    camera_ip = (source.findtext("ipAddress") or "").strip() if source is not None else ""
    camera_model = (source.findtext("model") or "").strip() if source is not None else ""
    # On a recorder that also has analogue inputs the network channels are
    # counted after them; the stream id carries the number the recorder uses.
    return make_channel(stream_id // 100, item.findtext("name") or "", camera_model or recorder_model,
                        online=online, stream_path=f"/Streaming/Channels/{stream_id}", camera_ip=camera_ip or None)


def _video_inputs(root: Optional[ET.Element], model: str) -> List[Channel]:
    """Analogue inputs of a DVR, or the picture(s) of a camera."""
    found: List[Channel] = []
    for item in every(root, "VideoInputChannel"):
        number = _number(item.findtext("id") or "")
        if number is None:
            continue
        enabled = (item.findtext("videoInputEnabled") or "").strip().lower()
        found.append(make_channel(number, item.findtext("name") or "", model,
                                  online={"true": True, "false": False}.get(enabled),
                                  stream_path=f"/Streaming/Channels/{number}01"))
    return found


def _read_camera(device: Device, http: DeviceHttp) -> None:
    """A single camera: one channel per picture, named after the channel name or else the device name."""
    channels = _video_inputs(_optional_xml(device, http, VIDEO_INPUTS, "video inputs"), device.model)
    if not channels:
        channels = [make_channel(1, None, stream_path="/Streaming/Channels/101")]
    for channel in channels:
        channel.online = True if channel.online is None else channel.online      # it answered: it is there
        if channel.name_source != naming.NAME_FROM_DEVICE and device.name_source == naming.NAME_FROM_DEVICE:
            # The picture has only its factory name but the camera itself was named.
            channel.name, channel.name_source = device.name, device.name_source
        elif channel.name_source == naming.NAME_NONE:
            channel.name, channel.name_source = device.name, device.name_source
    device.channels = channels


def _add_stream_formats(device: Device, http: DeviceHttp, missing: List[str]) -> None:
    """Codec and picture size of each channel's main stream. Nice to have: a failure is noted, not fatal."""
    if not device.channels:
        return
    root = _optional_xml(device, http, STREAMING_CHANNELS, "stream formats", missing)
    formats: Dict[str, ET.Element] = {}
    for item in every(root, "StreamingChannel"):
        formats.setdefault((item.findtext("id") or "").strip(), item)
    for channel in device.channels:
        entry = formats.get(channel.stream_path.rsplit("/", 1)[-1])
        if entry is None:
            continue
        channel.codec = deep_text(entry, "videoCodecType")
        width, height = deep_text(entry, "videoResolutionWidth"), deep_text(entry, "videoResolutionHeight")
        channel.resolution = f"{width}x{height}" if width and height else ""


def _summary(device: Device, missing: List[str]) -> str:
    if device.kind != KIND_RECORDER:
        text = "Camera read."
    else:
        total = len(device.channels)
        online = sum(1 for channel in device.channels if channel.online is True)
        offline = sum(1 for channel in device.channels if channel.online is False)
        text = f"Recorder read: {total} channel{'s' if total != 1 else ''}"
        if online or offline:
            text += f", {online} online, {offline} offline"
        text += "."
    if missing:
        text += " Could not be read: " + ", ".join(missing) + "."
    return text
