"""This machine's own network address, asked for when it is needed: it is written nowhere, so it may change."""
from __future__ import annotations

import socket

_ANYWHERE = "192.0.2.1"         # reserved for documentation: stands for "the default way out", never contacted


def own_address(towards: str = _ANYWHERE) -> str:
    """The address by which `towards` sees this machine; "" when no network leads there. Sends nothing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((towards, 9))             # a datagram socket only picks the route here
            address = s.getsockname()[0]
    except OSError:
        return ""
    return "" if address == "0.0.0.0" else address


def dashboard_url(port: int) -> str:
    """Where the dashboard is reached from another device on the network."""
    return f"http://{own_address() or 'localhost'}:{int(port)}"
