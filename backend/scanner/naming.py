"""Camera names: what is a real name, what is a factory default, and what to suggest.

Also the one place that decides whether a stream found by a scan is the same
stream as an already configured camera.
"""
from __future__ import annotations

import re
import unicodedata
import urllib.parse
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Set, Tuple, Union

MAX_NAME_LENGTH = 64
FALLBACK_NAME = "Camera"
DEFAULT_RTSP_PORT = 554

NAME_FROM_DEVICE = "device"
NAME_DEFAULT = "default"
NAME_NONE = "none"

# models.KIND_RECORDER. That module imports this one, so the word is repeated here.
_RECORDER_KIND = "recorder"
# A model number this short ("C6N", "IPC") is too easily part of an ordinary word.
_MIN_MODEL_IN_NAME = 4

# Names a device carries when nobody has named it. Compared after lower-casing
# and with spaces, '-', '_' and '.' removed, so "IP Camera 01", "IPCamera01"
# and "ip-camera_01" are the same thing.
_DEFAULT_PATTERNS = (
    re.compile(r"^(ip)?cam(era)?\d*$"),
    re.compile(r"^ipc\d*$"),
    re.compile(r"^ip(speed)?dome\d*$"),
    re.compile(r"^ch(annel)?\d+$"),
    re.compile(r"^(embedded)?net(work)?(dvr|nvr|videorecorder)$"),
    re.compile(r"^(nvr|dvr|xvr|hvr)\d*$"),
    re.compile(r"^(video|stream|input|profile)\d*$"),
)

_QUERY_LOGIN_KEYS = {"user", "username", "usr", "login", "pwd", "pass", "passwd", "password"}


def _squash(text: str) -> str:
    """Lower-case with separators removed, for comparing names loosely."""
    return re.sub(r"[\s\-_.]+", "", text or "").casefold()


def config_name(display: Optional[str]) -> str:
    """Turn a name as shown on a device into a name the configuration accepts.

    Letters and digits (any alphabet) are kept, so are '_' and '-'; a run of
    spaces becomes one '_'; everything else is dropped. Never returns an empty
    string.

    Vowel signs and other combining marks are kept when they follow a kept
    letter. They are not "letters" to str.isalnum(), but in many scripts
    (Devanagari, Tamil, Arabic, Thai ...) a word without them is a different
    word, or none.
    """
    kept = []
    after_letter = False                      # the last kept character can carry a combining mark
    for char in (display or "").strip():
        if char.isspace():
            kept.append("_")
            after_letter = False
        elif char.isalnum():
            kept.append(char)
            after_letter = True
        elif char in "_-":
            kept.append(char)
            after_letter = False
        elif after_letter and unicodedata.category(char).startswith("M"):
            kept.append(char)
        else:
            after_letter = False
    name = re.sub(r"_{2,}", "_", "".join(kept)).strip("_-")
    name = name[:MAX_NAME_LENGTH].strip("_-")
    return name or FALLBACK_NAME


def _model_inside(name: str, model: str) -> bool:
    """True when the model number stands in the name as a whole: "HIKVISION DS-2CD10-I" holds "DS-2CD10-I".

    Between the parts of the model any separator may stand, or none, as in
    the loose comparison of names. But the model must not run on into other
    letters or digits: "Gate cam 12" does not hold the model "CAM1".
    """
    parts = [re.escape(part) for part in re.split(r"[\s\-_.]+", model.casefold()) if part]
    if not parts:
        return False
    pattern = r"(?<![^\W_])" + r"[\s\-_.]*".join(parts) + r"(?![^\W_])"
    return re.search(pattern, name.casefold()) is not None


def _names_only_the_model(name: str, model: Optional[str]) -> bool:
    """True when the name is the model number, alone or with the maker's name around it.

    Devices that were never named announce themselves as "<MAKER> <model>".
    Only a model number proper counts for that: one that is short or has no
    digit ("IPC", "Speed Dome") is too easily part of a name somebody gave.
    """
    squashed_model = _squash(model or "")
    if not squashed_model:
        return False
    if _squash(name) == squashed_model:
        return True
    if len(squashed_model) < _MIN_MODEL_IN_NAME or not any(char.isdigit() for char in squashed_model):
        return False
    return _model_inside(name, model or "")


def is_default_name(name: Optional[str], model: Optional[str] = "") -> bool:
    """True when the name tells an operator nothing: empty, a factory default, or just the model."""
    squashed = _squash(name or "")
    if not squashed:
        return True
    if _names_only_the_model(name or "", model):
        return True
    return any(pattern.match(squashed) for pattern in _DEFAULT_PATTERNS)


def name_source(name: Optional[str], model: Optional[str] = "") -> str:
    """'none' when the device was never asked or has no name field (None),
    'default' for an empty or factory name, 'device' for a name somebody gave it."""
    if name is None:
        return NAME_NONE
    return NAME_DEFAULT if is_default_name(name, model) else NAME_FROM_DEVICE


