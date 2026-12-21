"""Any other camera or recorder that announced an ONVIF service address.

identify() uses no network at all: the device said in the discovery answer
that it speaks ONVIF. read() asks:
  the device clock (no login) -> device information -> where the media
  service is -> the profiles -> one stream address per video source.

Login: the first request that may need one is sent without it. The device's
answer decides the scheme - an HTTP 401 challenge is answered through
DeviceHttp (Digest or Basic), a "not authorized" fault is answered with a
WS-Security user-name token whose time stamp is the DEVICE's clock (a token
stamped with a clock the device disagrees with is refused even with the
right password). A refusal after that uses up the device's one try.
"""
from __future__ import annotations

import base64
import hashlib
import os
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

from backend.scanner.http import DeviceHttp, HttpReply, Unsupported
from backend.scanner.models import (
    KIND_CAMERA,
    KIND_RECORDER,
    STATE_READ,
    VENDOR_ONVIF,
    Device,
    Identity,
    Login,
    ScanContext,
    make_channel,
)
from backend.scanner.xmlutil import deep_text, every, first, parse_xml

_ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"'
    ' xmlns:tds="http://www.onvif.org/ver10/device/wsdl"'
    ' xmlns:trt="http://www.onvif.org/ver10/media/wsdl"'
    ' xmlns:tt="http://www.onvif.org/ver10/schema">'
    "{header}<s:Body>{body}</s:Body></s:Envelope>"
)
_SECURITY = (
    "<s:Header>"
    '<wsse:Security s:mustUnderstand="true"'
    ' xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"'
    ' xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
    "<wsse:UsernameToken>"
    "<wsse:Username>{username}</wsse:Username>"
    '<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0'
    '#PasswordDigest">{digest}</wsse:Password>'
    '<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0'
    '#Base64Binary">{nonce}</wsse:Nonce>'
    "<wsu:Created>{created}</wsu:Created>"
    "</wsse:UsernameToken></wsse:Security></s:Header>"
)
_SOAP_HEADERS = {"Content-Type": "application/soap+xml; charset=utf-8"}
_STREAM_URI = (
    "<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>"
    "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
    "<trt:ProfileToken>{token}</trt:ProfileToken></trt:GetStreamUri>"
)
# How devices say "not without a (valid) login" in a fault: the ONVIF words, and the WS-Security
# fault codes for a token that was not accepted (wsse:FailedAuthentication, wsse:InvalidSecurityToken,
# wsse:InvalidSecurity, wsse:FailedCheck).
_REFUSAL_WORDS = ("notauthorized", "not authorized", "unauthorized", "failedauthentication", "authority failure",
                  "invalidsecurity", "failedcheck")
_CODECS = {"H264": "H.264", "H265": "H.265", "JPEG": "MJPEG", "MPEG4": "MPEG-4"}
_QUERY_LOGIN_KEYS = {"user", "username", "usr", "login", "pwd", "pass", "passwd", "password"}

_OPEN, _HTTP_LOGIN, _TOKEN_LOGIN = "open", "http", "token"


# ── identify (no login, no network) ──────────────────────────────

def service_url(http: DeviceHttp) -> Optional[str]:
    """The first announced ONVIF address that is on the device itself. Others are never contacted."""
    return next((url for url in http.onvif_urls if http.same_device(url)), None)


def identify(http: DeviceHttp) -> Optional[Identity]:
    """A device that announced an ONVIF address on itself can be read as a generic ONVIF device."""
    if service_url(http) is None:
        return None
    return Identity(vendor=VENDOR_ONVIF, needs_login=None, sure=False, evidence="announced an ONVIF address")


# ── messages ─────────────────────────────────────────────────────

def security_header(login: Login, created: datetime, nonce: bytes) -> str:
    """The WS-Security user-name token: digest = SHA-1(nonce + created + password), never the password itself."""
    stamp = created.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = hashlib.sha1(nonce + stamp.encode("utf-8") + login.password.encode("utf-8"),
                          usedforsecurity=False).digest()
    return _SECURITY.format(username=escape(login.username), digest=base64.b64encode(digest).decode("ascii"),
                            nonce=base64.b64encode(nonce).decode("ascii"), created=stamp)


def envelope(body: str, header: str = "") -> bytes:
    return _ENVELOPE.format(header=header, body=body).encode("utf-8")


def _fault_text(root: Optional[ET.Element]) -> str:
    """All text of a SOAP fault, lower case; '' when the answer is not a fault."""
    fault = first(root, "Fault")
    return " ".join(fault.itertext()).lower() if fault is not None else ""


def _refused(reply: HttpReply, root: Optional[ET.Element]) -> bool:
    """True when the answer says "not without a (valid) login"."""
    return reply.status == 401 or any(word in _fault_text(root) for word in _REFUSAL_WORDS)


