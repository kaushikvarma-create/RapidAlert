"""Talking to one device: its addresses, its time limit and its one chance for a login.

A DeviceHttp is made per device per scan and owns everything that must be
decided once for that device:

  * where it is (web port, plain or TLS, RTSP port, announced ONVIF addresses);
  * one redirect from plain http to https on the same device - cameras answer
    http with "go to https";
  * time: every network call has a timeout, and none starts after the
    device's deadline or after the scan was cancelled. A call that is still
    running at that moment is ended from outside (see "Ending an exchange
    whose time is up"): a device that drips its answer a few bytes at a
    time would otherwise never run into a timeout;
  * the login. It is never sent unasked: a request goes out without it, and
    only when the device answers 401 with a Digest or Basic challenge is the
    request repeated with the scheme the device asked for;
  * the lock-out budget. Recorders lock an account after a few wrong
    passwords. After ONE refused login on a device every further call that
    would send the login fails at once with LoginRejected, without touching
    the network. RTSP and ONVIF logins draw from the same budget through
    spend_login() / reject_login(), and say through confirm_login() that the
    device took the login. A login that went out and was neither taken nor
    clearly refused is not put on the wire a second time: spend_login()
    refuses with LoginUnconfirmed, whichever reader or protocol asks.

Nothing here writes a login into an address, a message or a log line.
"""
from __future__ import annotations

import re
import socket
import ssl
import threading
import time
import urllib.parse
import warnings
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import requests
import urllib3
from requests.adapters import HTTPAdapter
from requests.auth import AuthBase, HTTPBasicAuth, HTTPDigestAuth
from requests.utils import parse_dict_header
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from backend.scanner.models import Device, Login
from backend.scanner.settings import ScannerSettings

_REDIRECTS = (301, 302, 303, 307, 308)
_USER_AGENT = "camera-scanner"
_CHUNK = 16384
_SCHEME_WORD = re.compile(r"(?:^|,)\s*(digest|basic|negotiate|ntlm|bearer)(?=\s|$)", re.IGNORECASE)
# A 403 after a login was sent means "this login is refused" only when the
# device says so; "not supported" and "no permission for this" are 403 as well.
_REFUSAL_WORDS = ("lock", "unauthor", "badauth", "invalid user", "password", "authentication fail", "login fail")
_NOT_A_REFUSAL = ("notsupport", "not support", "lowprivilege", "invalidoperation")
# The stopper thread looks at cancel events this often, and ends this long after its last exchange.
_STOPPER_TICK_SEC = 0.2
_STOPPER_IDLE_EXIT_SEC = 0.5


# ── Failures ─────────────────────────────────────────────────────

class HttpError(Exception):
    """The device could not be asked, or its answer was unusable. The text is plain and holds no login."""


class Unsupported(HttpError):
    """The device does not speak what was tried."""


class DeviceTimeout(HttpError):
    """The device did not answer in time."""


class DeadlineExceeded(DeviceTimeout):
    """The time allowed for this device is used up."""


class ScanCancelled(HttpError):
    """The scan was cancelled before this call was made."""


class LoginNeeded(HttpError):
    """The device asks for a login and there is none to offer."""


class LoginRejected(HttpError):
    """The device refused the login. No further login is sent to it in this scan."""


class LoginUnconfirmed(HttpError):
    """The login went out and the device's answer does not say whether it was taken.

    It may have counted as a failed login on the device, so the login is not
    sent to this device again in this scan - not for the next address of the
    same reader and not by another reader either.
    """


# ── Answers ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class Challenge:
    """What a 401 asks for."""

    schemes: Tuple[str, ...] = ()             # lower case, in the order the device listed them
    realm: str = ""
    digest: Dict[str, str] = field(default_factory=dict)     # the Digest parameters, when Digest was offered

    @property
    def wants_digest(self) -> bool:
        return "digest" in self.schemes and bool(self.digest.get("nonce"))

    @property
    def wants_basic(self) -> bool:
        return "basic" in self.schemes


def parse_challenge(header_value: Optional[str]) -> Challenge:
    """Read a WWW-Authenticate value; several challenges in one value are handled."""
    value = header_value or ""
    marks = list(_SCHEME_WORD.finditer(value))
    schemes: List[str] = []
    params: Dict[str, Dict[str, str]] = {}
    for index, mark in enumerate(marks):
        scheme = mark.group(1).lower()
        end = marks[index + 1].start() if index + 1 < len(marks) else len(value)
        schemes.append(scheme)
        params.setdefault(scheme, {str(k).lower(): (v or "") for k, v in
                                   parse_dict_header(value[mark.end():end].strip(" ,")).items()})
    digest = params.get("digest", {})
    realm = digest.get("realm") or params.get("basic", {}).get("realm", "")
    return Challenge(schemes=tuple(schemes), realm=realm, digest=digest)


