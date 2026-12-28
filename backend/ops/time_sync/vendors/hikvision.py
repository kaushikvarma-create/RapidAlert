"""
Hikvision recorders and cameras, over ISAPI.

Seen on DS-96128NI-M8/R, firmware V5.04.081: a new time server is taken up at the device's next own
question (at the latest after its interval), not when it is saved; the clock mode "manual" is refused
without a time; the test call for time servers is not supported.
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Optional
from xml.sax.saxutils import escape

import requests
from requests.auth import HTTPDigestAuth

from backend.ops.time_sync.vendors import Clock, LoginRefused

TIMEOUT_SEC = 8
MAX_ANSWER_CHARS = 200_000
_TIME = "/ISAPI/System/time"
_SERVER = "/ISAPI/System/time/ntpServers/1"
_HEAD = '<?xml version="1.0" encoding="UTF-8"?>'
_NS = 'version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema"'


def _call(device: Any, method: str, path: str, body: Optional[str] = None) -> requests.Response:
    # A login object of its own for every call: one shared between devices is refused by the second.
    answer = requests.request(method, f"http://{device.host}{path}", data=body, timeout=TIMEOUT_SEC,
                              auth=HTTPDigestAuth(device.username, device.password), allow_redirects=False)
    if answer.status_code == 401:
        raise LoginRefused(device.host)
    return answer


def _value(text: str, tag: str) -> str:
    found = re.search(rf"<{tag}>([^<]*)</{tag}>", text)
    return found.group(1).strip() if found else ""


def _without_examples(text: str) -> str:
    """The answer lists well-known servers as examples; they are not what is entered."""
    return re.sub(r"<hostNameExampleList>.*?</hostNameExampleList>", "", text, flags=re.S)


def read(device: Any) -> Optional[Clock]:
    asked = time.time()
    answer = _call(device, "GET", _TIME)
    now = (asked + time.time()) / 2
    shown = _value(answer.text[:MAX_ANSWER_CHARS], "localTime") if answer.status_code == 200 else ""
    try:
        ahead = datetime.fromisoformat(shown.replace("Z", "+00:00")).timestamp() - now
    except ValueError:
        return None
    entry = _call(device, "GET", _SERVER)
    entered = _without_examples(entry.text[:MAX_ANSWER_CHARS]) if entry.status_code == 200 else ""
    port = _value(entered, "customPortNo") if _value(entered, "portType") == "custom" else _value(entered, "portNo")
    interval = _value(entered, "synchronizeInterval")
    return Clock(ahead_sec=ahead, by_hand=_value(answer.text, "timeMode").lower() != "ntp",
                 server=_value(entered, "ipAddress") or _value(entered, "hostName"),
                 port=int(port) if port.isdigit() else 0, time_zone=_value(answer.text, "timeZone"),
                 every_min=int(interval) if interval.isdigit() and int(interval) else 60)


def _put(device: Any, path: str, body: str) -> None:
    answer = _call(device, "PUT", path, _HEAD + body)
    if answer.status_code != 200:
        raise RuntimeError(f"{path} was refused: HTTP {answer.status_code} {_value(answer.text, 'subStatusCode')}".strip())


def follow(device: Any, clock: Clock, address: str, port: int) -> None:
    _put(device, _SERVER, f"<NTPServer {_NS}><id>1</id><addressingFormatType>ipaddress</addressingFormatType>"
                          f"<ipAddress>{escape(address)}</ipAddress><portNo>{port}</portNo><portType>custom</portType>"
                          f"<customPortNo>{port}</customPortNo>"
                          f"<synchronizeInterval>{clock.every_min}</synchronizeInterval></NTPServer>")
    if clock.by_hand:
        zone = f"<timeZone>{escape(clock.time_zone)}</timeZone>" if clock.time_zone else ""
        _put(device, _TIME, f"<Time {_NS}><timeMode>NTP</timeMode>{zone}</Time>")
