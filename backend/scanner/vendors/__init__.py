"""The two steps a scan takes per device, over all makers.

identify_device(): who made it and does it want a login - WITHOUT a login.
read_device():     names, channels, streams - with the login, in the scheme
                   the device asks for, and with one try only.

Both end without raising: whatever goes wrong becomes a state and a plain
sentence on the device (and a note for diagnosis), so every device that was
found stays in the result.
"""
from __future__ import annotations

import re
from types import ModuleType
from typing import Iterable, List, Optional, Tuple

from backend.scanner.http import (
    DeviceHttp,
    DeviceTimeout,
    HttpError,
    LoginNeeded,
    LoginRejected,
    LoginUnconfirmed,
    ScanCancelled,
    Unsupported,
)
from backend.scanner.models import (
    FOUND_BY_DISCOVERY,
    KIND_CAMERA,
    KIND_RECORDER,
    KIND_UNKNOWN,
    STATE_ERROR,
    STATE_FOUND,
    STATE_LOGIN_NEEDED,
    STATE_LOGIN_REJECTED,
    STATE_TIMEOUT,
    STATE_UNSUPPORTED,
    VENDOR_DAHUA,
    VENDOR_HIKVISION,
    VENDOR_UNKNOWN,
    Device,
    Identity,
    ScanContext,
)
from backend.scanner.vendors import dahua, hikvision, onvif, rtsp

_WEB_READERS = {VENDOR_HIKVISION: hikvision, VENDOR_DAHUA: dahua}
_DAHUA_WORDS = ("dahua", "cpplus", "cp-plus", "cp plus", "cp_plus")
_RECORDER_MODEL = re.compile(r"(nvr|dvr|xvr|hcvr)|^i?ds-[789]\d", re.IGNORECASE)


# ── guesses from what discovery heard ────────────────────────────

def guess_vendor(scopes: Iterable[str], hardware: str = "", name: str = "") -> str:
    """The maker, when the discovery answer names it; 'unknown' otherwise."""
    text = " ".join([*scopes, hardware, name]).lower().replace("%20", " ")
    if "hikvision" in text:
        return VENDOR_HIKVISION
    if any(word in text for word in _DAHUA_WORDS):
        return VENDOR_DAHUA
    return VENDOR_UNKNOWN


def guess_kind(model: str) -> str:
    """'recorder' when the model number says so; 'unknown' otherwise (reading the device settles it)."""
    return KIND_RECORDER if model and _RECORDER_MODEL.search(model) else KIND_UNKNOWN


def apply_announcement(device: Device, announcement: object) -> None:
    """Copy what a discovery answer said onto the device record (discovery.Announcement)."""
    device.add_found_by(FOUND_BY_DISCOVERY)
    for url in getattr(announcement, "xaddrs", []):
        if url not in device.onvif_urls:
            device.onvif_urls.append(url)
    for scope in getattr(announcement, "scopes", []):
        if scope not in device.scopes:
            device.scopes.append(scope)
    hardware, name = getattr(announcement, "hardware", ""), getattr(announcement, "name", "")
    device.model = device.model or hardware
    if name and not device.name:
        device.set_name(name)                 # usually just the model again; set_name sees that
    if device.vendor == VENDOR_UNKNOWN:
        device.vendor = guess_vendor(device.scopes, hardware, name)
    if device.kind == KIND_UNKNOWN:
        # Only cameras and encoders answer the discovery call for video
        # transmitters; a model number that says "recorder" overrules that.
        guessed = guess_kind(device.model)
        device.kind = guessed if guessed != KIND_UNKNOWN else KIND_CAMERA


# ── identify ─────────────────────────────────────────────────────

def _sync_address(device: Device, http: DeviceHttp) -> None:
    """Keep what the client learned about the device's web port (the move to https)."""
    if http.has_web:
        device.http_port, device.https = http.port, http.https


def _try_identify(device: Device, http: DeviceHttp, module: ModuleType, name: str) -> Tuple[Optional[Identity], bool]:
    """(identity, port still worth asking). A failure is noted on the device."""
    try:
        return module.identify(http), True
    except Unsupported as exc:
        device.note(f"identify {name}: {exc}")
        return None, True
    except HttpError as exc:
        # No answer, connection refused, cancelled: asking the same port again cannot do better.
        device.note(f"identify {name}: {exc}")
        if isinstance(exc, DeviceTimeout):
            device.set_state(STATE_TIMEOUT, "The device accepted the connection but did not answer in time.")
        return None, False


def _identify_on_web(device: Device, http: DeviceHttp) -> Optional[Identity]:
    """Ask the web port who made the device: Hikvision first; Dahua unless that was a clear yes."""
    first_guess, answering = _try_identify(device, http, hikvision, "hikvision")
    if first_guess is not None and first_guess.sure:
        return first_guess
    if answering:
        second_guess, _ = _try_identify(device, http, dahua, "dahua")
        if second_guess is not None:
            return second_guess
    return first_guess


def _shows_video(device: Device) -> bool:
    """True when the device gave a sign of being a camera or recorder apart from its web page:
    an open video port, or an answer to the discovery call for video devices."""
    return bool(device.rtsp_port) or FOUND_BY_DISCOVERY in device.found_by


def _weak_guess(device: Device, web: Identity) -> Optional[Identity]:
    """A web page that only "wants a login at the maker's address" counts when the device also shows video.

    Switches, routers, printers and the like protect every page with a login
    too. Such a box must not be taken for a camera: reading it would hand it
    the camera login (in clear, if it asks for Basic) and cost one failed
    login on its own account. Without a video sign the maker stays unknown,
    no reader is tried and no login is sent.
    """
    if _shows_video(device):
        return web
    device.needs_login = web.needs_login
    device.note("identify: the web page asks for a login but nothing else shows a camera or recorder "
                "(no video port, no discovery answer); no login is offered to it")
    return None


