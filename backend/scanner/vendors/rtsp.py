"""Devices that only answer on the video port (RTSP).

identify(): one OPTIONS, no login. read(): one DESCRIBE on the maker's stream
path; the stream counts only when its description contains video.

The login follows the same rules as on the web port: never sent unasked,
only in the scheme of the device's 401, and drawn from the device's one-try
budget (DeviceHttp.spend_login / reject_login). The address sent in the
request never contains the login.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import socket
from dataclasses import dataclass, field
from typing import Dict, Optional

from backend.scanner.http import (
    Challenge,
    DeviceHttp,
    DeviceTimeout,
    HttpError,
    Unsupported,
    parse_challenge,
)
from backend.scanner.models import (
    KIND_CAMERA,
    STATE_READ,
    VENDOR_DAHUA,
    VENDOR_HIKVISION,
    VENDOR_UNKNOWN,
    Device,
    Identity,
    Login,
    ScanContext,
    make_channel,
)

DEFAULT_PORT = 554
# The main stream of the first channel, as each maker names it.
STREAM_PATHS: Dict[str, str] = {
    VENDOR_HIKVISION: "/Streaming/Channels/101",
    VENDOR_DAHUA: "/cam/realmonitor?channel=1&subtype=0",
}
FALLBACK_PATH = "/"

_IO_TIMEOUT_SEC = 3.0
_MAX_HEAD = 16 * 1024
_MAX_BODY = 64 * 1024
_STATUS_LINE = re.compile(r"^RTSP/\d\.\d\s+(\d{3})")
_CODECS = {"H264": "H.264", "H265": "H.265", "HEVC": "H.265", "JPEG": "MJPEG", "MP4V-ES": "MPEG-4"}
_HASHES = {"": "md5", "MD5": "md5", "SHA-256": "sha256"}


@dataclass
class RtspReply:
    status: int
    headers: Dict[str, str] = field(default_factory=dict)      # keys in lower case
    body: str = ""

    @property
    def challenge(self) -> Challenge:
        return parse_challenge(self.headers.get("www-authenticate"))


@dataclass
class StreamInfo:
    has_video: bool = False
    codec: str = ""
    resolution: str = ""


# ── one connection ───────────────────────────────────────────────

class RtspConnection:
    """One TCP connection for a few RTSP requests. Every read and write has a timeout."""

    def __init__(self, http: DeviceHttp) -> None:
        self._http = http
        self._sock: Optional[socket.socket] = None
        self._buffer = b""
        self._cseq = 0

    def __enter__(self) -> "RtspConnection":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass                          # closing a dead connection: nothing left to do
            self._sock = None

    def url(self, path: str) -> str:
        host = f"[{self._http.host}]" if ":" in self._http.host else self._http.host
        return f"rtsp://{host}:{self._http.rtsp_port or DEFAULT_PORT}{path if path.startswith('/') else '/' + path}"

    def _connected(self) -> socket.socket:
        if self._sock is None:
            timeout = self._http.io_timeout(self._http.connect_timeout)
            self._sock = socket.create_connection((self._http.host, self._http.rtsp_port or DEFAULT_PORT),
                                                  timeout=timeout)
        return self._sock

    def request(self, method: str, path: str, headers: Optional[Dict[str, str]] = None) -> RtspReply:
        """Send one request and read its answer."""
        self._cseq += 1
        lines = [f"{method} {self.url(path)} RTSP/1.0", f"CSeq: {self._cseq}", "User-Agent: camera-scanner"]
        lines += [f"{key}: {value}" for key, value in (headers or {}).items()]
        self._http.requests_sent += 1
        try:
            sock = self._connected()
            sock.settimeout(self._http.io_timeout(_IO_TIMEOUT_SEC))
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            return self._read_reply(sock)
        except socket.timeout as exc:
            raise DeviceTimeout("The device did not answer on its video port in time.") from exc
        except OSError as exc:
            raise HttpError("The connection to the device's video port failed.") from exc

    def _fill(self, sock: socket.socket) -> None:
        sock.settimeout(self._http.io_timeout(_IO_TIMEOUT_SEC))
        chunk = sock.recv(4096)
        if not chunk:
            raise HttpError("The device closed the video-port connection without an answer.")
        self._buffer += chunk

    def _read_reply(self, sock: socket.socket) -> RtspReply:
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > _MAX_HEAD:
                raise HttpError("The device sent an oversized answer on its video port.")
            self._fill(sock)
        head, _, self._buffer = self._buffer.partition(b"\r\n\r\n")
        reply = _parse_head(head.decode("utf-8", errors="replace"))
        length = _content_length(reply.headers)
        if length > _MAX_BODY:
            raise HttpError("The device sent an oversized answer on its video port.")
        while len(self._buffer) < length:
            self._fill(sock)
        reply.body = self._buffer[:length].decode("utf-8", errors="replace")
        self._buffer = self._buffer[length:]
        return reply


def _parse_head(head: str) -> RtspReply:
    lines = head.split("\r\n")
    matched = _STATUS_LINE.match(lines[0]) if lines else None
    if not matched:
        raise Unsupported("The device does not speak RTSP on its video port.")
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        key, found, value = line.partition(":")
        if not found:
            continue
        name = key.strip().lower()
        # Two challenges arrive as two header lines; keep both.
        headers[name] = f"{headers[name]}, {value.strip()}" if name in headers else value.strip()
    return RtspReply(status=int(matched.group(1)), headers=headers)


def _content_length(headers: Dict[str, str]) -> int:
    try:
        return max(0, int(headers.get("content-length", "0")))
    except ValueError:
        return 0


# ── login header ─────────────────────────────────────────────────

def _hex(algorithm: str, text: str) -> str:
    return hashlib.new(algorithm, text.encode("utf-8"), usedforsecurity=False).hexdigest()


def digest_header(login: Login, challenge: Dict[str, str], method: str, uri: str) -> Optional[str]:
    """The Authorization value for a Digest challenge; None when the device asks for a variant not spoken here."""
    algorithm = _HASHES.get(challenge.get("algorithm", "").upper())
    realm, nonce = challenge.get("realm"), challenge.get("nonce")
    if algorithm is None or realm is None or not nonce:
        return None
    ha1 = _hex(algorithm, f"{login.username}:{realm}:{login.password}")
    ha2 = _hex(algorithm, f"{method}:{uri}")
    parts = [f'username="{login.username}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{uri}"']
    qop = [item.strip() for item in challenge.get("qop", "").split(",") if item.strip()]
    if not qop:
        response = _hex(algorithm, f"{ha1}:{nonce}:{ha2}")
    elif "auth" in qop:
        cnonce, count = os.urandom(8).hex(), "00000001"
        response = _hex(algorithm, f"{ha1}:{nonce}:{count}:{cnonce}:auth:{ha2}")
        parts += ["qop=auth", f"nc={count}", f'cnonce="{cnonce}"']
    else:
        return None
    parts.append(f'response="{response}"')
    if challenge.get("opaque"):
        parts.append(f'opaque="{challenge["opaque"]}"')
    if challenge.get("algorithm"):
        parts.append(f'algorithm={challenge["algorithm"]}')
    return "Digest " + ", ".join(parts)


def _login_header(login: Login, challenge: Challenge, method: str, uri: str) -> str:
    """Digest when offered, Basic only when the device asked for Basic."""
    if challenge.wants_digest:
        header = digest_header(login, challenge.digest, method, uri)
        if header:
            return header
    elif challenge.wants_basic:
        token = base64.b64encode(f"{login.username}:{login.password}".encode("utf-8")).decode("ascii")
        return "Basic " + token
    raise Unsupported("The device asks for a kind of login this scanner does not speak.")


# ── stream description ───────────────────────────────────────────

def parse_sdp(text: str) -> StreamInfo:
    """Whether a stream description has video, and its codec and picture size when it says so."""
    info = StreamInfo()
    in_video = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("m="):
            in_video = line.startswith("m=video")
            info.has_video = info.has_video or in_video
            if in_video and not info.codec and line.split()[-1:] == ["26"]:
                info.codec = "MJPEG"          # payload type 26 is JPEG and needs no rtpmap line
        elif in_video and line.startswith("a=rtpmap:") and not info.codec:
            name = line.partition(" ")[2].partition("/")[0].upper()
            info.codec = _CODECS.get(name, name)
        elif in_video and not info.resolution:
            size = re.match(r"a=(?:x-dimensions|framesize):\s*(?:\d+\s+)?(\d+)\s*[,x-]\s*(\d+)", line)
            if size:
                info.resolution = f"{size.group(1)}x{size.group(2)}"
    return info


def describe(http: DeviceHttp, path: str) -> StreamInfo:
    """One DESCRIBE of this path; with the login only when the device asks for it."""
    accept = {"Accept": "application/sdp"}
    if http.login_rejected:
        http.offer_login()                    # raises: a device that refused the login is not asked again
    with RtspConnection(http) as connection:
        reply = connection.request("DESCRIBE", path, accept)
        if reply.status == 401:
            login = http.offer_login()        # raises when there is none, or when it was already refused
            header = _login_header(login, reply.challenge, "DESCRIBE", connection.url(path))
            http.spend_login()
            reply = connection.request("DESCRIBE", path, dict(accept, Authorization=header))
            if reply.status == 401:
                raise http.reject_login("The login was refused on the device's video port.")
            if reply.status in (200, 404):
                http.confirm_login()          # answered the request itself: the device took the login
    if reply.status != 200:
        raise Unsupported(f"The device has no stream at the usual address (RTSP {reply.status}).")
    info = parse_sdp(reply.body)
    if not info.has_video:
        raise Unsupported("The device answered, but the stream it describes has no video.")
    return info


# ── identify / read ──────────────────────────────────────────────

def _vendor_of(text: str) -> str:
    lowered = text.lower()
    if "hikvision" in lowered:
        return VENDOR_HIKVISION
    if "dahua" in lowered:
        return VENDOR_DAHUA
    return VENDOR_UNKNOWN


def identify(http: DeviceHttp) -> Optional[Identity]:
    """One OPTIONS without a login; None when nothing on the port speaks RTSP."""
    try:
        with RtspConnection(http) as connection:
            reply = connection.request("OPTIONS", FALLBACK_PATH)
    except Unsupported:
        return None
    server = reply.headers.get("server", "")
    realm = reply.challenge.realm
    return Identity(vendor=_vendor_of(f"{server} {realm}"), needs_login=True if reply.status == 401 else None,
                    sure=False, kind=KIND_CAMERA, server=server, realm=realm, evidence="video port answer")


def stream_path_for(vendor: str) -> str:
    return STREAM_PATHS.get(vendor, FALLBACK_PATH)


def read(device: Device, http: DeviceHttp, ctx: ScanContext) -> None:
    """One DESCRIBE on the maker's stream path. Raises HttpError kinds; the caller turns them into a state."""
    path = stream_path_for(device.vendor)
    info = describe(http, path)
    device.kind = KIND_CAMERA
    # Nothing on this port tells the camera's name.
    device.channels = [make_channel(1, None, device.model, online=True, codec=info.codec,
                                    resolution=info.resolution, stream_path=path)]
    device.set_state(STATE_READ, "Camera read through its video port; it has no name that could be read.")
