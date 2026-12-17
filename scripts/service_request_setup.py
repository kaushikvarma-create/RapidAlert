#!/usr/bin/env python3
"""
RapidAlert — login of the service-request system

Asks for the username and the password (not shown on screen), encrypts both the way the
system's own login page does, saves the encrypted values in the .env file (which is not in
git), then tries the login. No request (ticket) is created.

    python3 scripts/service_request_setup.py [--username NAME]

The plain password is not stored. The encryption key is SERVICE_REQUEST_LOGIN_KEY in .env; it
is the fixed key the login page uses in every browser. The enterprise code and the addresses
are in config/service_request.json.
"""
import argparse
import base64
import getpass
import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.core import env as env_file  # noqa: E402


def encrypt(text: str, passphrase: str, salt: bytes = b"") -> str:
    """The same as CryptoJS.AES.encrypt(text, passphrase).toString(): AES-256-CBC, OpenSSL "Salted__" format."""
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    salt = salt or os.urandom(8)
    material = block = b""
    while len(material) < 48:
        block = hashlib.md5(block + passphrase.encode() + salt).digest()
        material += block
    padder = padding.PKCS7(128).padder()
    data = padder.update(text.encode()) + padder.finalize()
    enc = Cipher(algorithms.AES(material[:32]), modes.CBC(material[32:48])).encryptor()
    return base64.b64encode(b"Salted__" + salt + enc.update(data) + enc.finalize()).decode()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--username", help="asked for when not given")
    args = ap.parse_args()
    key = env_file.get("SERVICE_REQUEST_LOGIN_KEY")
    if not key:
        print("SERVICE_REQUEST_LOGIN_KEY is not set in .env; nothing saved.")
        return 2
    username = (args.username or input("Username: ")).strip()
    password = getpass.getpass(f"Password for {username} (hidden): ").strip()
    if not (username and password):
        print("Username and password are both needed; nothing saved.")
        return 2
    env_file.set_values({"SERVICE_REQUEST_LOGIN_USERNAME": encrypt(username, key),
                         "SERVICE_REQUEST_LOGIN_PASSWORD": encrypt(password, key)})
    print("Saved in .env, encrypted. Trying the login ...")
    return subprocess.call([sys.executable, str(ROOT / "scripts" / "service_request_test.py"), "--login-only"])


if __name__ == "__main__":
    sys.exit(main())
