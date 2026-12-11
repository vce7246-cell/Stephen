"""Atomic, non-secret release state and Runner startup-status writes."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    parser = argparse.ArgumentParser(description="Atomically save non-secret managed process state")
    parser.add_argument("--path", type=Path, required=True)
    args = parser.parse_args()
    try:
        value = json.load(sys.stdin)
        if not isinstance(value, dict):
            raise ValueError("invalid state")
        atomic_json(args.path, value)
    except (OSError, ValueError):
        print("managed_state_write_failed", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
