"""Capture real Windows PTY snapshots for the Stephen TUI."""

from __future__ import annotations

import os
import select
import shlex
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WIDTHS = (40, 60, 100, 160)
HEIGHT = int(os.environ.get("SNAP_HEIGHT", "40"))
WAIT = float(os.environ.get("SNAP_WAIT", "1"))

# Keep the helper usable from a checkout that has its test dependencies in the
# local development directory, while installed environments use normal imports.
LOCAL_DEPS = ROOT / ".entry-deps"
if LOCAL_DEPS.is_dir():
    sys.path.insert(0, str(LOCAL_DEPS))

import pyte
from winpty import Backend, PtyProcess


def command_argv() -> list[str]:
    command = os.environ.get("SNAP_COMMAND")
    if command:
        return shlex.split(command, posix=False)
    return [sys.executable, "-m", "stephen_tui", "--mock"]


def spawn_terminal(width: int, argv: list[str], *, cwd: Path = ROOT, home: Path | None = None):
    environment = os.environ.copy()
    environment.pop("NO_COLOR", None)
    environment["TERM"] = "xterm-256color"
    environment["COLORTERM"] = "truecolor"
    existing_pythonpath = environment.get("PYTHONPATH")
    paths = [str(ROOT)]
    if LOCAL_DEPS.is_dir():
        paths.append(str(LOCAL_DEPS))
    if existing_pythonpath:
        paths.append(existing_pythonpath)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    if home is not None:
        environment.update(HOME=str(home), USERPROFILE=str(home))
    return PtyProcess.spawn(
        argv, cwd=str(cwd), env=environment,
        dimensions=(HEIGHT, width), backend=Backend.ConPTY,
    )


def capture(width: int) -> str:
    process = spawn_terminal(width, command_argv())
    chunks = bytearray()
    deadline = time.monotonic() + WAIT
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([process.fileobj], [], [], 0.1)
            if not ready:
                continue
            try:
                chunk = process.fileobj.recv(65536)
                if not chunk:
                    break
                chunks.extend(chunk)
            except OSError:
                break
    finally:
        process.terminate(force=True)

    raw_output = chunks.decode("utf-8")
    error_markers = ("Traceback (most recent call last):", "ModuleNotFoundError:",
                     "ImportError:", "SyntaxError:")
    if any(marker in raw_output for marker in error_markers):
        raise RuntimeError(f"TUI process emitted an error at width {width}")

    screen = pyte.Screen(width, HEIGHT)
    pyte.Stream(screen).feed(raw_output)
    return screen_text(screen)


def screen_text(screen: pyte.Screen) -> str:
    lines = [line.rstrip() for line in screen.display]
    # Crop only the outer inline frame. Preserve every row inside it.
    while lines and (not lines[0] or set(lines[0]) == {"▔"}):
        lines.pop(0)
    while lines and (not lines[-1] or set(lines[-1]) == {"▁"}):
        lines.pop()
    if not lines:
        raise RuntimeError(f"TUI process produced no screen content at width {screen.columns}")
    return "\n".join(lines) + "\n"


def main() -> int:
    snapshot_dir = ROOT / "docs" / "snapshots"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    for width in WIDTHS:
        (snapshot_dir / f"{width}.txt").write_text(capture(width), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
