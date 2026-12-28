"""Who gets which mails, in the two groups shown in Settings > Reports.

    reports            the scheduled PDF reports
    reports_and_logs   the reports, the fault mails (with log details) and the machine's status mails

The groups are made from the three lists in config/system.json that the mail services read again for every
mail, so a change needs no restart and nothing in those services knows about this file. An address that
stays in its group keeps the mails it has; one that is added or moved gets every mail of its new group.
"""
from __future__ import annotations

import re
import threading
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException

from backend.core.config import config_manager
from backend.core.error_tracker import error_tracker
from backend.core.settings.store import read_fresh

__all__ = ["MailRecipients", "RecipientError", "build_mail_recipients_router"]

LISTS = {"reports": "report_email_recipients", "faults": "watchdog_email_recipients", "status": "diagnostic_email_recipients"}
MAX_ADDRESSES = 50
# No spaces, commas, quotes or angle brackets: the address goes into the To line of a mail as it is.
_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}")


class RecipientError(ValueError):
    """What was sent cannot be saved; the text is for the person at the page."""


def _addresses(value: Any) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise RecipientError("The request needs two lists of mail addresses: 'reports' and 'reports_and_logs'.")
    out: List[str] = []
    for address in (v.strip() for v in value):
        if len(address) > 254 or not _ADDRESS.fullmatch(address):
            raise RecipientError(f"'{address[:80]}' is not a valid mail address.")
        if address.lower() not in [a.lower() for a in out]:
            out.append(address)
    return out


class MailRecipients:
    def __init__(self, read: Callable[[], Dict[str, Any]], write: Callable[[Dict[str, Any]], Any]):
        """read() gives the settings as they are in the file; write(changes) saves some of them."""
        self._read, self._write = read, write
        self._lock = threading.Lock()

    def _lists(self) -> Dict[str, List[str]]:
        settings = self._read()
        lists = {name: settings.get(key) for name, key in LISTS.items()}
        if lists["faults"] is None:                       # the fault mails then go to the report list
            lists["faults"] = lists["reports"]
        return {name: [a for a in value if isinstance(a, str)] if isinstance(value, list) else [] for name, value in lists.items()}

    def overview(self) -> Dict[str, Any]:
        """The two groups; `without` names the mails an address in the second group does not get."""
        lists = self._lists()
        logs = list(dict.fromkeys(lists["faults"] + lists["status"]))
        return {"reports": [a for a in lists["reports"] if a not in logs],
                "reports_and_logs": [{"address": a, "without": [n for n in LISTS if a not in lists[n]]} for a in logs]}

    def save(self, reports: Any, reports_and_logs: Any) -> Dict[str, Any]:
        only, logs = _addresses(reports), _addresses(reports_and_logs)
        both = {a.lower() for a in only} & {a.lower() for a in logs}
        if both:
            raise RecipientError(f"{sorted(both)[0]} is in both columns. Keep it in one.")
        if len(only) + len(logs) > MAX_ADDRESSES:
            raise RecipientError(f"At most {MAX_ADDRESSES} addresses can be saved.")
        with self._lock:
            old = self._lists()
            stayed = {entry["address"] for entry in self.overview()["reports_and_logs"]}
            new = {LISTS[name]: [a for a in logs if a not in stayed or a in old[name]] for name in LISTS}
            new[LISTS["reports"]] += only
            self._write(new)
            settings = self._read()
            if any(settings.get(key) != value for key, value in new.items()):
                raise OSError("the settings file does not hold the new addresses")
        print(f"[Mail] Recipients saved: {len(only)} for reports, {len(logs)} for reports and logs")
        return self.overview()


def build_mail_recipients_router(require_admin: Callable[..., Any], recipients: Optional[MailRecipients] = None) -> APIRouter:
    recipients = recipients or MailRecipients(read_fresh, config_manager.update)       # the site's settings file
    router = APIRouter(prefix="/api/mail/recipients", tags=["mail"], dependencies=[Depends(require_admin)])

    @router.get("")
    def list_mail_recipients() -> Dict[str, Any]:
        return recipients.overview()

    @router.put("")
    def save_mail_recipients(payload: Any = Body(None)) -> Dict[str, Any]:
        wanted = payload if isinstance(payload, dict) else {}
        try:
            return recipients.save(wanted.get("reports"), wanted.get("reports_and_logs"))
        except RecipientError as e:
            raise HTTPException(status_code=422, detail=str(e)) from None
        except Exception as e:
            error_tracker.capture_exception(e, component="MailRecipients", severity="ERROR",
                                            effect="The mail recipients could not be saved; mails go to the addresses saved before")
            raise HTTPException(status_code=500, detail="The addresses could not be saved. The details are in the error log.") from e

    return router
