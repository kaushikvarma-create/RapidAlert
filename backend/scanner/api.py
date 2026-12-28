"""The scanner's web routes, and the rules for adding a scanned camera to the system.

build_router() gives the routes under /api/scanner; every one of them needs
an administrator. Nothing that leaves through these routes holds a login:
jobs are sent as ScanJob.to_public(), and a camera is added by naming a
device and a channel of a job - the address with its login is put together
on the server.

The scanner never writes the camera list itself. The program around it
supplies `deps.add_cameras`; add_scanned_cameras() below holds the rules that
callback has to keep (never overwrite a camera, never add a stream twice) and
works on any object that looks like the camera manager, so it can be tested
without the application.
"""
from __future__ import annotations

import inspect
import re
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from backend.scanner import naming
from backend.scanner.models import KIND_RECORDER, Login, ScanJob, ScanRequest
from backend.scanner.preview import NoPicture, Preview, PreviewBusy, Previews
from backend.scanner.service import ScanBusy, ScanService

ADDED = "added"
EXISTS = "exists"
NAME_TAKEN = "name_taken"
INVALID = "invalid"
NOT_FOUND = "not_found"
FAILED = "failed"            # the system could not do it (not the operator's input): shown as "Not added"

MAX_ADD_ITEMS = 1024
_MAX_TARGETS = 256
_STREAM_SCHEMES = ("rtsp", "rtsps")
_HIDDEN = "***"
# The program around the scanner fills ${NAME} in a camera address with stored values (the camera
# login is written that way). The login placeholder must stay the ONLY such text in an address
# built here: a stream path comes from a device, and a device must not be able to make the system
# put any other stored value - a token, a key - into an address that is saved and shown.
_STORED_VALUE_MARK = "${"
_HOST_TEXT = re.compile(r"^\[?[A-Za-z0-9._:\-]+\]?$")

AddRequest = Dict[str, Any]   # {ip, channel, name, host, port, path, camera_host, login: Optional[Login]}
AddOutcome = Dict[str, Any]   # {status, detail, name, configured_as}


@dataclass
class ScannerDeps:
    """What the program around the scanner supplies to the routes.

    add_cameras(requests) -> one outcome per request, in the same order (see
    add_scanned_cameras). It may be a plain function or a coroutine function.
    """

    add_cameras: Callable[[List[AddRequest]], Any]


# ── stream addresses ─────────────────────────────────────────────

def _split_plainly(text: str) -> Optional[Dict[str, Any]]:
    """The parts of an rtsp address as the library reads it; None when that gives no usable host and port."""
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in _STREAM_SCHEMES or not parts.hostname:
        return None
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return {"host": parts.hostname, "port": port or naming.DEFAULT_RTSP_PORT, "path": path,
            "username": urllib.parse.unquote(parts.username or ""),
            "password": urllib.parse.unquote(parts.password or "")}


def _login_cut_short(text: str) -> bool:
    """True for "scheme://name:" followed at once by a path that holds an '@'.

    That is what a login whose password begins with a raw '/' looks like to
    the library: it reads the user name as the host.
    """
    rest = text.partition("://")[2]
    ends = [position for position in (rest.find(mark) for mark in "/?#") if position >= 0]
    cut = min(ends) if ends else len(rest)
    return rest[:cut].endswith(":") and "@" not in rest[:cut] and "@" in rest[cut:]


def _split_after_login(text: str) -> Optional[Dict[str, Any]]:
    """For an address whose login holds a raw '/', '?' or '#': everything up to the last '@' is the login.

    Such a login is not valid in an address, but stored passwords are
    written that way and the cameras work with them. The library then takes
    a piece of the password for the host; here the host is what follows the
    last '@'.
    """
    scheme, mark, rest = text.partition("://")
    login, at, address = rest.rpartition("@")
    if not mark or not at:
        return None
    parts = _split_plainly(f"{scheme}://{address}")
    if parts is None:
        return None
    user, _colon, password = login.partition(":")
    parts["username"], parts["password"] = urllib.parse.unquote(user), urllib.parse.unquote(password)
    return parts