class _Service:
    """The requests of one read, with the login scheme the device turned out to want."""

    def __init__(self, http: DeviceHttp) -> None:
        self.http = http
        self.mode = _OPEN
        self.clock_offset = timedelta(0)

    def ask(self, url: str, body: str, what: str) -> ET.Element:
        """Send one request and return the parsed answer; raises when the device refuses or cannot answer."""
        if self.http.login_rejected:
            self.http.offer_login()           # raises: a device that refused the login is not asked again
        if self.mode == _TOKEN_LOGIN:
            return self._ask_with_token(url, body, what)
        reply = self.http.post(url, envelope(body), auth=self.mode == _HTTP_LOGIN, headers=_SOAP_HEADERS)
        root = parse_xml(reply.body)
        if self.mode == _OPEN and _refused(reply, root):
            challenge = reply.challenge
            # The device decides the scheme: an HTTP challenge, or (no challenge) a token in the message.
            self.mode = _HTTP_LOGIN if (challenge.wants_digest or challenge.wants_basic) else _TOKEN_LOGIN
            return self.ask(url, body, what)
        return self._usable(reply, root, what)

    def _ask_with_token(self, url: str, body: str, what: str) -> ET.Element:
        login = self.http.offer_login()
        created = datetime.now(timezone.utc) + self.clock_offset
        payload = envelope(body, security_header(login, created, os.urandom(16)))
        self.http.spend_login()
        reply = self.http.post(url, payload, headers=_SOAP_HEADERS)
        root = parse_xml(reply.body)
        if _refused(reply, root):
            raise self.http.reject_login()
        if reply.status < 400 and root is not None and first(root, "Fault") is None:
            self.http.confirm_login()         # a real answer: the device took the token (an error page is none)
        return self._usable(reply, root, what)

    def _usable(self, reply: HttpReply, root: Optional[ET.Element], what: str) -> ET.Element:
        if root is None:
            raise Unsupported(f"The device did not answer the ONVIF request for {what} (HTTP {reply.status}).")
        if first(root, "Fault") is not None:
            raise Unsupported(f"The device refused the ONVIF request for {what}.")
        return root


# ── steps of a read ──────────────────────────────────────────────

def _int(text: str) -> Optional[int]:
    try:
        return int(text.strip())
    except (AttributeError, ValueError):
        return None


def clock_offset(root: Optional[ET.Element], now: Optional[datetime] = None) -> Optional[timedelta]:
    """Device clock minus this machine's clock, from a GetSystemDateAndTime answer; None when it has no UTC time."""
    utc = first(root, "UTCDateTime")
    if utc is None:
        return None
    parts = [_int(deep_text(utc, tag)) for tag in ("Year", "Month", "Day", "Hour", "Minute", "Second")]
    if any(part is None for part in parts):
        return None
    try:
        device_time = datetime(*parts, tzinfo=timezone.utc)      # type: ignore[arg-type]
    except ValueError:
        return None
    return device_time - (now or datetime.now(timezone.utc))


def _read_clock(device: Device, service: _Service, url: str) -> None:
    """Ask the device's time without a login. Without an answer this is not an ONVIF service."""
    reply = service.http.post(url, envelope("<tds:GetSystemDateAndTime/>"), headers=_SOAP_HEADERS)
    root = parse_xml(reply.body)
    if root is None or first(root, "GetSystemDateAndTimeResponse") is None:
        raise Unsupported(f"The device did not answer at its announced ONVIF address (HTTP {reply.status}).")
    offset = clock_offset(root)
    if offset is None:
        device.note("ONVIF: the device gave no UTC time; this machine's clock is used for the login")
        return
    service.clock_offset = offset


def _media_url(service: _Service, device_url: str) -> str:
    """Where the media service is. A device behind address translation names an address that cannot be
    reached; then the path it names is used on the address the device was found at."""
    body = "<tds:GetCapabilities><tds:Category>Media</tds:Category></tds:GetCapabilities>"
    root = service.ask(device_url, body, "its services")
    named = deep_text(first(root, "Media"), "XAddr")
    if not named:
        raise Unsupported("The device names no ONVIF media service.")
    if service.http.same_device(named):
        return named
    here, there = urllib.parse.urlsplit(device_url), urllib.parse.urlsplit(named)
    return urllib.parse.urlunsplit((here.scheme, here.netloc, there.path or "/", there.query, ""))


