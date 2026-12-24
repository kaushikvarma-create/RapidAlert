"""A live look at one scanned channel before it is added.

Each preview is one short-lived process (preview_worker.py) that belongs to
one answer of the web server: when the page closes the picture, or the time
is up, the process is ended. Only a few can run at once. Nothing is stored,
and nothing here touches the cameras the system already watches.
"""
from __future__ import annotations

import asyncio
import json
import re
import struct
import sys
import urllib.parse
from typing import Any, AsyncIterator, Awaitable, Callable, List, Optional

from backend.scanner.models import Login

MAX_PREVIEWS = 4
WIDTH = 640
FPS = 8
LIMIT_SEC = 120
FIRST_PICTURE_SEC = 14.0         # both addresses of a channel may be tried (see preview_worker)
NEXT_PICTURE_SEC = 8.0
MAX_PICTURE_BYTES = 4 * 1024 * 1024
WORKER = (sys.executable, "-m", "backend.scanner.preview_worker")   # found from the folder the program was started in
_HIK_MAIN = re.compile(r"^(/Streaming/Channels/\d+)01$", re.IGNORECASE)
_DAHUA_MAIN = re.compile(r"([?&]subtype=)0(?=&|$)", re.IGNORECASE)


class PreviewBusy(Exception):
    """As many previews as allowed are open already."""


class NoPicture(Exception):
    """The channel gave no picture."""


def preview_paths(path: str) -> List[str]:
    """The small stream of a channel first, where the maker's address form gives one, then the main stream."""
    small = _HIK_MAIN.sub(r"\g<1>02", path)
    if small == path:
        small = _DAHUA_MAIN.sub(r"\g<1>1", path)
    return [path] if small == path else [small, path]


def _address(host: str, port: int, path: str, login: Optional[Login]) -> str:
    who = ""
    if login is not None:
        who = f"{urllib.parse.quote(login.username, safe='')}:{urllib.parse.quote(login.password, safe='')}@"
    host_text = f"[{host}]" if ":" in host else host
    return f"rtsp://{who}{host_text}:{int(port)}{path if path.startswith('/') else '/' + path}"


class Preview:
    """One running preview. close() may be called at any time, any number of times."""

    def __init__(self, owner: "Previews") -> None:
        self._owner = owner
        self._process: Optional[asyncio.subprocess.Process] = None
        self._first = b""

    async def open(self, urls: List[str], gone: Callable[[], Awaitable[bool]]) -> None:
        """Start the process and wait for the first picture; NoPicture when none comes or the page has left."""
        self._process = await asyncio.create_subprocess_exec(
            *self._owner.worker, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)     # its messages can quote the address
        order = {"urls": urls, "width": WIDTH, "fps": FPS, "limit_sec": LIMIT_SEC}
        self._process.stdin.write(json.dumps(order).encode() + b"\n")
        self._process.stdin.close()
        reading = asyncio.ensure_future(self._read())
        try:
            end = asyncio.get_running_loop().time() + self._owner.first_picture_sec
            while not reading.done():
                await asyncio.wait({reading}, timeout=0.25)
                if not reading.done() and (asyncio.get_running_loop().time() > end or await gone()):
                    raise NoPicture
            self._first = reading.result()
        finally:
            reading.cancel()
        if not self._first:
            raise NoPicture

    async def _read(self) -> bytes:
        """The next picture with its length in front; b"" when there is none any more."""
        try:
            head = await self._process.stdout.readexactly(4)
            size = struct.unpack(">I", head)[0]
            if not 0 < size <= MAX_PICTURE_BYTES:
                return b""
            return head + await self._process.stdout.readexactly(size)
        except (asyncio.IncompleteReadError, ConnectionError):
            return b""

    async def pictures(self) -> AsyncIterator[bytes]:
        picture = self._first
        while picture:
            yield picture
            try:
                picture = await asyncio.wait_for(self._read(), NEXT_PICTURE_SEC)
            except asyncio.TimeoutError:
                return

    def close(self) -> None:
        # Nothing is awaited here: this also runs while the answer is being cancelled.
        self._owner.running.discard(self)
        process, self._process = self._process, None
        if process is None:
            return
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass                              # it ended by itself in the meantime
        task = asyncio.ensure_future(self._collect(process))
        self._owner.ending.add(task)
        task.add_done_callback(self._owner.ending.discard)

    @staticmethod
    async def _collect(process: asyncio.subprocess.Process) -> None:
        """Take what an ended process still had in its pipe: only then does the event loop let go of both."""
        while await process.stdout.read(65536):
            pass
        await process.wait()


class Previews:
    """Starts previews and keeps count of them."""

    def __init__(self, worker: Any = WORKER, first_picture_sec: float = FIRST_PICTURE_SEC) -> None:
        self.worker = tuple(worker)
        self.first_picture_sec = first_picture_sec
        self.running: set = set()
        self.ending: set = set()                  # keeps the clean-up tasks from being thrown away early

    async def open(self, host: str, port: int, path: str, login: Optional[Login],
                   gone: Callable[[], Awaitable[bool]]) -> Preview:
        """A preview that has its first picture; the caller closes it.

        Raises PreviewBusy, NoPicture, or OSError when the process could not be started.
        """
        if len(self.running) >= MAX_PREVIEWS:
            raise PreviewBusy
        preview = Preview(self)
        self.running.add(preview)
        try:
            await preview.open([_address(host, port, item, login) for item in preview_paths(path)], gone)
            return preview
        except BaseException:
            preview.close()
            raise