@dataclass(frozen=True)
class HttpReply:
    """One answer of a device."""

    status: int
    headers: Mapping[str, str]                # keys in lower case
    body: bytes
    url: str                                  # never contains a login
    login_sent: bool = False

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    def text(self) -> str:
        """The body as UTF-8; bytes that are not valid are replaced, never fatal."""
        return self.body.decode("utf-8", errors="replace")

    @property
    def challenge(self) -> Challenge:
        return parse_challenge(self.header("www-authenticate"))


# ── TLS as cameras speak it ──────────────────────────────────────

_setup_lock = threading.Lock()
_tls_context: Optional[ssl.SSLContext] = None
_tls_ready = False


def _build_tls_context() -> Optional[ssl.SSLContext]:
    """A TLS setup that accepts what cameras offer: their own certificate, old protocol versions, short keys.

    Without it a current OpenSSL refuses many cameras outright, and a camera
    that sends plain http to https could then not be read at all.
    """
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
        context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            context.minimum_version = ssl.TLSVersion.TLSv1
        return context
    except (ssl.SSLError, ValueError, AttributeError):
        return None                           # this OpenSSL cannot be loosened: use the library's own setup


def _camera_tls_context() -> Optional[ssl.SSLContext]:
    """Built once, on first use (never at import), and shared: a context may be used from many threads."""
    global _tls_context, _tls_ready
    with _setup_lock:
        if not _tls_ready:
            _tls_context = _build_tls_context()
            # Certificates of cameras are never checked (they are self-made),
            # so the library would print one warning per request.
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            _tls_ready = True
        return _tls_context


# ── Ending an exchange whose time is up ──────────────────────────
# Every read from a device has a timeout, but the timeout starts again with
# each few bytes that arrive. A device that drips its answer (headers or
# body) could so keep a worker thread and a socket for as long as it likes,
# far beyond the device's deadline, and such a thread also holds up a clean
# stop of the program. So one small thread watches the exchanges in flight
# and shuts the connection of every exchange whose device has no time left or
# whose scan was cancelled; the read that was blocked then fails at once.
#
# Which connection carries a request is learned where the library hands the
# request to it (_make_request of its connection pool, the same in urllib3 1.26
# and 2.x). Should a later version do that elsewhere, exchanges are simply no
# longer cut - and the "dripping" tests fail, which is how it would be noticed.

_in_flight = threading.local()                # .client: the DeviceHttp whose request this thread is sending


def _note_connection(connection: Any) -> None:
    """Called right before a request goes out: remember which connection carries it."""
    client = getattr(_in_flight, "client", None)
    if client is not None:
        client.carried_by(connection)


class _WatchedHttpPool(HTTPConnectionPool):
    def _make_request(self, conn: Any, *args: Any, **kwargs: Any) -> Any:
        _note_connection(conn)
        return super()._make_request(conn, *args, **kwargs)


class _WatchedHttpsPool(HTTPSConnectionPool):
    def _make_request(self, conn: Any, *args: Any, **kwargs: Any) -> Any:
        _note_connection(conn)
        return super()._make_request(conn, *args, **kwargs)


class _WatchedAdapter(HTTPAdapter):
    """Plain http, through pools that tell the client which connection carries its request."""

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _WatchedHttpPool, "https": _WatchedHttpsPool}


class _CameraTlsAdapter(_WatchedAdapter):
    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        context = _camera_tls_context()
        if context is not None:
            pool_kwargs["ssl_context"] = context
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


