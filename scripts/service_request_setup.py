#!/usr/bin/env python3
"""
RapidAlert — login of the service-request system

Asks for the username and the password (not shown on screen), encrypts both the way the
system's own login page does, saves the encrypted values in the .env file (which is not in
git), then tries the login. No request (ticket) is created.

    python3 scripts/service_request_setup.py [--username NAME]
    python3 scripts/service_request_setup.py --bucket-key
                                             asks for the AWS key pair of the media bucket instead,
                                             and saves it if a small test picture can be stored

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


def bucket_key() -> int:
    from backend.services.service_request import service_request
    cfg = service_request.load_config()
    if not cfg["media_bucket"]:
        print("media_bucket is empty in config/service_request.json; nothing saved.")
        return 2
    print(f"Key pair that may write to {cfg['enterprise_code']}/{cfg['property_id']}/ in the bucket {cfg['media_bucket']}")
    pair = (getpass.getpass("Access key ID (hidden): ").strip(), getpass.getpass("Secret access key (hidden): ").strip())
    if not all(pair):
        print("Both are needed; nothing saved.")
        return 2
    picture = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")      # one pixel
    item = {"kind": "image", "filename": "rapidalert_test.gif", "content_type": "image/gif"}
    try:
        stored = service_request._upload_to_bucket(cfg, item, picture, pair)
    except Exception as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code") or type(e).__name__
        print(f"The bucket did not take the test picture: {code}. Nothing saved.")
        return 1
    env_file.set_values({"S3_ACCESS_KEY_ID": pair[0], "S3_SECRET_ACCESS_KEY": pair[1]})
    print(f"Stored {stored['key']}. The key pair is saved in .env; the next ticket uses it.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--username", help="asked for when not given")
    ap.add_argument("--bucket-key", action="store_true")
    args = ap.parse_args()
    if args.bucket_key:
        return bucket_key()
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
