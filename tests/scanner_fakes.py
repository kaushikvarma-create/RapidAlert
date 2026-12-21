"""Fake cameras and recorders for the scanner tests. Everything listens on 127.0.0.1 only.

Each fake is a small server in its own thread:

    with FakeHikvisionRecorder() as recorder:
        ... talk to 127.0.0.1:recorder.port ...
        recorder.auth_failures      # logins the device refused

Fakes: FakeHikvisionRecorder, FakeHikvisionCamera, FakeRedirector (answers
everything with "go to that other port"), FakeDahua, FakeBasicDevice, FakeOnvif, FakeRtsp,
SilentHost (accepts and never answers), DrippingHost (answers a few bytes at a
time, for ever), FakeDiscoveryResponder (answers the ONVIF discovery call over UDP).

All names, addresses and logins here are invented.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import socket
import socketserver
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

HOST = "127.0.0.1"
USERNAME = "viewer"
PASSWORD = "Zx9-quiet-harbor"
WRONG_PASSWORD = "not-the-password-77"

ISAPI_NS = "http://www.isapi.org/ver20/XMLSchema"

Answer = Tuple[int, Dict[str, str], bytes]


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _params(header: str) -> Dict[str, str]:
    """key="value" / key=value pairs of an Authorization or challenge header."""
    return {key.lower(): value.strip('"') for key, value in re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', header)}


class DigestChecker:
    """Server side of Digest login (MD5, with or without qop=auth), as devices implement it."""

    def __init__(self, realm: str, username: str = USERNAME, password: str = PASSWORD, qop: bool = True) -> None:
        self.realm, self.username, self.password, self.qop = realm, username, password, qop
        self.nonce = os.urandom(12).hex()

    def challenge(self) -> str:
        parts = [f'realm="{self.realm}"', 'domain="/"']
        if self.qop:
            parts.append('qop="auth"')
        parts.append(f'nonce="{self.nonce}"')
        return "Digest " + ", ".join(parts)

    def accepts(self, method: str, authorization: str) -> bool:
        if not authorization.lower().startswith("digest "):
            return False
        given = _params(authorization[7:])
        if given.get("username") != self.username or given.get("nonce") != self.nonce:
            return False
        ha1 = _md5(f"{self.username}:{self.realm}:{self.password}")
        ha2 = _md5(f"{method}:{given.get('uri', '')}")
        if self.qop:
            if given.get("qop") != "auth" or not given.get("nc") or not given.get("cnonce"):
                return False
            expected = _md5(f"{ha1}:{self.nonce}:{given['nc']}:{given['cnonce']}:auth:{ha2}")
        else:
            expected = _md5(f"{ha1}:{self.nonce}:{ha2}")
        return given.get("response") == expected


# ── HTTP fakes ───────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"             # keep-alive, like real devices
    disable_nagle_algorithm = True            # headers and body are two writes; do not wait between them

    def log_message(self, *_args: object) -> None:
        """Keep test output clean."""

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        status, headers, payload = self.server.fake.handle(self.command, self.path, self.headers, body)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _serve


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeHttpDevice:
    """Base of the HTTP fakes: a server thread, a request log and counters for logins."""

    server_name = ""

    def __init__(self) -> None:
        self._server = _Server((HOST, 0), _Handler)
        self._server.fake = self
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._lock = threading.Lock()
        self.requests: List[Tuple[str, str, bool]] = []      # (method, path, carried a login)
        self.auth_failures = 0                # requests that carried a login the device refused
        self.auth_successes = 0
        self.challenges_sent = 0              # 401 answers to requests without a login
        self.unasked_logins = 0               # requests that carried a login before the device had asked for one

    def __enter__(self) -> "FakeHttpDevice":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def start(self) -> "FakeHttpDevice":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}"

    def paths(self) -> List[str]:
        with self._lock:
            return [path for _method, path, _login in self.requests]

    def handle(self, method: str, path: str, headers, body: bytes) -> Answer:
        with self._lock:
            self.requests.append((method, path, "Authorization" in headers))
            if "Authorization" in headers and self.challenges_sent == 0:
                self.unasked_logins += 1
        status, answer_headers, payload = self.answer(method, path, headers, body)
        if self.server_name:
            answer_headers.setdefault("Server", self.server_name)
        return status, answer_headers, payload

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        raise NotImplementedError

    def count(self, name: str) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + 1)

    def digest_gate(self, checker: DigestChecker, method: str, headers, denied_body: bytes = b"",
                    content_type: str = "text/html") -> Optional[Answer]:
        """None when the request carries a valid login; else the 401 to send (and the counters are kept)."""
        authorization = headers.get("Authorization", "")
        if authorization and checker.accepts(method, authorization):
            self.count("auth_successes")
            return None
        self.count("auth_failures" if authorization else "challenges_sent")
        return 401, {"WWW-Authenticate": checker.challenge(), "Content-Type": content_type}, denied_body


def _isapi(root: str, inner: str) -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<{root} version="2.0" xmlns="{ISAPI_NS}">\n'
            f"{inner}\n</{root}>\n").encode("utf-8")


_ISAPI_401 = _isapi("userCheck", "<statusValue>401</statusValue><statusString>Unauthorized</statusString>")
_ISAPI_NOT_SUPPORTED = _isapi(
    "ResponseStatus",
    "<requestURL>/ISAPI/System/Video/inputs/channels</requestURL><statusCode>4</statusCode>"
    "<statusString>Invalid Operation</statusString><subStatusCode>notSupport</subStatusCode>")
_XML = {"Content-Type": 'application/xml; charset="UTF-8"'}


def _stream_block(stream_id: int, codec: str, width: int, height: int) -> str:
    return (f"<StreamingChannel><id>{stream_id}</id><channelName>stream {stream_id}</channelName>"
            f"<Video><enabled>true</enabled><videoCodecType>{codec}</videoCodecType>"
            f"<videoResolutionWidth>{width}</videoResolutionWidth>"
            f"<videoResolutionHeight>{height}</videoResolutionHeight></Video></StreamingChannel>")


class FakeHikvisionRecorder(FakeHttpDevice):
    """A network recorder: Digest login with qop, the five ISAPI addresses, XML with a default namespace.

    channels: (number, name exactly as stored, camera address, online).
    """

    server_name = "webserver"
    DEFAULT_CHANNELS: List[Tuple[int, str, str, bool]] = [
        (1, "Gate 1   ", "10.9.8.11", True),               # stored with trailing blanks
        (2, "Camera 01", "10.9.8.12", True),               # never named: factory default
        (3, "Склад №2", "10.9.8.13", True),                # not ASCII
        (4, "Dock & Yard", "10.9.8.14", False),            # '&' travels as &amp;, and the camera is offline
        (5, "Gate 1", "10.9.8.15", True),                  # same name as channel 1
    ]

    def __init__(self, username: str = USERNAME, password: str = PASSWORD, name: str = "Main Recorder ",
                 model: str = "NVR-TEST-64", channels: Optional[List[Tuple[int, str, str, bool]]] = None) -> None:
        super().__init__()
        self.checker = DigestChecker("NVR-TEST-64", username, password)
        self.name, self.model = name, model
        self.channels = list(self.DEFAULT_CHANNELS if channels is None else channels)

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        if not path.startswith("/ISAPI/"):
            return 200, {"Content-Type": "text/html"}, b"<html><body>recorder</body></html>"
        denied = self.digest_gate(self.checker, method, headers, _ISAPI_401, 'application/xml; charset="UTF-8"')
        if denied is not None:
            return denied
        if path == "/ISAPI/System/deviceInfo":
            return 200, dict(_XML), self._device_info()
        if path == "/ISAPI/ContentMgmt/InputProxy/channels":
            return 200, dict(_XML), self._channels()
        if path == "/ISAPI/ContentMgmt/InputProxy/channels/status":
            return 200, dict(_XML), self._status()
        if path == "/ISAPI/Streaming/channels":
            return 200, dict(_XML), self._streams()
        if path == "/ISAPI/System/Video/inputs/channels":
            return 403, dict(_XML), _ISAPI_NOT_SUPPORTED
        return 404, dict(_XML), _isapi("ResponseStatus", "<statusCode>4</statusCode>")

    def _device_info(self) -> bytes:
        return _isapi("DeviceInfo",
                      f"<deviceName>{escape(self.name)}</deviceName><deviceID>0001</deviceID>"
                      f"<model>{escape(self.model)}</model><serialNumber>TEST0000000001</serialNumber>"
                      "<macAddress>02:00:00:00:00:01</macAddress><firmwareVersion>V1.0.0</firmwareVersion>"
                      "<deviceType>NVR</deviceType>")

    def _channels(self) -> bytes:
        blocks = "".join(
            f"<InputProxyChannel><id>{number}</id><name>{escape(name)}</name>"
            "<sourceInputPortDescriptor><proxyProtocol>HIKVISION</proxyProtocol>"
            f"<addressingFormatType>ipaddress</addressingFormatType><ipAddress>{address}</ipAddress>"
            "<managePortNo>8000</managePortNo><srcInputPort>1</srcInputPort><userName>hidden</userName>"
            "<streamType>auto</streamType><model>CAM-TEST-4MP</model></sourceInputPortDescriptor>"
            "</InputProxyChannel>"
            for number, name, address, _online in self.channels)
        return _isapi("InputProxyChannelList", blocks)

    def _status(self) -> bytes:
        blocks = "".join(
            f"<InputProxyChannelStatus><id>{number}</id><sourceInputPortDescriptor><ipAddress>{address}"
            f"</ipAddress></sourceInputPortDescriptor><online>{'true' if online else 'false'}</online>"
            f"<streamingProxyChannelIdList><streamingProxyChannelId>{number}01</streamingProxyChannelId>"
            f"<streamingProxyChannelId>{number}02</streamingProxyChannelId></streamingProxyChannelIdList>"
            "</InputProxyChannelStatus>"
            for number, _name, address, online in self.channels)
        return _isapi("InputProxyChannelStatusList", blocks)

    def _streams(self) -> bytes:
        blocks = "".join(_stream_block(number * 100 + 1, "H.265", 2560, 1440)
                         + _stream_block(number * 100 + 2, "H.264", 640, 360)
                         for number, _name, _address, _online in self.channels)
        return _isapi("StreamingChannelList", blocks)


class FakeHikvisionCamera(FakeHttpDevice):
    """A single camera of the same family: its own name, one picture.

    open_info: the device information is given without a login (some firmware
    does that); every other address still wants the login. device_type is the
    type the device states about itself.
    """

    server_name = "App-webs/"

    def __init__(self, username: str = USERNAME, password: str = PASSWORD, name: str = "IP CAMERA",
                 model: str = "CAM-TEST-4MP", channel_name: str = "Camera 01", open_info: bool = False,
                 device_type: str = "IPCamera") -> None:
        super().__init__()
        self.checker = DigestChecker("IP Camera(T0001)", username, password)
        self.name, self.model, self.channel_name = name, model, channel_name
        self.open_info, self.device_type = open_info, device_type

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        if not path.startswith("/ISAPI/"):
            return 200, {"Content-Type": "text/html"}, b"<html><body>camera</body></html>"
        if not (self.open_info and path == "/ISAPI/System/deviceInfo"):
            denied = self.digest_gate(self.checker, method, headers, _ISAPI_401, 'application/xml; charset="UTF-8"')
            if denied is not None:
                return denied
        if path == "/ISAPI/System/deviceInfo":
            return 200, dict(_XML), _isapi(
                "DeviceInfo",
                f"<deviceName>{escape(self.name)}</deviceName><model>{escape(self.model)}</model>"
                "<serialNumber>TEST0000000002</serialNumber><macAddress>02:00:00:00:00:02</macAddress>"
                f"<deviceType>{escape(self.device_type)}</deviceType>")
        if path == "/ISAPI/System/Video/inputs/channels":
            return 200, dict(_XML), _isapi(
                "VideoInputChannelList",
                f"<VideoInputChannel><id>1</id><inputPort>1</inputPort><videoInputEnabled>true"
                f"</videoInputEnabled><name>{escape(self.channel_name)}</name></VideoInputChannel>")
        if path == "/ISAPI/Streaming/channels":
            return 200, dict(_XML), _isapi("StreamingChannelList", _stream_block(101, "H.265", 2560, 1440)
                                           + _stream_block(102, "H.264", 640, 360))
        return 404, dict(_XML), _isapi("ResponseStatus", "<statusCode>4</statusCode>")


class FakeRedirector(FakeHttpDevice):
    """Answers every request with 302 to the same path on another local port - what a camera does on plain
    http when it wants https (TLS is not practical in a local test; the logic is the same)."""

    def __init__(self, target_port: int, status: int = 302, target_host: str = HOST) -> None:
        super().__init__()
        self.target_port, self.status, self.target_host = target_port, status, target_host

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        return self.status, {"Location": f"http://{self.target_host}:{self.target_port}{path}"}, b""


class FakeDahua(FakeHttpDevice):
    """A Dahua-family recorder: key=value answers in UTF-8, Digest login with the realm that family uses."""

    DEFAULT_TITLES = ["Gate 1", "Café Entrée", "CAM 3", "倉庫 2"]

    def __init__(self, username: str = USERNAME, password: str = PASSWORD, name: str = "Yard Recorder",
                 model: str = "XVR-TEST-04", titles: Optional[List[str]] = None) -> None:
        super().__init__()
        self.checker = DigestChecker("Login to TESTSERIAL0001", username, password)
        self.name, self.model = name, model
        self.titles = list(self.DEFAULT_TITLES if titles is None else titles)

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        if not path.startswith("/cgi-bin/"):
            return 404, {"Content-Type": "text/html"}, b"<html><body>Not Found</body></html>"
        denied = self.digest_gate(self.checker, method, headers)
        if denied is not None:
            return denied
        text = self._text(path)
        if text is None:
            return 400, {"Content-Type": "text/plain"}, b"Error\r\nBad Request!\r\n"
        return 200, {"Content-Type": "text/plain;charset=utf-8"}, text.encode("utf-8")

    def _text(self, path: str) -> Optional[str]:
        if path == "/cgi-bin/magicBox.cgi?action=getSystemInfo":
            return f"deviceType={self.model}\r\nprocessor=TEST\r\nserialNumber=TESTSERIAL0001\r\n"
        if path == "/cgi-bin/magicBox.cgi?action=getDeviceType":
            return f"type={self.model}\r\n"
        if path == "/cgi-bin/magicBox.cgi?action=getMachineName":
            return f"name={self.name}\r\n"
        if path == "/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle":
            return "".join(f"table.ChannelTitle[{index}].Name={title}\r\n"
                           for index, title in enumerate(self.titles))
        return None


class FakeBasicDevice(FakeHttpDevice):
    """A device that asks for Basic login on every address and then answers with a fixed text."""

    def __init__(self, username: str = USERNAME, password: str = PASSWORD, body: bytes = b"ok") -> None:
        super().__init__()
        self.expected = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        self.body = body

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        given = headers.get("Authorization", "")
        if given == self.expected:
            self.count("auth_successes")
            return 200, {"Content-Type": "text/plain"}, self.body
        self.count("auth_failures" if given else "challenges_sent")
        return 401, {"WWW-Authenticate": 'Basic realm="Test Basic"'}, b""


# ── ONVIF fake ───────────────────────────────────────────────────

_SOAP = {"Content-Type": "application/soap+xml; charset=utf-8"}
_SOAP_NS = ('xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
            'xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:ter="http://www.onvif.org/ver10/error"')


def _soap(inner: str) -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><SOAP-ENV:Envelope {_SOAP_NS}><SOAP-ENV:Body>{inner}'
            "</SOAP-ENV:Body></SOAP-ENV:Envelope>").encode("utf-8")


def soap_fault(subcode: str, reason: str) -> bytes:
    """A SOAP fault as devices send it, with the given sub-code and reason text."""
    return _soap(
        "<SOAP-ENV:Fault><SOAP-ENV:Code><SOAP-ENV:Value>SOAP-ENV:Sender</SOAP-ENV:Value><SOAP-ENV:Subcode>"
        f"<SOAP-ENV:Value>{subcode}</SOAP-ENV:Value></SOAP-ENV:Subcode></SOAP-ENV:Code><SOAP-ENV:Reason>"
        f'<SOAP-ENV:Text xml:lang="en">{reason}</SOAP-ENV:Text></SOAP-ENV:Reason></SOAP-ENV:Fault>')


_NOT_AUTHORIZED = soap_fault("ter:NotAuthorized", "Sender not Authorized")


class FakeOnvif(FakeHttpDevice):
    """A generic ONVIF camera whose clock is off by `clock_skew_sec`.

    Everything but the clock request needs a WS-Security user-name token: the
    digest must be right AND the token's time stamp must be within
    `tolerance_sec` of the DEVICE's clock. One video source with two profiles
    (the small one listed first); `sources` makes it a device with several
    video sources. Calls named in `open_calls` are answered without a token.
    """

    def __init__(self, username: str = USERNAME, password: str = PASSWORD, clock_skew_sec: float = 7200.0,
                 tolerance_sec: float = 30.0, embed_login_in_uri: bool = False, login_in_path: bool = False,
                 bad_token_answer: Optional[bytes] = None, stream_path: Optional[str] = None,
                 sources: int = 1, open_calls: Tuple[str, ...] = ()) -> None:
        super().__init__()
        self.sources, self.open_calls = sources, tuple(open_calls)
        self.username, self.password = username, password
        self.clock_skew_sec, self.tolerance_sec = clock_skew_sec, tolerance_sec
        self.embed_login_in_uri = embed_login_in_uri
        self.login_in_path = login_in_path                # the firmware writes user name and password into the path
        self.bad_token_answer = bad_token_answer          # what a wrong token is answered with (default: NotAuthorized)
        self.stream_path = stream_path                    # path of the stream address it hands out (default: /live/..)
        self.calls: List[str] = []

    @property
    def device_service(self) -> str:
        return f"{self.url}/onvif/device_service"

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=self.clock_skew_sec)

    def _token_state(self, text: str) -> str:
        """'none' (no token in the message), 'ok' or 'bad'."""
        user = re.search(r"<(?:\w+:)?Username>([^<]*)<", text)
        digest = re.search(r"<(?:\w+:)?Password[^>]*>([^<]*)<", text)
        nonce = re.search(r"<(?:\w+:)?Nonce[^>]*>([^<]*)<", text)
        created = re.search(r"<(?:\w+:)?Created>([^<]*)<", text)
        if not (user and digest and nonce and created):
            return "none"
        try:
            stamp = datetime.strptime(created.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            raw_nonce = base64.b64decode(nonce.group(1))
        except ValueError:
            return "bad"
        expected = base64.b64encode(hashlib.sha1(
            raw_nonce + created.group(1).encode() + self.password.encode()).digest()).decode()
        fresh = abs((stamp - self.now()).total_seconds()) <= self.tolerance_sec
        return "ok" if user.group(1) == self.username and digest.group(1) == expected and fresh else "bad"

    def answer(self, method: str, path: str, headers, body: bytes) -> Answer:
        text = body.decode("utf-8", errors="replace")
        if method != "POST" or path not in ("/onvif/device_service", "/onvif/media_service"):
            return 404, {"Content-Type": "text/html"}, b"not found"
        call = next((name for name in ("GetSystemDateAndTime", "GetDeviceInformation", "GetCapabilities",
                                       "GetProfiles", "GetStreamUri") if name in text), "unknown")
        with self._lock:
            self.calls.append(call)
        if call == "GetSystemDateAndTime":
            return 200, dict(_SOAP), self._clock()
        if call in self.open_calls:
            return 200, dict(_SOAP), self._reply(call, text)
        state = self._token_state(text)
        if state != "ok":
            self.count("auth_failures" if state == "bad" else "challenges_sent")
            if state == "bad" and self.bad_token_answer is not None:
                return 400, dict(_SOAP), self.bad_token_answer
            return 400, dict(_SOAP), _NOT_AUTHORIZED
        self.count("auth_successes")
        return 200, dict(_SOAP), self._reply(call, text)

    def _clock(self) -> bytes:
        now = self.now()
        return _soap(
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:DateTimeType>NTP</tt:DateTimeType>"
            "<tt:UTCDateTime>"
            f"<tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute>"
            f"<tt:Second>{now.second}</tt:Second></tt:Time>"
            f"<tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day>"
            "</tt:Date></tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>")

    def _profile(self, token: str, name: str, width: int, height: int, source: int = 1) -> str:
        return (f'<trt:Profiles token="{token}" fixed="true"><tt:Name>{name}</tt:Name>'
                '<tt:VideoSourceConfiguration token="vsc0"><tt:Name>source</tt:Name>'
                f"<tt:SourceToken>VideoSource_{source}</tt:SourceToken></tt:VideoSourceConfiguration>"
                f'<tt:VideoEncoderConfiguration token="enc_{token}"><tt:Name>{name}</tt:Name>'
                f"<tt:Encoding>H264</tt:Encoding><tt:Resolution><tt:Width>{width}</tt:Width>"
                f"<tt:Height>{height}</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>")

    def _reply(self, call: str, text: str) -> bytes:
        if call == "GetDeviceInformation":
            return _soap("<tds:GetDeviceInformationResponse><tds:Manufacturer>Testmaker</tds:Manufacturer>"
                         "<tds:Model>OV-TEST-2MP</tds:Model><tds:FirmwareVersion>1.0</tds:FirmwareVersion>"
                         "<tds:SerialNumber>TESTONVIF0001</tds:SerialNumber><tds:HardwareId>1</tds:HardwareId>"
                         "</tds:GetDeviceInformationResponse>")
        if call == "GetCapabilities":
            return _soap("<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media>"
                         f"<tt:XAddr>{self.url}/onvif/media_service</tt:XAddr></tt:Media></tds:Capabilities>"
                         "</tds:GetCapabilitiesResponse>")
        if call == "GetProfiles":
            profiles = self._profile("prof_sub", "subStream", 640, 360) + self._profile(
                "prof_main", "mainStream", 1920, 1080)
            for source in range(2, self.sources + 1):
                profiles += self._profile(f"prof_main_{source}", "mainStream", 1920, 1080, source)
            return _soap("<trt:GetProfilesResponse>" + profiles + "</trt:GetProfilesResponse>")
        if call == "GetStreamUri":
            kind = "main" if "prof_main" in text else "sub"
            login = f"{self.username}:{self.password}@" if self.embed_login_in_uri else ""
            uri = f"rtsp://{login}{HOST}:8554/live/{kind}?track=1&mode=hd"
            if self.login_in_path:
                uri = f"rtsp://{HOST}:8554/user={self.username}&password={self.password}&channel=1&stream=0.sdp"
            if self.stream_path is not None:
                uri = f"rtsp://{HOST}:8554{self.stream_path}"
            return _soap(f"<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>{escape(uri)}</tt:Uri>"
                         "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect></trt:MediaUri>"
                         "</trt:GetStreamUriResponse>")
        return _soap("<SOAP-ENV:Fault><SOAP-ENV:Reason><SOAP-ENV:Text>unknown</SOAP-ENV:Text></SOAP-ENV:Reason>"
                     "</SOAP-ENV:Fault>")


# ── RTSP fake ────────────────────────────────────────────────────

_SDP = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Media Presentation\r\nt=0 0\r\n"
        "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H265/90000\r\na=x-dimensions:2560,1440\r\na=control:trackID=1\r\n"
        "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n")


class _RtspHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        fake: "FakeRtsp" = self.server.fake
        while True:
            lines = []
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                if line in (b"\r\n", b"\n"):
                    break
                lines.append(line.decode("utf-8", errors="replace").strip())
            if lines:
                self.wfile.write(fake.respond(lines))
                self.wfile.flush()


class _RtspServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeRtsp:
    """An RTSP server: OPTIONS without login, DESCRIBE with Digest login, video only at `path`."""

    def __init__(self, username: str = USERNAME, password: str = PASSWORD, path: str = "/Streaming/Channels/101",
                 server_name: str = "Test Rtsp Server", sdp: str = _SDP) -> None:
        self.checker = DigestChecker("Test RTSP", username, password, qop=False)
        self.path, self.server_name, self.sdp = path, server_name, sdp
        self._server = _RtspServer((HOST, 0), _RtspHandler)
        self._server.fake = self
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._lock = threading.Lock()
        self.requests: List[Tuple[str, str, bool]] = []
        self.auth_failures = 0
        self.auth_successes = 0
        self.challenges_sent = 0

    def __enter__(self) -> "FakeRtsp":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _answer(self, cseq: str, status: str, headers: Dict[str, str], body: str = "") -> bytes:
        head = [f"RTSP/1.0 {status}", f"CSeq: {cseq}", f"Server: {self.server_name}"]
        head += [f"{key}: {value}" for key, value in headers.items()]
        if body:
            head += ["Content-Type: application/sdp", f"Content-Length: {len(body.encode())}"]
        return ("\r\n".join(head) + "\r\n\r\n" + body).encode("utf-8")

    def respond(self, lines: List[str]) -> bytes:
        method, url = lines[0].split()[:2]
        headers = {key.strip().lower(): value.strip() for key, _, value in (line.partition(":") for line in lines[1:])}
        cseq, authorization = headers.get("cseq", "0"), headers.get("authorization", "")
        path = "/" + url.split("://", 1)[-1].partition("/")[2]
        with self._lock:
            self.requests.append((method, url, bool(authorization)))
        if method == "OPTIONS":
            return self._answer(cseq, "200 OK", {"Public": "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN"})
        if method != "DESCRIBE":
            return self._answer(cseq, "405 Method Not Allowed", {})
        if not (authorization and self.checker.accepts(method, authorization)):
            with self._lock:
                if authorization:
                    self.auth_failures += 1
                else:
                    self.challenges_sent += 1
            return self._answer(cseq, "401 Unauthorized", {"WWW-Authenticate": self.checker.challenge()})
        with self._lock:
            self.auth_successes += 1
        if path != self.path:
            return self._answer(cseq, "404 Not Found", {})
        return self._answer(cseq, "200 OK", {}, self.sdp)


# ── A host that accepts and never answers ────────────────────────

class SilentHost:
    """Accepts every connection and then says nothing, for as long as the test runs."""

    def __init__(self) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((HOST, 0))
        self._listener.listen(16)
        self._listener.settimeout(0.05)
        self.port: int = self._listener.getsockname()[1]
        self.connections = 0
        self._held: List[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections += 1
            self._held.append(connection)     # kept open and unanswered

    def __enter__(self) -> "SilentHost":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        for connection in self._held:
            connection.close()
        self._listener.close()


# ── A host that answers a few bytes at a time ────────────────────

class DrippingHost:
    """Answers every request with the start of an HTTP answer and then one byte every `gap_sec`, without end.

    drip="head": the bytes are part of a header line that never ends.
    drip="body": the head is complete (a long Content-Length), the body drips.
    No single read of the client ever runs into its timeout. "Without end" is
    `lifetime_sec` here, far longer than any deadline in the tests, so that a
    client that fails to cut the connection makes a test fail, not hang.
    """

    def __init__(self, drip: str = "head", gap_sec: float = 0.1, lifetime_sec: float = 12.0) -> None:
        self.drip, self.gap_sec, self.lifetime_sec = drip, gap_sec, lifetime_sec
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((HOST, 0))
        self._listener.listen(16)
        self._listener.settimeout(0.05)
        self.port: int = self._listener.getsockname()[1]
        self.connections = 0
        self.dripping = 0                     # connections that are being dripped to right now
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._thread = threading.Thread(target=self._accept, daemon=True)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections += 1
            worker = threading.Thread(target=self._serve, args=(connection,), daemon=True)
            self._threads.append(worker)
            worker.start()

    def _serve(self, connection: socket.socket) -> None:
        start = b"HTTP/1.1 200 OK\r\nX-Pad: " if self.drip == "head" else (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 100000\r\n\r\n")
        self.dripping += 1
        ends = time.monotonic() + self.lifetime_sec
        try:
            connection.recv(65535)
            connection.sendall(start)
            while not self._stop.wait(self.gap_sec) and time.monotonic() < ends:
                connection.sendall(b"a")
        except OSError:
            pass                              # the client went away: that is what the tests wait for
        finally:
            self.dripping -= 1
            connection.close()

    def __enter__(self) -> "DrippingHost":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        for worker in self._threads:
            worker.join(timeout=2)
        self._listener.close()


# ── Discovery responder ──────────────────────────────────────────

def probe_match(xaddrs: str, scopes: str, types: str = "dn:NetworkVideoTransmitter") -> bytes:
    """A WS-Discovery answer as devices send it."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"'
        ' xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing"'
        ' xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"'
        ' xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        "<SOAP-ENV:Header><wsa:MessageID>urn:uuid:00000000-0000-0000-0000-000000000001</wsa:MessageID>"
        "<wsa:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches</wsa:Action></SOAP-ENV:Header>"
        "<SOAP-ENV:Body><d:ProbeMatches><d:ProbeMatch>"
        "<wsa:EndpointReference><wsa:Address>urn:uuid:00000000-0000-0000-0000-0000000000aa</wsa:Address>"
        f"</wsa:EndpointReference><d:Types>{types}</d:Types><d:Scopes>{escape(scopes)}</d:Scopes>"
        f"<d:XAddrs>{escape(xaddrs)}</d:XAddrs><d:MetadataVersion>1</d:MetadataVersion>"
        "</d:ProbeMatch></d:ProbeMatches></SOAP-ENV:Body></SOAP-ENV:Envelope>"
    ).encode("utf-8")


class FakeDiscoveryResponder:
    """Answers every discovery probe that reaches its UDP port (tests send the probe to this port directly)."""

    def __init__(self, xaddrs: str, scopes: str, answer_from_probe: int = 1) -> None:
        self.answer = probe_match(xaddrs, scopes)
        self.answer_from_probe = answer_from_probe        # 2: stay silent on the first probe, as if it was lost
        self.probes: List[bytes] = []
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind((HOST, 0))
        self._socket.settimeout(0.05)
        self.port: int = self._socket.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, sender = self._socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            self.probes.append(data)
            if len(self.probes) >= self.answer_from_probe:
                self._socket.sendto(self.answer, sender)

    def __enter__(self) -> "FakeDiscoveryResponder":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._socket.close()


def free_port() -> int:
    """A local port with nothing listening on it (closed), for "connection refused" cases."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


def wait_for(condition, timeout: float = 2.0) -> bool:
    """Poll until condition() is true or the time is up."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())
