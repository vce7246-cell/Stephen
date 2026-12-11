"""Create a local Web login configuration for the authenticated CLI user."""

import argparse
import getpass
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path

from runtime.cli.__main__ import binding, windows_sid


def config_path() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        raise ValueError("Windows local profile unavailable")
    return Path(root) / "Stephen" / "v11-web.json"


def create(binding_path: Path, *, password: str, repeated: str, path: Path | None = None) -> Path:
    if password != repeated or len(password) < 12 or len(password) > 256:
        raise ValueError("matching password of 12 to 256 characters required")
    user_ref = binding(binding_path, windows_sid())
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise ValueError("Web login configuration already exists")
    salt = secrets.token_bytes(16)
    payload = {
        "user_ref": user_ref,
        "password_salt": salt.hex(),
        "password_hash": hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200000).hex(),
        "session_key": secrets.token_bytes(32).hex(),
    }
    descriptor, temporary = tempfile.mkstemp(prefix=".v11-web-", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(temporary, target)  # On Windows, refuse an existing destination.
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Create Stephen v1.1 loopback Web login")
    parser.add_argument("--binding", type=Path, required=True,
                        help="existing SID-bound v1.1 CLI binding JSON")
    args = parser.parse_args(argv)
    password = getpass.getpass("Web password (not echoed): ")
    repeated = getpass.getpass("Repeat Web password: ")
    try:
        target = create(args.binding, password=password, repeated=repeated)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"Web login configuration not created: {exc}\n")
    print(f"Web login configuration created: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
