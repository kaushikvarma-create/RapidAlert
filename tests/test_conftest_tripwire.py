"""The socket tripwire in tests/conftest.py refuses the live system's ports and non-loopback addresses."""
import socket

import pytest


@pytest.mark.parametrize("address", [("127.0.0.1", 7000), ("127.0.0.1", 8000), ("127.0.0.1", 8001),
                                     ("127.0.0.1", 554), ("127.0.0.1", 8554), ("10.9.8.7", 80)])
def test_forbidden_connects_raise_before_anything_is_sent(address):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(AssertionError, match="only loopback test servers"):
            sock.connect(address)
        with pytest.raises(AssertionError):
            sock.connect_ex(address)


def test_a_loopback_test_server_can_be_reached():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2):
            pass