def _identity_of(device: Device, http: DeviceHttp) -> Optional[Identity]:
    if device.vendor == VENDOR_UNKNOWN:
        device.vendor = guess_vendor(device.scopes, device.model, device.name)
    if device.vendor != VENDOR_UNKNOWN:
        return None                           # the discovery answer named the maker: nothing to ask
    web = _identify_on_web(device, http) if http.has_web else None
    if web is not None and web.sure:
        return web
    announced = onvif.identify(http)
    if announced is not None:
        # Announced as ONVIF and no clear sign of a maker: read it the generic way.
        announced.needs_login = web.needs_login if web is not None else None
        return announced
    if web is not None:
        return _weak_guess(device, web)
    if not http.has_web and http.rtsp_port:
        video, _ = _try_identify(device, http, rtsp, "video port")
        return video
    return None


def identify_device(device: Device, http: DeviceHttp, ctx: Optional[ScanContext] = None) -> None:
    """Find out maker, kind and whether a login is wanted. Sends no login. Never raises.

    The device stays in state 'found', except when it accepted a connection
    and then said nothing: that is reported as 'timeout' and such a device is
    not worth a read attempt.
    """
    try:
        identity = _identity_of(device, http)
    except Exception as exc:                  # a fault here must cost one device its label, not the scan
        device.note(http.scrub(f"identify: unexpected {type(exc).__name__}: {exc}"))
        identity = None
    finally:
        _sync_address(device, http)
    if identity is None:
        return
    if device.state == STATE_TIMEOUT:
        device.set_state(STATE_FOUND, "")     # one port was silent, but the device was recognised after all
    device.vendor = identity.vendor
    device.needs_login = identity.needs_login
    device.model = device.model or identity.model
    if device.kind == KIND_UNKNOWN:
        device.kind = identity.kind if identity.kind != KIND_UNKNOWN else guess_kind(device.model)


# ── read ─────────────────────────────────────────────────────────

def _readers(device: Device, http: DeviceHttp) -> List[Tuple[str, ModuleType]]:
    """Which readers to try, in order: the maker's own, generic ONVIF, the video port."""
    readers: List[Tuple[str, ModuleType]] = []
    own = _WEB_READERS.get(device.vendor)
    if own is not None and http.has_web:
        readers.append((device.vendor, own))
    if onvif.service_url(http) is not None:
        readers.append(("onvif", onvif))
    if http.rtsp_port:
        readers.append(("video port", rtsp))
    return readers


def _read_any(device: Device, http: DeviceHttp, ctx: ScanContext) -> None:
    """The first reader the device supports wins. "Not supported" moves on; every other failure ends the read.

    One exception keeps the promise of "one login try per device": when a
    reader's request carried the login and the device answered with
    something that is neither "taken" nor a clear refusal (a bare 403, an
    unknown fault), the next reader is NOT tried. It would send the same
    login a second time, and if the first answer was the device's way of
    refusing, that would be two failed logins. (Inside one reader the same
    rule is kept by DeviceHttp.spend_login(): it raises LoginUnconfirmed, and
    the readers let that through.)
    """
    last: Optional[Unsupported] = None
    for name, module in _readers(device, http):
        try:
            module.read(device, http, ctx)
            return
        except Unsupported as exc:
            device.note(f"read {name}: {exc}")
            last = exc
            if http.login_unconfirmed:
                raise LoginUnconfirmed(str(exc)) from exc
    raise last or Unsupported(_nothing_to_read(device))


def _nothing_to_read(device: Device) -> str:
    """Why no reader was tried, in the operator's words."""
    if device.needs_login and not _shows_video(device):
        return ("This device has a web page that asks for a login, but nothing shows that it is a camera or a "
                "recorder (no video port, no answer to the camera discovery call). No login was offered to it.")
    return "No camera service was recognised on this device."


def _login_words(http: DeviceHttp) -> str:
    return http.login.label if http.login is not None else "login"


def read_device(device: Device, http: DeviceHttp, ctx: ScanContext) -> None:
    """Read names and channels with the client's login. Never raises: the outcome is the device's state."""
    try:
        _read_any(device, http, ctx)
    except LoginRejected:
        device.set_state(STATE_LOGIN_REJECTED,
                         f"The {_login_words(http)} was refused by this device. It was tried once only, so the "
                         "account is not locked. Scan this device again with the right login.")
    except LoginNeeded:
        device.set_state(STATE_LOGIN_NEEDED, "This device asks for a login and none was available. "
                                             "Enter a login and scan this device again.")
    except LoginUnconfirmed as exc:
        device.set_state(STATE_UNSUPPORTED,
                         f"The device answered the request that carried the {_login_words(http)} with an error "
                         "that does not say whether the login was accepted. The login was sent once only and is "
                         "not tried another way, so the account is not locked. If the login may be wrong, scan "
                         f"this device again with the right one. Detail: {exc}")
    except ScanCancelled:
        device.set_state(STATE_FOUND, "Not read: the scan was cancelled.")
    except DeviceTimeout as exc:
        device.set_state(STATE_TIMEOUT, str(exc))
    except Unsupported as exc:
        device.set_state(STATE_UNSUPPORTED, str(exc))
    except HttpError as exc:
        device.set_state(STATE_ERROR, str(exc))
    except Exception as exc:                  # a fault in a reader is written on the device, not lost
        device.note(http.scrub(f"read: unexpected {type(exc).__name__}: {exc}"))
        device.set_state(STATE_ERROR, "The answers of this device could not be understood.")
    finally:
        _sync_address(device, http)
        if http.login_sent and http.login is not None:
            device.login_label = http.login.label
