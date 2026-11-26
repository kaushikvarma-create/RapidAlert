#!/usr/bin/env python3
"""
RapidAlert — send one machine-status mail to the diagnostic address(es) only

Used by the root guards (cool-down guard, boot guard), which run outside the application and
may run while it is stopped. Recipients are "diagnostic_email_recipients" in config/system.json.

    python3 scripts/send_status_mail.py --event THERMAL_STOP --title "..." --message "..." \
            --detail "Hottest sensor=99 C" --detail "Fan=5300 rpm" [--warning] [--action "..."]

The mail is sent before the command returns (with the usual retries if the network is down).
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.watchdog_emailer import WatchdogEmailer  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--event", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--message", required=True)
    ap.add_argument("--detail", action="append", default=[], help="Label=value (repeatable)")
    ap.add_argument("--warning", action="store_true")
    ap.add_argument("--action", default="Nothing to do.")
    args = ap.parse_args()

    emailer = WatchdogEmailer()
    recipients = emailer.get_diagnostic_recipients()
    if not recipients:
        print("no diagnostic recipients configured")
        return 1
    details = dict(d.split("=", 1) for d in args.detail if "=" in d)
    emailer._send_critical_alert_sync(
        f"DIAG_{args.event}", args.title, args.message, details,
        "WARNING" if args.warning else "INFO", None, args.action, recipients,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