def best_profiles(root: Optional[ET.Element]) -> List[Dict[str, str]]:
    """One profile per video source - the one with the largest picture - in the order the sources appear.

    The smaller profiles of a source are its sub-streams, not more cameras.
    """
    best: Dict[str, Dict[str, str]] = {}
    for profile in every(root, "Profiles"):
        source = deep_text(profile.find("VideoSourceConfiguration"), "SourceToken")
        encoder = profile.find("VideoEncoderConfiguration")
        token = profile.get("token", "")
        if not source or encoder is None or not token:
            continue
        width, height = _int(deep_text(encoder, "Width")) or 0, _int(deep_text(encoder, "Height")) or 0
        entry = {"token": token, "source": source, "codec": deep_text(encoder, "Encoding").upper(),
                 "resolution": f"{width}x{height}" if width and height else "", "pixels": str(width * height)}
        if source not in best or width * height > int(best[source]["pixels"]):
            best[source] = entry
    return list(best.values())


def stream_location(uri: str, login: Optional[Login] = None) -> Tuple[Optional[int], str]:
    """(port, path) of a stream address as the device names it - without any login it may have put in.

    Some devices write the user name and password into the address they hand
    out. Before the host and in the query they are cut here; the server adds
    the login when a camera is added. A password written into the path
    itself cannot be cut without guessing what the path should be, so such
    an address is refused (ValueError): a stream path goes to the page, and
    the password must never be in it.
    """
    try:
        parts = urllib.parse.urlsplit(uri.strip())
        port = parts.port
    except ValueError:
        # Said in this function's own words: the library's text can quote a piece of the address.
        raise ValueError("the device named no usable address") from None
    if parts.scheme.lower() not in ("rtsp", "rtsps") or not parts.hostname:
        raise ValueError("the device named no usable address")
    secrets = {login.password, urllib.parse.quote(login.password, safe="")} if login and login.password else set()
    kept = [f"{key}={value}" if found else key
            for key, found, value in (item.partition("=") for item in parts.query.split("&") if item)
            if key.lower() not in _QUERY_LOGIN_KEYS and value not in secrets]
    path = (parts.path or "/") + ("?" + "&".join(kept) if kept else "")
    if any(secret in path for secret in secrets):
        raise ValueError("the device wrote the login into the stream path; the stream is left out")
    return port, path


def _stream(device: Device, service: _Service, media_url: str, profile: Dict[str, str]) -> Optional[str]:
    """The stream path of one profile; a failure is noted on the device and the profile is left out."""
    try:
        root = service.ask(media_url, _STREAM_URI.format(token=escape(profile["token"])), "a stream address")
        port, path = stream_location(deep_text(root, "Uri"), service.http.login)
    except Unsupported as exc:
        device.note(f"ONVIF stream address: {exc}")
        return None
    except ValueError as exc:
        device.note(f"ONVIF stream address: {exc}")       # the texts are stream_location's own: no login in them
        return None
    if port and device.rtsp_port is None:
        device.rtsp_port = port
    return path


def read(device: Device, http: DeviceHttp, ctx: ScanContext) -> None:
    """Fill the device through ONVIF. Raises HttpError kinds; the caller turns them into a state."""
    url = service_url(http)
    if url is None:
        raise Unsupported("The device announced no ONVIF address of its own.")
    service = _Service(http)
    _read_clock(device, service, url)
    info = service.ask(url, "<tds:GetDeviceInformation/>", "device information")
    device.vendor = VENDOR_ONVIF
    device.model = deep_text(info, "Model") or device.model
    device.serial = deep_text(info, "SerialNumber")
    device.set_name(device.name or None)      # the name, if any, came with the discovery answer
    media_url = _media_url(service, url)
    profiles = best_profiles(service.ask(media_url, "<trt:GetProfiles/>", "its video profiles"))
    _fill_channels(device, service, media_url, profiles)


def _fill_channels(device: Device, service: _Service, media_url: str, profiles: List[Dict[str, str]]) -> None:
    single = len(profiles) == 1
    channels = []
    for number, profile in enumerate(profiles, start=1):
        path = _stream(device, service, media_url, profile)
        if path is None:
            continue
        # Profile names ("mainStream") are not camera names. A single camera
        # carries its device name; the inputs of a multi-source device have none.
        channels.append(make_channel(number, device.name if single and device.name else None, device.model,
                                     online=True if single else None,
                                     codec=_CODECS.get(profile["codec"], profile["codec"]),
                                     resolution=profile["resolution"], stream_path=path))
    if not channels:
        raise Unsupported("The device offers no video stream through ONVIF.")
    device.channels = channels
    device.kind = KIND_RECORDER if len(profiles) > 1 else KIND_CAMERA
    if device.kind == KIND_RECORDER:
        device.set_state(STATE_READ, f"Device read through ONVIF: {len(channels)} video sources. "
                                     "ONVIF does not give their names.")
    else:
        device.set_state(STATE_READ, "Camera read through ONVIF.")