def split_stream_address(url: object) -> Optional[Dict[str, Any]]:
    """{host, port, path, username, password} of an rtsp address; None for anything else.

    User name and password come back decoded, so a login can be compared
    however it was percent-encoded in the address.
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    plain = _split_plainly(text)
    if plain is not None and not _login_cut_short(text):
        return plain
    return _split_after_login(text) or plain


def stream_address(host: str, port: int, path: str, login_text: str = "") -> str:
    """The rtsp address of a stream. login_text is what stands before the '@' (a placeholder, never typed here).

    Raises ValueError when host or path hold the mark of a stored value (see
    _STORED_VALUE_MARK): only login_text may carry one.
    """
    if _STORED_VALUE_MARK in host or _STORED_VALUE_MARK in path:
        raise ValueError("a stream address must not name a stored value outside its login")
    host_text = f"[{host}]" if ":" in host else host
    route = path if path.startswith("/") else "/" + path
    return "rtsp://" + (f"{login_text}@" if login_text else "") + f"{host_text}:{int(port)}{route}"


def known_cameras(camera_configs: Iterable[Mapping[str, Any]], logins: Iterable[Login]) -> List[Dict[str, Any]]:
    """The configured cameras as the scanner wants them: {name, host, port, path, login_label}.

    login_label names the stored login a camera's address carries, or is None
    (no login, another login, or a ${NAME} that has no value).
    """
    labels = {(login.username, login.password): login.label for login in logins}
    cameras: List[Dict[str, Any]] = []
    for camera in camera_configs or ():
        name = str(camera.get("name") or "")
        parts = split_stream_address(camera.get("url"))
        if not name or parts is None:
            continue
        cameras.append({"name": name, "host": parts["host"], "port": parts["port"], "path": parts["path"],
                        "login_label": labels.get((parts["username"], parts["password"]))})
    return cameras


# ── adding cameras ───────────────────────────────────────────────

def clean_camera_name(name: object) -> Optional[str]:
    """The name as the configuration takes it; None when nothing usable was typed."""
    if not isinstance(name, str) or not any(char.isalnum() for char in name):
        return None
    return naming.config_name(name)


def _plain_camera(name: str, url: str) -> Dict[str, Any]:
    return {"name": name, "url": url, "enabled": True}


class _CameraBook:
    """The names and streams that are taken: the configured cameras plus those added in this request."""

    def __init__(self, camera_configs: Iterable[Mapping[str, Any]],
                 name_key: Optional[Callable[[str], str]]) -> None:
        self._name_key = name_key
        self._names: Dict[str, str] = {}
        self._keys: Dict[str, str] = {}
        self._streams: Dict[Tuple[str, int, str], str] = {}
        configured: List[Dict[str, Any]] = []
        for camera in camera_configs or ():
            name = str(camera.get("name") or "")
            if not name:
                continue
            parts = split_stream_address(camera.get("url"))
            if parts is None:
                self._record_name(name)               # a file or another kind of source: only its name is taken
            else:
                self.record(name, parts["host"], parts["port"], parts["path"])
                configured.append({"name": name, "host": parts["host"]})
        # Address -> camera, for the cameras that were configured before this request.
        self._hosts: Dict[str, str] = naming.known_camera_hosts(configured)

    def _record_name(self, name: str) -> None:
        self._names.setdefault(name.casefold(), name)
        if self._name_key is not None:
            self._keys.setdefault(self._name_key(name), name)

    def record(self, name: str, host: str, port: int, path: str) -> None:
        self._record_name(name)
        self._streams.setdefault(naming.camera_key(host, port, path), name)

    def stream_owner(self, host: str, port: int, path: str) -> Optional[str]:
        """Name of the camera that already uses this stream."""
        return self._streams.get(naming.camera_key(host, port, path))

    def host_owner(self, host: object) -> Optional[str]:
        """Name of a configured camera whose stream is taken from this address (the camera's own address)."""
        return self._hosts.get(host.strip().strip("[]").casefold()) if isinstance(host, str) and host else None

    def name_owner(self, name: str) -> Optional[str]:
        """The camera that has this name, or one too close to it."""
        same = self._names.get(name.casefold())
        return same if same is not None or self._name_key is None else self._keys.get(self._name_key(name))

    def name_clash(self, name: str) -> Optional[str]:
        """A sentence when the name cannot be used because of another camera, else None."""
        same = self._names.get(name.casefold())
        if same is not None:
            return f"Another camera is already called '{same}'. Change the name and add again."
        close = self._keys.get(self._name_key(name)) if self._name_key is not None else None
        if close is not None:
            return (f"The name is too close to the camera '{close}': the two would share one live-view "
                    "address. Change the name and add again.")
        return None


def find_clash(name: str, url: object, camera_configs: Iterable[Mapping[str, Any]],
               name_key: Optional[Callable[[str], str]] = None) -> Optional[Dict[str, str]]:
    """Why a camera of this name and address cannot stand next to the given ones, or None.

    {"reason": "stream" | "name", "camera": the camera in the way, "detail": a sentence}. The same
    rules as for a scanned camera, so a camera typed by hand cannot get past them.
    """
    book = _CameraBook(camera_configs, name_key)
    parts = split_stream_address(url)
    owner = book.stream_owner(parts["host"], parts["port"], parts["path"]) if parts else None
    if owner is not None:
        return {"reason": "stream", "camera": owner, "detail": f"This stream is already the camera '{owner}'."}
    clash = book.name_clash(name)
    if clash is not None:
        return {"reason": "name", "camera": book.name_owner(name) or "", "detail": clash}
    return None


def _outcome(status: str, detail: str, name: str, configured_as: Optional[str] = None) -> AddOutcome:
    return {"status": status, "detail": detail, "name": name, "configured_as": configured_as}


def _valid_stream(request: Mapping[str, Any]) -> Optional[Tuple[str, int, str]]:
    """(host, port, path) when they can make a stream address, else None.

    The path is a device's own text. It is refused when it holds the mark of
    a stored value (see _STORED_VALUE_MARK); the host must look like an
    address or a host name and nothing else.
    """
    host, port, path = request.get("host"), request.get("port"), request.get("path")
    if not isinstance(host, str) or not _HOST_TEXT.match(host.strip()):
        return None
    if not isinstance(path, str) or not path.startswith("/") or _STORED_VALUE_MARK in path:
        return None
    if any(char.isspace() or ord(char) < 32 for char in path):
        return None                           # a blank or a line break would end the address early
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return None
    return host.strip(), port, path


def _add_one(request: Mapping[str, Any], book: _CameraBook, cameras: Any,
             login_text_for: Callable[[Optional[Login]], str],
             new_camera: Callable[[str, str], Dict[str, Any]]) -> AddOutcome:
    """Add one camera, or say why not. The order of the checks is the order of the rules."""
    name = clean_camera_name(request.get("name"))
    if name is None:
        return _outcome(INVALID, "Type a name with letters or digits.", str(request.get("name") or ""))
    stream = _valid_stream(request)
    if stream is None:
        return _outcome(INVALID, "The stream address of this channel is not usable.", name)
    owner = book.stream_owner(*stream)
    if owner is not None:
        return _outcome(EXISTS, f"This stream is already the camera '{owner}'.", name, configured_as=owner)
    owner = book.host_owner(request.get("camera_host"))
    if owner is not None:
        # The same picture, reached the other way: the camera was added through its own address.
        return _outcome(EXISTS, f"The camera behind this channel is already the camera '{owner}'.", name,
                        configured_as=owner)
    clash = book.name_clash(name)
    if clash is not None:
        return _outcome(NAME_TAKEN, clash, name)
    cameras.update_camera(new_camera(name, stream_address(*stream, login_text_for(request.get("login")))))
    book.record(name, *stream)
    return _outcome(ADDED, "", name, configured_as=name)


def add_scanned_cameras(requests: Sequence[Mapping[str, Any]], cameras: Any,
                        placeholder_for: Callable[[str, str], str],
                        new_camera: Callable[[str, str], Dict[str, Any]] = _plain_camera,
                        name_key: Optional[Callable[[str], str]] = None) -> Tuple[List[AddOutcome], int]:
    """Add scanned cameras to the system; returns (one outcome per request, how many were added).

    cameras          the camera manager, or anything with get_config() -> list of {name, url, ...}
                     and update_camera(dict);
    placeholder_for  (user name, password) -> the text that stands for this login in an address
                     that is saved, e.g. "${CAMERA_USERNAME}:${CAMERA_PASSWORD}";
    new_camera       (name, address) -> the camera entry handed to update_camera;
    name_key         optional: names with the same key count as the same name.

    An existing camera is never changed: a name that is in use gives
    'name_taken', a stream that is already a camera gives 'exists'. The caller
    saves the camera list once and tells the pages once, when something was added.
    """
    book = _CameraBook(cameras.get_config(), name_key)
    texts: Dict[Tuple[str, str], str] = {}

    def login_text_for(login: Optional[Login]) -> str:
        if not isinstance(login, Login) or not login.username:
            return ""
        key = (login.username, login.password)
        if key not in texts:                          # one look into the stored logins per login, not per camera
            texts[key] = placeholder_for(login.username, login.password)
        return texts[key]

    outcomes: List[AddOutcome] = []
    added = 0
    for request in requests:
        try:
            outcome = _add_one(request, book, cameras, login_text_for, new_camera)
        except Exception as exc:
            # One camera that cannot be added must not cost the others. The
            # error text is not passed on: it could quote the address.
            outcome = _outcome(FAILED, f"The system could not add this camera ({type(exc).__name__}).",
                               str(request.get("name") or ""))
        added += 1 if outcome["status"] == ADDED else 0
        outcomes.append(outcome)
    return outcomes, added


# ── from a request body to add requests ──────────────────────────

def _result(ip: object, channel: object, name: object, status: str, detail: str) -> Dict[str, Any]:
    number = channel if isinstance(channel, int) and not isinstance(channel, bool) else None
    return {"ip": str(ip if ip is not None else "")[:64], "channel": number,
            "name": str(name if name is not None else "")[:naming.MAX_NAME_LENGTH],
            "status": status, "detail": detail}


def _channel_number(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def prepare_add(job: ScanJob, items: Sequence[object]) -> Tuple[List[Dict[str, Any]], List[Tuple[int, AddRequest]]]:
    """Check the items against the job.

    Returns (results, requests): results has one entry per item, already
    final for items that cannot be added; requests holds (index into results,
    add request) for the others. Only here does the login of a device join
    its address - taken from the job's memory, never from the page.
    """
    results: List[Dict[str, Any]] = []
    requests: List[Tuple[int, AddRequest]] = []
    for item in items:
        if not isinstance(item, Mapping):
            results.append(_result("", None, "", INVALID, "Each camera to add needs ip, channel and name."))
            continue
        ip, number, name = item.get("ip"), _channel_number(item.get("channel")), item.get("name")
        problem, request = _add_request(job, ip, number, name)
        results.append(_result(ip, number, request["name"] if request else name, problem[0] if problem else "",
                               problem[1] if problem else ""))
        if request is not None:
            requests.append((len(results) - 1, request))
    return results, requests


def _add_request(job: ScanJob, ip: object, number: Optional[int],
                 name: object) -> Tuple[Optional[Tuple[str, str]], Optional[AddRequest]]:
    """((status, detail), None) when the item cannot be added, else (None, the add request)."""
    if not isinstance(ip, str) or number is None:
        return (INVALID, "Each camera to add needs ip, channel and name."), None
    device = job.device(ip.strip())
    channel = device.channel(number) if device is not None else None
    if device is None or channel is None:
        return (NOT_FOUND, "This channel is not part of this scan. Scan again."), None
    if device.behind_recorder is not None:
        return (INVALID, f"This camera is channel {device.behind_recorder.get('channel')} of the recorder at "
                         f"{device.behind_recorder.get('ip')}; add it there."), None
    if not channel.stream_path:
        return (INVALID, "This device was not read, so the address of its stream is not known."), None
    clean = clean_camera_name(name)
    if clean is None:
        return (INVALID, "Type a name with letters or digits."), None
    login = job.login_for(device.login_label)
    if device.login_label and login is None:
        return (NOT_FOUND, "The login this device was read with is no longer kept. Scan again."), None
    recorders = [item.ip for item in job.devices() if item.kind == KIND_RECORDER]
    return None, {"ip": device.ip, "channel": channel.number, "name": clean, "host": device.ip,
                  "port": device.rtsp_port or naming.DEFAULT_RTSP_PORT, "path": channel.stream_path,
                  "camera_host": naming.camera_behind(device.ip, channel.camera_ip, recorders),
                  "login": login}


def _apply_outcomes(job: ScanJob, results: List[Dict[str, Any]], requests: List[Tuple[int, AddRequest]],
                    outcomes: Sequence[Mapping[str, Any]]) -> None:
    """Write the outcomes into the results and remember on the job which channels are cameras now."""
    for position, (index, request) in enumerate(requests):
        outcome = outcomes[position] if position < len(outcomes) and isinstance(outcomes[position], Mapping) else {}
        status = str(outcome.get("status") or FAILED)
        results[index]["status"] = status
        results[index]["detail"] = str(outcome.get("detail") or
                                       ("" if status == ADDED else "The system gave no answer for this camera."))
        results[index]["name"] = str(outcome.get("name") or request["name"])
        configured_as = outcome.get("configured_as")
        if status in (ADDED, EXISTS) and configured_as:
            with job.lock:                            # a page that reloads then sees "already added"
                device = job.device(request["ip"])
                channel = device.channel(request["channel"]) if device is not None else None
                if channel is not None:
                    channel.configured_as = str(configured_as)


# ── request bodies ───────────────────────────────────────────────
# Bodies are taken as plain JSON and checked here, not by a model: a model's
# error answer repeats the value that was wrong, and that value can be a password.

def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def _optional_text(payload: Mapping[str, Any], key: str) -> Optional[str]:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _unprocessable(f"'{key}' must be text.")
    return value


def scan_request_from(payload: object) -> ScanRequest:
    """The scan request in a POST body; HTTP 422 with a plain sentence when it is not usable."""
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise _unprocessable("The request must be a JSON object.")
    targets = payload.get("targets")
    if targets is None:
        targets = []
    if isinstance(targets, str):
        targets = [targets]
    if not isinstance(targets, list) or any(not isinstance(item, str) for item in targets):
        raise _unprocessable("Targets must be a list of addresses or networks.")
    if len(targets) > _MAX_TARGETS:
        raise _unprocessable(f"Too many targets in one scan (at most {_MAX_TARGETS}).")
    username = _optional_text(payload, "username")
    request = ScanRequest(targets=[item.strip() for item in targets if item.strip()],
                          username=username.strip() if username and username.strip() else None,
                          password=_optional_text(payload, "password") or None,
                          read_cameras=_optional_text(payload, "read_cameras") or None)
    try:
        request.validate()
    except ValueError as exc:
        raise _unprocessable(str(exc)) from None
    return request


def _add_items_from(payload: object) -> List[object]:
    items = payload.get("items") if isinstance(payload, Mapping) else None
    if not isinstance(items, list) or not items:
        raise _unprocessable("Nothing to add: the request needs a list 'items' with ip, channel and name.")
    if len(items) > MAX_ADD_ITEMS:
        raise _unprocessable(f"Too many cameras in one request (at most {MAX_ADD_ITEMS}).")
    return items


def _without(text: str, secret: Optional[str]) -> str:
    return text.replace(secret, _HIDDEN) if secret else text


def _scrubbed(text: str, requests: Sequence[Tuple[int, AddRequest]]) -> str:
    """text without the password of any login these add requests carry."""
    for _index, request in requests:
        login = request.get("login")
        if isinstance(login, Login):
            text = login.scrub(text)
    return text


# ── the routes ───────────────────────────────────────────────────

class PreviewResponse(StreamingResponse):
    """The pictures of one live preview; the preview is closed however the answer ends."""

    def __init__(self, preview: Preview) -> None:
        # "identity": the web server's compression would hold pictures back.
        super().__init__(preview.pictures(), media_type="application/octet-stream",
                         headers={"Cache-Control": "no-store", "Content-Encoding": "identity"})
        self._preview = preview

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._preview.close()


def build_router(service: ScanService, require_admin: Callable[..., Any], deps: ScannerDeps,
                 previews: Optional[Previews] = None) -> APIRouter:
    """The routes under /api/scanner. Every route runs `require_admin` first."""
    previews = previews or Previews()

    @asynccontextmanager
    async def lifespan(_app: Any) -> AsyncIterator[None]:
        yield
        try:
            service.shutdown()                        # the program is closing: a running scan stops at once
        except Exception as exc:                      # closing must go on whatever the scanner does
            service.report(f"a running scan could not be told to stop ({type(exc).__name__})")

    router = APIRouter(prefix="/api/scanner", tags=["scanner"], dependencies=[Depends(require_admin)],
                       lifespan=lifespan)

    def job_or_404(job_id: str) -> ScanJob:
        job = service.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="This scan is not known (any more). Scan again.")
        return job

    # Plain functions (not coroutines) run in the web server's worker threads,
    # so reading the interface tables never holds up the event loop. The job is
    # handed back as a finished JSONResponse for the same reason: a result with
    # hundreds of channels is then put into JSON in the worker thread too,
    # instead of by the framework on the event loop (which it does for a dict).
    @router.get("/networks")
    def networks() -> Dict[str, Any]:
        return service.networks()

    @router.post("/scans", status_code=202)
    def start_scan(payload: Any = Body(None)) -> JSONResponse:
        request = scan_request_from(payload)
        try:
            job = service.start(request)
        except ScanBusy as busy:
            return JSONResponse(status_code=409, content={"detail": "A scan is already running.",
                                                          "job_id": busy.job_id})
        except ValueError as exc:
            raise _unprocessable(_without(str(exc), request.password)) from None
        return JSONResponse(status_code=202, content={"job_id": job.job_id})

    @router.get("/scans/{job_id}")
    def read_scan(job_id: str) -> JSONResponse:
        return JSONResponse(job_or_404(job_id).to_public())

    @router.post("/scans/{job_id}/cancel")
    def cancel_scan(job_id: str) -> JSONResponse:
        job_or_404(job_id)
        job = service.cancel(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="This scan is not known (any more). Scan again.")
        return JSONResponse(job.to_public())

    # The live picture of one channel of a scan, added or not (see preview.py). The page names
    # the device and the channel; address and login come from the job, as when a camera is added.
    @router.get("/scans/{job_id}/preview")
    async def preview_channel(request: Request, job_id: str, ip: str, channel: int) -> PreviewResponse:
        problem, found = _add_request(job_or_404(job_id), ip, channel, "preview")
        if found is None:
            raise HTTPException(status_code=404 if problem[0] == NOT_FOUND else 422, detail=problem[1])
        try:
            return PreviewResponse(await previews.open(found["host"], found["port"], found["path"], found["login"],
                                                       request.is_disconnected))
        except PreviewBusy:
            raise HTTPException(status_code=409, detail="Too many live pictures are open. Close one and try again.") from None
        except NoPicture:
            raise HTTPException(status_code=502, detail="No picture came from this camera. It may be offline, or the "
                                                        "device may not allow another viewer right now.") from None
        except OSError as exc:
            service.report(f"a live picture could not be started ({type(exc).__name__})")
            raise HTTPException(status_code=500, detail="The live picture could not be started.") from None

    # A coroutine: the camera list is changed on the event loop, like every other change to it.
    @router.post("/scans/{job_id}/add")
    async def add_from_scan(job_id: str, payload: Any = Body(None)) -> Dict[str, Any]:
        job = job_or_404(job_id)
        if job.running:
            raise HTTPException(status_code=409, detail="The scan is still running. Add cameras when it has ended.")
        results, requests = prepare_add(job, _add_items_from(payload))
        if requests:
            try:
                outcomes = deps.add_cameras([request for _index, request in requests])
                if inspect.isawaitable(outcomes):
                    outcomes = await outcomes
            except Exception as exc:
                # The fault goes to the log with every password of this request blanked;
                # the page gets its kind only - the text could quote an address.
                service.report(_scrubbed(f"adding cameras from scan {job_id[:8]} failed: "
                                         f"{type(exc).__name__}: {exc}", requests))
                raise HTTPException(status_code=500, detail="The cameras could not be added "
                                                            f"({type(exc).__name__}).") from exc
            _apply_outcomes(job, results, requests, outcomes if isinstance(outcomes, (list, tuple)) else [])
        return {"results": results}

    return router