class _Stopper:
    """The thread that ends exchanges whose time is up.

    It starts with the first exchange and ends by itself shortly after the
    last one, so nothing of it is left when no scan runs (and nothing runs
    at import).
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._watched: Set["DeviceHttp"] = set()
        self._thread: Optional[threading.Thread] = None

    def watch(self, client: "DeviceHttp") -> None:
        with self._changed:
            self._watched.add(client)
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="camera-scan-stopper", daemon=True)
                try:
                    thread.start()
                except RuntimeError:
                    # No thread to be had right now. The exchange still has its
                    # timeout on every read; the next exchange tries again.
                    return
                self._thread = thread
            self._changed.notify()

    def release(self, client: "DeviceHttp") -> None:
        with self._changed:
            self._watched.discard(client)

    def _run(self) -> None:
        while True:
            with self._changed:
                if not self._watched:
                    self._changed.wait(_STOPPER_IDLE_EXIT_SEC)
                    if not self._watched:
                        self._thread = None
                        return
                due = [client for client in self._watched if client.out_of_time()]
                nap = self._nap(due)
            for client in due:
                client.cut()
            with self._changed:
                self._changed.wait(nap)

    def _nap(self, due: List["DeviceHttp"]) -> float:
        """Until the next look: the tick, or sooner when a deadline falls before it. Lock is held."""
        if due:
            return 0.05                               # cut again shortly, in case the connection was not up yet
        soonest = min((client.remaining() for client in self._watched), default=_STOPPER_TICK_SEC)
        return max(0.01, min(_STOPPER_TICK_SEC, soonest))


_stopper = _Stopper()


# ── Login schemes ────────────────────────────────────────────────

class _ChallengeDigest(HTTPDigestAuth):
    """requests' Digest arithmetic for exactly one request, with the challenge the device has just sent.

    The stock class also re-sends a request by itself when it sees a 401. That
    is switched off here (no hooks are registered): how often a login goes to
    a device is decided in DeviceHttp and nowhere else.
    """

    def __init__(self, login: Login, challenge: Dict[str, str]) -> None:
        super().__init__(login.username, login.password)
        self._challenge = dict(challenge)

    def _header(self, method: str, url: str) -> Optional[str]:
        """The Authorization value; None when the challenge cannot be answered (no realm or nonce,
        an unknown algorithm, a qop other than "auth")."""
        self.init_per_thread_state()
        self._thread_local.chal = self._challenge
        try:
            return self.build_digest_header(method, url) or None
        except KeyError:
            return None                       # a challenge without realm or nonce

    @classmethod
    def can_answer(cls, login: Login, challenge: Dict[str, str], method: str, url: str) -> bool:
        """True when a request can be signed for this challenge. Works on a throw-away copy and sends
        nothing, so it may be asked before the login is counted as sent."""
        return cls(login, challenge)._header(method, url) is not None

    def __call__(self, r: Any) -> Any:
        header = self._header(r.method, r.url)
        if not header:
            raise Unsupported("The device asks for a kind of login this scanner does not speak.")
        r.headers["Authorization"] = header
        return r


def _refuses_login(reply: HttpReply) -> bool:
    """True when the answer to a request that carried the login says the login was not accepted."""
    if reply.status == 401:
        return True
    if reply.status != 403:
        return False
    text = reply.body[:4096].decode("utf-8", errors="replace").lower()
    if any(word in text for word in _NOT_A_REFUSAL):
        return False
    return any(word in text for word in _REFUSAL_WORDS)


def _accepts_login(reply: HttpReply) -> bool:
    """True when the answer to a request that carried the login shows the device took the login.

    That is: it answered the request itself (2xx, 3xx), said the address is
    not there (404 - devices check the login before they look for the page),
    or said "not supported" / "no permission for this". A bare 403, a 400 or
    a server error says nothing either way.
    """
    if reply.status < 400 or reply.status == 404:
        return True
    if reply.status != 403:
        return False
    text = reply.body[:4096].decode("utf-8", errors="replace").lower()
    return any(word in text for word in _NOT_A_REFUSAL)


# ── The per-device client ────────────────────────────────────────

class DeviceHttp:
    """Everything one scan needs to talk to one device. Use from one thread at a time; close() when done."""

    def __init__(self, host: str, *, http_port: Optional[int] = 80, https: bool = False,
                 rtsp_port: Optional[int] = 554, onvif_urls: Iterable[str] = (), login: Optional[Login] = None,
                 deadline: Optional[float] = None, cancel: Optional[threading.Event] = None,
                 connect_timeout: float = 1.5, read_timeout: float = 4.0,
                 max_bytes: int = 4 * 1024 * 1024) -> None:
        self.host = host
        self.port: Optional[int] = http_port          # web port; None: the device has no web interface
        self.https = bool(https)
        self.rtsp_port = rtsp_port
        self.onvif_urls: List[str] = list(onvif_urls)
        self.login = login
        self.deadline = deadline                      # a time.monotonic() value, or None
        self.connect_timeout = float(connect_timeout)
        self.read_timeout = float(read_timeout)
        self.max_bytes = int(max_bytes)
        self.requests_sent = 0                        # network exchanges made (also counts RTSP and ONVIF calls)
        self.login_sent = False                       # the login went out at least once
        self.login_accepted = False                   # a request that carried the login was taken by the device
        self.login_rejected = False
        self.authenticated_failures = 0
        self._cancel = cancel
        self._moved = False                           # the one redirect has been used
        self._session: Optional[requests.Session] = None
        self._live: Any = None                        # the connection that carries the exchange in flight
        self._was_cut = False                         # the stopper ended the exchange in flight

    @classmethod
    def for_device(cls, device: Device, *, login: Optional[Login], settings: ScannerSettings,
                   deadline: Optional[float] = None, cancel: Optional[threading.Event] = None) -> "DeviceHttp":
        """A client for this device, on the ports the device record names (tests point them at local fakes)."""
        if deadline is None:
            deadline = time.monotonic() + settings.device_deadline_sec
        return cls(device.ip, http_port=device.http_port, https=device.https, rtsp_port=device.rtsp_port,
                   onvif_urls=device.onvif_urls, login=login, deadline=deadline, cancel=cancel,
                   connect_timeout=settings.http_connect_timeout_sec, read_timeout=settings.http_read_timeout_sec,
                   max_bytes=settings.max_response_bytes)

    def __enter__(self) -> "DeviceHttp":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    # where
    @property
    def has_web(self) -> bool:
        return self.port is not None

    @property
    def base_url(self) -> str:
        return f"{'https' if self.https else 'http'}://{self._host_text()}:{self.port}"

    def _host_text(self) -> str:
        return f"[{self.host}]" if ":" in self.host else self.host

    def same_device(self, url: str) -> bool:
        """True when this absolute address is on the device itself. A login is never sent anywhere else."""
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return False
        return parts.scheme in ("http", "https") and (parts.hostname or "").lower() == self.host.lower()

    # time
    def remaining(self) -> float:
        """Seconds left for this device (a large number when there is no deadline)."""
        return 3600.0 if self.deadline is None else self.deadline - time.monotonic()

    def out_of_time(self) -> bool:
        """True when no further call may be started: the scan was cancelled or the device's time is used up."""
        return (self._cancel is not None and self._cancel.is_set()) or self.remaining() <= 0

    def _stopped(self) -> HttpError:
        """Why no call may run any more, as the error to raise."""
        if self._cancel is not None and self._cancel.is_set():
            return ScanCancelled("The scan was cancelled.")
        return DeadlineExceeded("The time allowed for this device is used up.")

    def check_alive(self) -> None:
        """Raise when no further call may be started."""
        if self.out_of_time():
            raise self._stopped()

    # ending an exchange from outside (called by the stopper thread)
    def carried_by(self, connection: Any) -> None:
        """Remember the connection that carries the exchange in flight, so it can be cut."""
        self._live = connection

    def cut(self) -> None:
        """End the exchange in flight by shutting its connection; the blocked read then fails at once.

        Safe to call at any moment and more than once. While the connection
        is still being set up there is nothing to shut yet: the connect
        timeout bounds that part, and the stopper calls again.
        """
        self._was_cut = True
        sock = getattr(self._live, "sock", None)
        if sock is None:
            return
        try:
            # Below TLS on purpose: the secure layer's own state is left to the thread that reads.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass                                      # already closed, or not connected yet: nothing to cut

    def io_timeout(self, limit: float) -> float:
        """A socket timeout: `limit`, shortened so the call cannot outlast the device's deadline."""
        self.check_alive()
        return max(0.05, min(float(limit), self.remaining()))

    # login budget (shared by HTTP, ONVIF and RTSP)
    def offer_login(self) -> Login:
        """The login, when it may still be offered to this device. Marks nothing and uses no network.

        Raises LoginRejected when this device has already refused it,
        LoginNeeded when there is no login to offer.
        """
        if self.login_rejected:
            raise LoginRejected("The login was refused by this device; it is not tried again.")
        if self.login is None:
            raise LoginNeeded("The device asks for a login.")
        return self.login

    def spend_login(self) -> Login:
        """Call right before the login is put on the wire, whatever the protocol (same errors as offer_login).

        This is where "one login try per device" is kept. A login that went
        out and was taken (confirm_login) may go out again as often as the
        reading needs: every call is an unsigned request, the device's 401
        and the signed request. But while the login has gone out and the
        device has neither taken nor clearly refused it, it does not go out
        a second time: LoginUnconfirmed is raised and nothing is sent. Call
        it only when the request is ready to leave - a login that could not
        be put into a request has not been sent.
        """
        login = self.offer_login()
        if self.login_sent and not self.login_accepted:
            raise LoginUnconfirmed("The login had already been sent to this device, and its answer did not say "
                                   "whether the login was accepted.")
        self.login_sent = True
        return login

    def reject_login(self, detail: str = "") -> LoginRejected:
        """Record that the device refused the login; returns the exception for the caller to raise."""
        self.login_rejected = True
        self.authenticated_failures += 1
        return LoginRejected(detail or "The login was refused by this device.")

    def confirm_login(self) -> None:
        """Record that the device took the login (an answer to a request that carried it shows so)."""
        self.login_accepted = True

    @property
    def login_unconfirmed(self) -> bool:
        """True when the login went out and the device neither took it nor clearly refused it."""
        return self.login_sent and not self.login_accepted and not self.login_rejected

    def scrub(self, text: object) -> str:
        """text without the password, for messages built from library or device texts."""
        return self.login.scrub(text) if self.login is not None else str(text)

    # requests
    def get(self, path: str, *, auth: bool = False, headers: Optional[Mapping[str, str]] = None) -> HttpReply:
        """GET a path on the device (or an absolute address on the same device).

        auth=False: the login is never sent; a 401 comes back as the reply.
        auth=True: sent without the login first, and with it only when the
        device answers with a Digest or Basic challenge.
        """
        return self._request("GET", path, None, headers, auth)

    def post(self, path: str, body: bytes, *, auth: bool = False,
             headers: Optional[Mapping[str, str]] = None) -> HttpReply:
        """POST a body; the login rules are those of get()."""
        return self._request("POST", path, body, headers, auth)

    def _request(self, method: str, target: str, body: Optional[bytes], headers: Optional[Mapping[str, str]],
                 auth: bool) -> HttpReply:
        self.check_alive()
        if auth and self.login_rejected:
            raise LoginRejected("The login was refused by this device; it is not tried again.")
        reply = self._send(method, target, body, headers, None)
        if not auth or reply.status != 401:
            return reply
        return self._answer_challenge(method, target, body, headers, reply.challenge)

    def _answer_challenge(self, method: str, target: str, body: Optional[bytes],
                          headers: Optional[Mapping[str, str]], challenge: Challenge) -> HttpReply:
        """Repeat the request once with the login, in the scheme the device asked for."""
        login = self.offer_login()
        if not (challenge.wants_digest or challenge.wants_basic):
            raise Unsupported("The device asks for a kind of login this scanner does not speak.")
        # Digest is preferred when both are offered. Whether it can be signed is found out before
        # the login counts as sent: a challenge that cannot be answered sends nothing.
        if challenge.wants_digest and not _ChallengeDigest.can_answer(login, challenge.digest, method,
                                                                      self._url(target)):
            raise Unsupported("The device asks for a kind of login this scanner does not speak.")
        try:
            # Header lines are Latin-1. Digest puts the user name into one as it is, Basic the password too.
            (login.username if challenge.wants_digest else login.username + login.password).encode("latin-1")
        except UnicodeEncodeError:
            raise Unsupported("The device asks for a kind of login this scanner does not speak.") from None
        login = self.spend_login()
        signer: AuthBase
        if challenge.wants_digest:
            signer = _ChallengeDigest(login, challenge.digest)
        else:
            signer = HTTPBasicAuth(login.username, login.password)
        reply = self._send(method, target, body, headers, signer)
        if _refuses_login(reply):
            raise self.reject_login()
        if _accepts_login(reply):
            self.confirm_login()
        return reply

    def _url(self, target: str) -> str:
        if target.startswith(("http://", "https://")):
            if not self.same_device(target):
                raise HttpError("The device pointed to another address; it was not followed.")
            return target
        if not self.has_web:
            raise Unsupported("The device has no web interface.")
        return self.base_url + (target if target.startswith("/") else "/" + target)

    def _send(self, method: str, target: str, body: Optional[bytes], headers: Optional[Mapping[str, str]],
              signer: Optional[AuthBase]) -> HttpReply:
        """One exchange, plus - once per device, and never with a login attached - the move to https."""
        reply = self._exchange(method, self._url(target), body, headers, signer)
        relative = not target.startswith(("http://", "https://"))
        if signer is None and relative and not self._moved and reply.status in _REDIRECTS:
            moved_to = self._other_origin(reply.header("location"))
            if moved_to is not None:
                self._moved = True
                self.https, self.port = moved_to
                reply = self._exchange(method, self._url(target), body, headers, None)
        return reply

    def _other_origin(self, location: str) -> Optional[Tuple[bool, int]]:
        """(https, port) when the redirect names another port or scheme on this same device, else None.

        The same request is then repeated there. A redirect to another host,
        or to another page on the same origin, is not followed.
        """
        if not location or not self.same_device(location):
            return None
        parts = urllib.parse.urlsplit(location)
        https = parts.scheme == "https"
        try:
            port = parts.port or (443 if https else 80)
        except ValueError:
            return None
        return None if (https, port) == (self.https, self.port) else (https, port)

    def _client(self) -> requests.Session:
        if self._session is None:
            session = requests.Session()
            # No proxy, no ~/.netrc: a login from the machine's own files must
            # never be sent to a device by the library on its own.
            session.trust_env = False
            session.headers.update({"User-Agent": _USER_AGENT, "Accept": "*/*"})
            # max_retries=0: a request, above all one carrying a login, is never repeated silently.
            session.mount("https://", _CameraTlsAdapter(pool_connections=2, pool_maxsize=2, max_retries=0))
            session.mount("http://", _WatchedAdapter(pool_connections=2, pool_maxsize=2, max_retries=0))
            self._session = session
        return self._session

    def _exchange(self, method: str, url: str, body: Optional[bytes], headers: Optional[Mapping[str, str]],
                  signer: Optional[AuthBase]) -> HttpReply:
        """Send one request and read the whole answer, within the time and size limits."""
        timeouts = (self.io_timeout(self.connect_timeout), self.io_timeout(self.read_timeout))
        self.requests_sent += 1
        self._live, self._was_cut = None, False
        _in_flight.client = self
        _stopper.watch(self)                          # from here on the exchange is ended when the time is up
        try:
            response = self._client().request(method, url, data=body, headers=dict(headers or {}), auth=signer,
                                              timeout=timeouts, verify=False, allow_redirects=False, stream=True)
            try:
                payload = self._read_body(response)
            finally:
                response.close()
        except (HttpError, requests.exceptions.RequestException, OSError, ValueError) as exc:
            failure = self._failure(exc)
            if failure is exc:
                raise
            raise failure from exc
        finally:
            _stopper.release(self)
            _in_flight.client = None
            self._live = None
        if self._was_cut:
            # The connection was shut while the answer was read. The library may hand back what
            # it had until then as if it were the whole answer (headers that end early count as
            # complete to it): that is not an answer to work with.
            raise self._stopped()
        return HttpReply(status=response.status_code,
                         headers={str(key).lower(): str(value) for key, value in response.headers.items()},
                         body=payload, url=url, login_sent=signer is not None)

    def _failure(self, exc: Exception) -> HttpError:
        """What ended an exchange, as a plain sentence that holds no login."""
        if self._was_cut:
            return self._stopped()                    # whatever the library made of the cut connection
        if isinstance(exc, HttpError):
            return exc
        if isinstance(exc, requests.exceptions.Timeout):
            return self._timed_out()
        if isinstance(exc, requests.exceptions.SSLError):
            return HttpError("The secure connection to the device could not be set up.")
        if isinstance(exc, requests.exceptions.ConnectionError):
            cause = exc.args[0] if exc.args else None
            if isinstance(cause, urllib3.exceptions.TimeoutError) or "timed out" in str(exc).lower():
                return self._timed_out()              # a time-out while the body was being read
            return HttpError("The connection to the device failed.")
        return HttpError(self.scrub(f"The request to the device failed ({type(exc).__name__})."))

    def _timed_out(self) -> DeviceTimeout:
        if self.remaining() <= 0:
            return DeadlineExceeded("The time allowed for this device is used up.")
        return DeviceTimeout("The device did not answer in time.")

    def _read_body(self, response: requests.Response) -> bytes:
        chunks: List[bytes] = []
        size = 0
        for chunk in response.iter_content(_CHUNK):
            size += len(chunk)
            if size > self.max_bytes:
                raise HttpError("The device sent more data than the scanner accepts.")
            chunks.append(chunk)
            # A device that drips its answer slowly must not outlast its deadline.
            self.check_alive()
        return b"".join(chunks)
