"""Settings > Reports: the two groups of mail addresses, and that nobody gets more or fewer mails than chosen."""
import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.app import mail_recipients as module
from backend.app.mail_recipients import MailRecipients, RecipientError, build_mail_recipients_router
from backend.core.settings.store import SettingsStore, read_fresh

START = {"dashboard_port": 7000, "report_site_name": "Site",
         "report_email_recipients": ["main@example.com", "sender@example.com", "guest@example.com"],
         "watchdog_email_recipients": ["main@example.com", "sender@example.com"],
         "diagnostic_email_recipients": ["main@example.com"]}


@pytest.fixture
def site(tmp_path):
    path = tmp_path / "system.json"
    path.write_text(json.dumps(START))
    store = SettingsStore(path)
    return MailRecipients(lambda: read_fresh(path), store.update), path


def lists(path):
    data = json.loads(path.read_text())
    return tuple(data[key] for key in ("report_email_recipients", "watchdog_email_recipients", "diagnostic_email_recipients"))


def test_the_groups_show_who_gets_what_today(site):
    assert site[0].overview() == {"reports": ["guest@example.com"], "reports_and_logs": [
        {"address": "main@example.com", "without": []}, {"address": "sender@example.com", "without": ["status"]}]}


def test_a_new_guest_changes_nothing_for_the_others(site):
    recipients, path = site
    recipients.save(["guest@example.com", " new@example.com "], ["main@example.com", "sender@example.com"])
    assert lists(path) == (START["report_email_recipients"] + ["new@example.com"], START["watchdog_email_recipients"], START["diagnostic_email_recipients"])
    assert json.loads(path.read_text())["report_site_name"] == "Site"          # the other settings stay


def test_added_to_reports_and_logs_gets_every_mail(site):
    recipients, path = site
    answer = recipients.save([], ["main@example.com", "sender@example.com", "guest@example.com"])       # moved over
    assert all("guest@example.com" in group for group in lists(path))
    assert answer["reports"] == [] and answer["reports_and_logs"][-1] == {"address": "guest@example.com", "without": []}


def test_moved_to_reports_only_or_removed_gets_no_fault_mails(site):
    recipients, path = site
    recipients.save(["sender@example.com"], ["main@example.com"])
    assert lists(path) == (["main@example.com", "sender@example.com"], ["main@example.com"], ["main@example.com"])


def test_empty_groups_are_kept_empty(site):
    recipients, path = site
    assert recipients.save([], []) == {"reports": [], "reports_and_logs": []}
    assert lists(path) == ([], [], [])


def test_without_a_fault_list_the_report_list_counts(tmp_path):
    recipients = MailRecipients(lambda: {"report_email_recipients": ["a@example.com"]}, None)
    assert recipients.overview()["reports_and_logs"] == [{"address": "a@example.com", "without": ["status"]}]


@pytest.mark.parametrize("reports, logs, words", [
    (["no-at-sign"], [], "not a valid"), (["a@example"], [], "not a valid"), (["a@example.com, b@example.com"], [], "not a valid"),
    (["a@example.com\nBcc: b@example.com"], [], "not a valid"), (["A <a@example.com>"], [], "not a valid"), ([""], [], "not a valid"),
    (["Main@example.com"], ["main@example.com"], "both columns"), (None, [], "two lists"), ([1], [], "two lists"),
    ([f"a{i}@example.com" for i in range(51)], [], "At most"),
])
def test_a_wrong_list_is_refused_and_nothing_is_saved(site, reports, logs, words):
    recipients, path = site
    before = path.read_text()
    with pytest.raises(RecipientError, match=words):
        recipients.save(reports, logs)
    assert path.read_text() == before


def test_the_same_address_twice_is_kept_once(site):
    assert site[0].save(["a@example.com", "A@example.com"], [])["reports"] == ["a@example.com"]


def _client(recipients, admin=True):
    def require_admin():
        if not admin:
            raise HTTPException(status_code=401)
    app = FastAPI()
    app.include_router(build_mail_recipients_router(require_admin, recipients))
    return TestClient(app)


def test_the_routes(site):
    recipients, path = site
    client = _client(recipients)
    assert client.get("/api/mail/recipients").json() == recipients.overview()
    done = client.put("/api/mail/recipients", json={"reports": [], "reports_and_logs": ["main@example.com"]})
    assert done.status_code == 200 and lists(path) == (["main@example.com"],) * 3
    for body in ({}, [], {"reports": ["x"], "reports_and_logs": []}):
        assert client.put("/api/mail/recipients", json=body).status_code == 422
    assert _client(recipients, admin=False).put("/api/mail/recipients", json={"reports": [], "reports_and_logs": []}).status_code == 401
    assert lists(path) == (["main@example.com"],) * 3


def test_a_failed_save_is_reported_not_claimed(site, monkeypatch):
    seen = []
    monkeypatch.setattr(module.error_tracker, "capture_exception", lambda exc, **kw: seen.append(kw))
    recipients = MailRecipients(lambda: START, lambda changes: None)          # the file was not written
    res = _client(recipients).put("/api/mail/recipients", json={"reports": [], "reports_and_logs": []})
    assert res.status_code == 500 and "could not be saved" in res.json()["detail"] and len(seen) == 1