class TakenNames:
    """The names that are in use, compared the way the system that takes the cameras compares them.

    Without regard to upper and lower case: two cameras whose names differ
    only by case are one mistake away from being mixed up. And, when the
    system gives a `name_key`, by that key too: names with the same key
    cannot both be cameras there (they would share one live-view address),
    so a suggestion with a taken key would be refused when it is added.
    """

    def __init__(self, names: Iterable[str] = (), name_key: Optional[Callable[[str], str]] = None) -> None:
        self._name_key = name_key
        self._folded: Set[str] = set()
        self._keys: Set[str] = set()
        for name in names or ():
            self.add(str(name))

    def add(self, name: str) -> None:
        self._folded.add(name.casefold())
        if self._name_key is not None:
            self._keys.add(self._name_key(name))

    def __contains__(self, name: str) -> bool:
        if name.casefold() in self._folded:
            return True
        return self._name_key is not None and self._name_key(name) in self._keys


def unique_name(base: str, taken: Union[Iterable[str], TakenNames],
                name_key: Optional[Callable[[str], str]] = None) -> str:
    """base, or base_2, base_3 ... - the first that is not taken (see TakenNames for what "taken" means)."""
    used = taken if isinstance(taken, TakenNames) else TakenNames(taken, name_key)
    base = config_name(base)
    if base not in used:
        return base
    number = 2
    while True:
        suffix = f"_{number}"
        candidate = base[: MAX_NAME_LENGTH - len(suffix)] + suffix
        if candidate not in used:
            return candidate
        number += 1


def fallback_name(prefix: Optional[str], channel_number: int, recorder_mark: str = "") -> str:
    """<RECORDER-OR-MODEL>_CH<nn> for a channel nobody has named.

    With a `recorder_mark` (see _recorder_marks) the name is
    <RECORDER-OR-MODEL>_<mark>_CH<nn>, so that it tells which recorder.
    A long recorder name is cut, never the mark or the channel number.
    """
    middle = f"_{recorder_mark}" if recorder_mark else ""
    tail = f"{middle}_CH{max(int(channel_number), 0):02d}"
    return config_name(prefix)[: MAX_NAME_LENGTH - len(tail)].rstrip("_-") + tail


# ── Same stream or not ───────────────────────────────────────────

_HIKVISION_CHANNEL = re.compile(r"^/(?:isapi/)?streaming/channels/(\d+)\d\d(?:\?.*)?$")


def _normal_path(path: Optional[str]) -> str:
    """One spelling for a stream path however it was percent-encoded.

    The path is decoded, lower-cased (recorders answer to either case and a
    false "already added" costs less than a camera added twice), given a
    leading '/', and its query is sorted with any login fields dropped.
    """
    raw = (path or "").strip()
    route, _, query = raw.partition("?")
    route = urllib.parse.unquote(route).casefold()
    route = "/" + route.strip("/")
    pairs = []
    for key, value in urllib.parse.parse_qsl(query, keep_blank_values=True):
        if key.casefold() in _QUERY_LOGIN_KEYS:
            continue
        pairs.append((key.casefold(), value))
    if not pairs:
        return route
    return route + "?" + "&".join(f"{key}={value}" for key, value in sorted(pairs))


def stream_key(host: Optional[str], port: Any, path: Optional[str]) -> Tuple[str, int, str]:
    """(host, port, path) in one normal form; equal keys mean the same stream."""
    try:
        port_number = int(port) if port not in (None, "") else DEFAULT_RTSP_PORT
    except (TypeError, ValueError):
        port_number = DEFAULT_RTSP_PORT
    return (_normal_host(host), port_number, _normal_path(path))


def camera_key(host: Optional[str], port: Any, path: Optional[str]) -> Tuple[str, int, str]:
    """As stream_key, but the main and the second stream of one recorder channel give the same key.

    Hikvision writes them as Channels/101 and Channels/102, Dahua as subtype=0 and subtype=1. They
    show the same camera, so adding the second one would watch it twice.
    """
    name, number, route = stream_key(host, port, path)
    hikvision = _HIKVISION_CHANNEL.match(route)
    if hikvision:
        return name, number, f"/streaming/channels/{hikvision.group(1)}"
    base, mark, query = route.partition("?")
    if mark and base == "/cam/realmonitor":
        route = base + "?" + "&".join(part for part in query.split("&") if not part.startswith("subtype="))
    return name, number, route


def same_stream(first: Tuple[Optional[str], Any, Optional[str]], second: Tuple[Optional[str], Any, Optional[str]]) -> bool:
    """True when two (host, port, path) triples name the same stream."""
    return stream_key(*first) == stream_key(*second)


def known_camera_index(known_cameras: Iterable[Mapping[str, Any]]) -> Dict[Tuple[str, int, str], str]:
    """stream key -> camera name, for the cameras that are already configured."""
    index: Dict[Tuple[str, int, str], str] = {}
    for camera in known_cameras or ():
        name = str(camera.get("name") or "")
        host = camera.get("host")
        if not name or not host:
            continue
        index.setdefault(stream_key(str(host), camera.get("port"), str(camera.get("path") or "")), name)
    return index


