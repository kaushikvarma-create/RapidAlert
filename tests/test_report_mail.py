"""Report mail: a network fault before the message is handed over is tried again; a refusal, or a fault during the hand-over, is not."""
import smtplib
import socket
from email.message import EmailMessage

import pytest

from backend.services import reporting_service as rs


class FakeSMTP:
    script = []          # one entry per connection: None = works, or the exception the login raises
    drop_during_send = False
    sent = 0
    connections = 0

    def __init__(self, host, port, timeout=None):
        type(self).connections += 1
        self.outcome = type(self).script.pop(0)
        if isinstance(self.outcome, socket.gaierror):
            raise self.outcome                           # the name cannot even be resolved

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        pass

    starttls = ehlo

    def login(self, user, password):
        if self.outcome is not None:
            raise self.outcome

    def send_message(self, msg):
        if type(self).drop_during_send:
            raise smtplib.SMTPServerDisconnected("connection lost while the message was going out")
        type(self).sent += 1


@pytest.fixture
def service(tmp_path, monkeypatch):
    FakeSMTP.script, FakeSMTP.sent, FakeSMTP.connections, FakeSMTP.drop_during_send = [], 0, 0, False
    monkeypatch.setattr(rs.smtplib, "SMTP", FakeSMTP)
    waits = []
    monkeypatch.setattr(rs.time, "sleep", waits.append)
    s = rs.ReportingService(db_path=tmp_path / "x.db", config_path=tmp_path / "system.json")
    s.waits = waits
    return s


def test_network_fault_is_tried_again_until_the_mail_goes(service):
    FakeSMTP.script = [socket.gaierror(-3, "Temporary failure in name resolution"), OSError(101, "Network is unreachable"), None]
    service._smtp_deliver(EmailMessage(), "a@example.com", "pw")
    assert FakeSMTP.sent == 1 and FakeSMTP.connections == 3 and service.waits == [30, 60]


def test_gives_up_after_the_last_wait_and_raises(service):
    FakeSMTP.script = [smtplib.SMTPServerDisconnected("gone")] * 4
    with pytest.raises(smtplib.SMTPServerDisconnected):
        service._smtp_deliver(EmailMessage(), "a@example.com", "pw")
    assert FakeSMTP.connections == 4 and service.waits == [30, 60, 120] and FakeSMTP.sent == 0


def test_a_refusal_by_the_mail_server_is_not_repeated(service):
    FakeSMTP.script = [smtplib.SMTPAuthenticationError(535, b"bad password"), None]
    with pytest.raises(smtplib.SMTPAuthenticationError):
        service._smtp_deliver(EmailMessage(), "a@example.com", "pw")
    assert FakeSMTP.connections == 1 and service.waits == []


def test_a_fault_while_the_message_is_handed_over_is_not_repeated(service):
    FakeSMTP.script, FakeSMTP.drop_during_send = [None, None], True     # the server may already have the message
    with pytest.raises(smtplib.SMTPServerDisconnected):
        service._smtp_deliver(EmailMessage(), "a@example.com", "pw")
    assert FakeSMTP.connections == 1 and service.waits == []
