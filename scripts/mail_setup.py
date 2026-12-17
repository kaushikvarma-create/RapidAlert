#!/usr/bin/env python3
"""
RapidAlert — password of the mail account that sends the alerts and reports

Asks for the Google app password (not shown on screen), tries the sign-in, and saves it in the
.env file (which is not in git) only if Google accepts it. No mail is sent. The running backend
uses the new password at the next mail, without a restart.

    python3 scripts/mail_setup.py            set a new password
    python3 scripts/mail_setup.py --check    try the saved one
"""
import argparse
import getpass
import json
import smtplib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.core import env as env_file  # noqa: E402
from backend.core.config import SYSTEM_CONFIG_PATH  # noqa: E402


def sign_in(sender: str, password: str) -> str:
    """Empty when Google accepts the sign-in, else the reason."""
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=25) as smtp:
            smtp.starttls()
            smtp.login(sender, password)
        return ""
    except smtplib.SMTPAuthenticationError as e:
        return f"Google refused the password (code {e.smtp_code})"
    except Exception as e:
        return f"no answer from Google ({type(e).__name__})"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    sender = json.loads(SYSTEM_CONFIG_PATH.read_text(encoding="utf-8")).get("report_sender_email", "reportsclove@gmail.com")
    password = env_file.get("MAIL_SENDER_PASSWORD") if args.check else getpass.getpass(f"App password for {sender} (hidden): ").strip()
    if not password:
        print("No password" + (" saved in .env." if args.check else " given; nothing saved."))
        return 2
    problem = sign_in(sender, password)
    if problem:
        print(f"Sign-in as {sender} failed: {problem}." + ("" if args.check else " Nothing saved; the old one stays."))
        return 1
    if not args.check:
        env_file.set_values({"MAIL_SENDER_PASSWORD": password})
    print(f"Sign-in as {sender} accepted." + ("" if args.check else " Saved in .env."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
