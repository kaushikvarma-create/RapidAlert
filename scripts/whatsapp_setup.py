#!/usr/bin/env python3
"""
RapidAlert — WhatsApp setup

Asks for the Meta access token (typed or pasted, not shown on screen), the sender's phone
number ID and the recipient numbers, saves them in the .env file (which is not in git),
then sends Meta's "hello_world" test message.

    python3 scripts/whatsapp_setup.py

Press Enter at a question to keep the value already saved.
"""
import getpass
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.core import env as env_file  # noqa: E402


def main() -> int:
    saved = env_file.load()
    updates = {}

    pid = input(f"Phone number ID [{saved.get('WHATSAPP_PHONE_NUMBER_ID', '')}]: ").strip()
    if pid:
        updates["WHATSAPP_PHONE_NUMBER_ID"] = re.sub(r"\D", "", pid)

    has_token = bool(saved.get("WHATSAPP_ACCESS_TOKEN"))
    token = getpass.getpass(f"Access token (hidden{', Enter keeps the saved one' if has_token else ''}): ").strip()
    if token:
        updates["WHATSAPP_ACCESS_TOKEN"] = token
    elif not has_token:
        print("No token given; nothing saved.")
        return 2

    nums = input(f"Recipient numbers with country code, comma separated [{saved.get('WHATSAPP_RECIPIENTS', '')}]: ").strip()
    if nums:
        updates["WHATSAPP_RECIPIENTS"] = ",".join(n for n in (re.sub(r"\D", "", x) for x in nums.split(",")) if n)
    if not (updates.get("WHATSAPP_RECIPIENTS") or saved.get("WHATSAPP_RECIPIENTS")):
        print("No recipient given; nothing saved.")
        return 2

    if updates:
        env_file.set_values(updates)
        print(f"Saved in .env: {', '.join(sorted(updates))}")
    print("Sending the hello_world test ...")
    return subprocess.call([sys.executable, str(ROOT / "scripts" / "whatsapp_test.py")])


if __name__ == "__main__":
    sys.exit(main())
