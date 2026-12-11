"""Run python -m scripts.snap_interactions to capture the --mock ConPTY frames."""

import codecs
import select
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.snap_windows import HEIGHT, ROOT, pyte, screen_text, spawn_terminal


def capture_interactions(width: int) -> dict[str, str]:
    frames = {}
    with TemporaryDirectory() as directory:
        project = Path(directory)
        process = spawn_terminal(width, [sys.executable, "-m", "stephen_tui", "--mock", "--banner", "off"],
                                 cwd=project, home=project)
        screen = pyte.Screen(width, HEIGHT)
        stream = pyte.Stream(screen)
        decoder = codecs.getincrementaldecoder("utf-8")()

        def wait_for(*markers):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if select.select([process.fileobj], [], [], 0.1)[0]:
                    chunk = process.fileobj.recv(65536)
                    if not chunk:
                        break
                    stream.feed(decoder.decode(chunk))
                else:
                    text = "\n".join(screen.display)
                    if all(marker in text for marker in markers):
                        return screen_text(screen)
            raise RuntimeError(f"Missing {markers!r} at {width} columns\n{screen_text(screen)}")

        try:
            wait_for("ctx —")
            process.write("/mo")
            frames["menu-first"] = wait_for("❯ /mode ", "/model")
            process.write("\x1b[B")
            frames["menu-next"] = wait_for("❯ /model")
            process.write("\x03")  # Clear draft without running the selected command.
            wait_for("│ > ")
            process.write("review login")
            wait_for("review login")
            process.write("\r")
            frames["permission"] = wait_for("❯ 1. Yes", "npm install lodash", "update_file")
            process.write("\x1b[B")
            frames["permission-next"] = wait_for("❯ 2. Yes")
            process.write("\r")
            frames["after-choice"] = wait_for("示例错误事件", "$0.04")
            process.write("\x0f")  # Ctrl+O
            frames["expanded-diff"] = wait_for("42 -", "42 +", "isExpired")
        finally:
            process.terminate(force=True)
    return frames


def format_frames(frames: dict[str, str]) -> str:
    return "\n".join(f"[{state}]\n{text}" for state, text in frames.items())


if __name__ == "__main__":
    for width in (40, 100):
        frames = capture_interactions(width)
        path = ROOT / "docs" / "snapshots" / f"interactions-{width}.txt"
        path.write_text(format_frames(frames), encoding="utf-8")