def _normal_host(host: Optional[str]) -> str:
    return (host or "").strip().strip("[]").casefold()


def known_camera_hosts(known_cameras: Iterable[Mapping[str, Any]]) -> Dict[str, str]:
    """address -> name of the (first) configured camera whose stream is taken from that address."""
    hosts: Dict[str, str] = {}
    for camera in known_cameras or ():
        name, host = str(camera.get("name") or ""), _normal_host(str(camera.get("host") or ""))
        if name and host:
            hosts.setdefault(host, name)
    return hosts


def camera_behind(device_ip: str, camera_ip: Optional[str], recorder_ips: Iterable[str]) -> Optional[str]:
    """The address of the camera a recorder channel shows, when that is a camera of its own.

    None when the channel names no source, names the recorder itself, or
    names another recorder (a channel of that recorder is not "that camera").
    """
    host = _normal_host(camera_ip)
    if not host or host == _normal_host(device_ip) or host in {_normal_host(ip) for ip in recorder_ips}:
        return None
    return host


def mark_configured(devices: Iterable[Any], known_cameras: Iterable[Mapping[str, Any]]) -> int:
    """Set configured_as on every channel whose stream is already a configured camera.

    Returns how many channels were matched. Matching is on address, port and
    path only - never on the name, which an operator may have changed.

    A recorder channel also counts as configured when the camera behind it
    was added through the camera's own address: it is the same picture, and
    offering it again would run that camera twice.
    """
    listed = list(devices)
    known = list(known_cameras or ())
    index = known_camera_index(known)
    hosts = known_camera_hosts(known)
    recorders = [device.ip for device in listed if device.kind == _RECORDER_KIND]
    matched = 0
    for device in listed:
        port = device.rtsp_port or DEFAULT_RTSP_PORT
        for channel in device.channels:
            owner = index.get(stream_key(device.ip, port, channel.stream_path))
            if owner is None:
                owner = hosts.get(camera_behind(device.ip, channel.camera_ip, recorders) or "")
            channel.configured_as = owner
            matched += 1 if owner else 0
    return matched


def _channel_prefix(device: Any) -> str:
    """What a nameless channel is named after: the recorder's own name if it has a real one, else the model."""
    if device.name and device.name_source == NAME_FROM_DEVICE:
        return device.name
    return device.model or device.name or FALLBACK_NAME


def _last_octet(ip: str, numbers: int = 1) -> str:
    """The last number of an IPv4 address ("10.9.8.31" -> "31"), or its last two ("8_31"); '' for anything else."""
    parts = (ip or "").split(".")
    return "_".join(parts[-numbers:]) if len(parts) == 4 and all(part.isdigit() for part in parts) else ""


def _recorder_marks(devices: Iterable[Any]) -> Dict[str, str]:
    """address -> what tells this recorder from the others that would lend the same word to nameless channels.

    Several recorders of one model that nobody has named all lend their model
    number: "<model>_CH47" would then be one recorder's channel 47 and
    "<model>_CH47_2" another's, and nothing would say which. For those
    recorders the mark is the last number of the recorder's address - the
    last two numbers ("8_31") where recorders on different networks share the
    last one. A recorder that is alone with its word has no mark.
    """
    lenders: Dict[str, list] = {}
    for device in devices:
        if device.kind == _RECORDER_KIND and device.behind_recorder is None:
            lenders.setdefault(config_name(_channel_prefix(device)).casefold(), []).append(device.ip)
    marks: Dict[str, str] = {}
    for ips in lenders.values():
        if len(ips) > 1:
            numbers = 1 if len({_last_octet(ip) for ip in ips}) == len(ips) else 2
            marks.update((ip, _last_octet(ip, numbers)) for ip in ips)
    return marks


def suggest_names(devices: Iterable[Any], existing_names: Iterable[str],
                  name_key: Optional[Callable[[str], str]] = None) -> None:
    """Fill suggested_name on every channel: unique against the configured cameras and within the result.

    A channel that is already configured keeps the name it was added under. A
    camera that is only a channel of a recorder gets no suggestion of its own:
    it is offered once, as the recorder's channel. `name_key` is the system's
    own rule for "these two names are the same camera name" (see TakenNames).

    A channel without a name of its own is named after its recorder (its
    name, else its model) and its number; where several recorders would lend
    the same word, the last number of the recorder's address is added. A
    name read from the device is never changed by that.
    """
    devices = list(devices)
    taken = TakenNames(existing_names, name_key)
    marks = _recorder_marks(devices)
    for device in devices:
        folded = device.behind_recorder is not None
        for channel in device.channels:
            if channel.configured_as:
                channel.suggested_name = channel.configured_as
                continue
            if folded:
                channel.suggested_name = ""
                continue
            if channel.name_source == NAME_FROM_DEVICE and channel.name:
                base = config_name(channel.name)
            else:
                base = fallback_name(_channel_prefix(device), channel.number, marks.get(device.ip, ""))
            channel.suggested_name = unique_name(base, taken)
            taken.add(channel.suggested_name)
