"""Add or replace a lab login in a LAB_USERS JSON document.

    python scripts/add_user.py alice [users.json] > users.json
    npx wrangler secret put LAB_USERS [--env staging] < users.json

Prints the updated JSON; the password is read from the prompt (or LAB_PASSWORD).
Hash format matches worker/index.ts: pbkdf2-sha256$<iterations>$<salt b64url>$<hash b64url>.
"""

import base64
import getpass
import hashlib
import json
import os
import secrets
import sys

ITERATIONS = 100_000  # Workers caps PBKDF2 at 100k iterations.


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def entry(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2-sha256${ITERATIONS}${b64url(salt)}${b64url(dk)}"


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    name = sys.argv[1].strip().lower()
    users = json.load(open(sys.argv[2])) if len(sys.argv) > 2 else {}
    password = os.environ.get("LAB_PASSWORD") or getpass.getpass(f"password for {name}: ")
    if len(password) < 8:
        sys.exit("password must be at least 8 characters")
    users[name] = entry(password)
    print(json.dumps(users, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
