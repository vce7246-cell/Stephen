import codecs
import os
import re
import select
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(sys.platform != "win32", reason="classic Windows console")
@pytest.mark.parametrize("wrap_enabled", [True, False])
def test_classic_console_wrap_during_and_after_inline_app(tmp_path, wrap_enabled):
    # Use a private console so the test never changes the pytest host's modes.
    probe = textwrap.dedent("""\
        import ctypes
        import sys
        from ctypes import wintypes
        from pathlib import Path
        from textual.drivers import win32
        from stephen_tui.agent import MockAgentSession
        from stephen_tui.app import StephenApp

        win32.KERNEL32.GetConsoleWindow.restype = wintypes.HWND
        window = win32.KERNEL32.GetConsoleWindow()
        name = ctypes.create_unicode_buffer(64)
        ctypes.windll.user32.GetClassNameW(wintypes.HWND(window), name, len(name))
        if name.value != "ConsoleWindowClass":
            sys.exit(77)
        output = sys.__stdout__
        wrap = win32.ENABLE_WRAP_AT_EOL_OUTPUT
        initial = win32.get_console_mode(output) & ~wrap
        if sys.argv[2] == "True":
            initial |= wrap
        assert win32.set_console_mode(output, initial)

        class ProbeApp(StephenApp):
            def on_ready(self):
                self.during = win32.get_console_mode(output)
                self.exit()

        app = ProbeApp(MockAgentSession([]))
        app.run(inline=True, inline_no_clear=True)
        after = win32.get_console_mode(output)
        Path(sys.argv[1]).write_text(f"{initial} {app.during} {after}", encoding="ascii")
        """)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    result = tmp_path / "output-modes.txt"
    process = subprocess.run([sys.executable, "-c", probe, str(result), str(wrap_enabled)],
                             cwd=ROOT, env=dict(os.environ, USERPROFILE=str(tmp_path)),
                             creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup, timeout=15)
    if process.returncode == 77:
        pytest.skip("Windows did not allocate a classic console")
    assert process.returncode == 0
    before, during, after = map(int, result.read_text(encoding="ascii").split())
    assert during & 0x0002 == 0  # ENABLE_WRAP_AT_EOL_OUTPUT
    assert after == before


@pytest.mark.skipif(sys.platform != "win32", reason="classic Windows console")
def test_classic_console_viewport_and_committed_input(tmp_path):
    # Resize the private console window with scrollback enabled. The size event
    # gives the buffer dimensions even when only the visible window changed.
    probe = textwrap.dedent("""\
        import asyncio
        import ctypes
        import os
        import sys
        import traceback
        from ctypes import wintypes
        from pathlib import Path
        from textual.drivers import win32
        from stephen_tui.agent import MockAgentSession
        from stephen_tui.app import StephenApp
        from stephen_tui.prompt_input import PromptInput

        api = win32.KERNEL32
        api.GetConsoleWindow.restype = wintypes.HWND
        name = ctypes.create_unicode_buffer(64)
        ctypes.windll.user32.GetClassNameW(wintypes.HWND(api.GetConsoleWindow()), name, len(name))
        if name.value != "ConsoleWindowClass":
            sys.exit(77)
        result = Path(sys.argv[1])
        out_handle = wintypes.HANDLE(win32.GetStdHandle(-11))
        in_handle = wintypes.HANDLE(win32.GetStdHandle(-10))

        def viewport():
            return os.get_terminal_size(sys.__stdout__.fileno())

        async def until(predicate):
            async with asyncio.timeout(3):
                while not predicate():
                    await asyncio.sleep(.01)

        class ProbeApp(StephenApp):
            def on_ready(self):
                asyncio.create_task(self.exercise())

            async def exercise(self):
                try:
                    width, height = viewport()
                    await until(lambda: self.size == (width, height))
                    assert api.SetConsoleScreenBufferSize(out_handle, win32.COORD(width, max(height + 50, 9001)))
                    # Relative window coordinates leave buffer height unchanged.
                    rect = wintypes.SMALL_RECT(0, 0, -2, -2)
                    assert api.SetConsoleWindowInfo(out_handle, False, ctypes.byref(rect))
                    assert viewport() == (width - 2, height - 2)
                    await until(lambda: self.size == viewport())
                    prompt = self.query_one(PromptInput)
                    request = "修改 title.py，折叠连续空白，保留 MiXeD 大小写。" * 4
                    # VK_PACKET sends Unicode down/up pairs. VK_MENU can commit
                    # its character on release alone (for example Alt input).
                    keys = [(char, 0xE7, down) for char in request for down in (True, False)]
                    keys += [("测", 0x12, False), ("Z", 0x5A, True)]
                    records = (win32.INPUT_RECORD * len(keys))()
                    for record, (char, vk, down) in zip(records, keys):
                        record.EventType = 1
                        key = record.Event.KeyEvent
                        key.bKeyDown, key.wRepeatCount = down, 1
                        key.wVirtualKeyCode, key.uChar.UnicodeChar = vk, char
                    count = wintypes.DWORD()
                    assert api.WriteConsoleInputW(in_handle, records, len(records), ctypes.byref(count))
                    assert count.value == len(records)
                    await until(lambda: prompt.text == request + "测Z")
                    result.write_text("pass", encoding="utf-8")
                except Exception:
                    result.write_text(traceback.format_exc(), encoding="utf-8")
                finally:
                    self.exit()

        ProbeApp(MockAgentSession([])).run(inline=True, inline_no_clear=True)
        """)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    result = tmp_path / "classic-input.txt"
    process = subprocess.run([sys.executable, "-c", probe, str(result)],
                             cwd=ROOT, env=dict(os.environ, USERPROFILE=str(tmp_path)),
                             creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup, timeout=12)
    if process.returncode == 77:
        pytest.skip("Windows did not allocate a classic console")
    assert process.returncode == 0
    assert result.read_text(encoding="utf-8") == "pass"


@pytest.mark.parametrize(("args", "expected"), [
    (["--banner", "full"], "Stephen v0.1.0"),
    (["--mock", "-p", "hello"], "我先检查相关文件。"),
])
def test_redirected_stdout_is_one_plain_line(tmp_path, args, expected):
    env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", PYTHONIOENCODING="utf-8")
    env.pop("NO_COLOR", None)
    path = tmp_path / "output.txt"
    with path.open("wb") as output:
        process = subprocess.run([sys.executable, "-m", "stephen_tui", *args], cwd=ROOT,
                                 stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE,
                                 env=env, timeout=5)
    assert process.returncode == 0
    assert process.stderr == b""
    assert path.read_bytes() == (expected + os.linesep).encode("utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY")
def test_conpty_exit_retains_primary_screen_history(tmp_path):
    from scripts.snap_windows import HEIGHT, pyte, spawn_terminal

    # Keep the same terminal alive across startup, normal /exit, and more output.
    host = tmp_path / "terminal_host.py"
    host.write_text(
        "import subprocess, sys, time\n"
        "print('before-stephen', flush=True)\n"
        f"for i in range({HEIGHT + 2}): print(i, flush=True); time.sleep(.012)\n"
        "print('just-before-stephen', flush=True)\n"
        "subprocess.run([sys.executable, '-m', 'stephen_tui', '--mock'], check=True)\n"
        "print('after-stephen', flush=True)\n"
        "subprocess.run([sys.executable, '-m', 'stephen_tui', '--mock', '-p', 'hello'], check=True)\n"
        "print('after-print', flush=True)\n"
        f"for i in range({HEIGHT + 2}): print(i, flush=True); time.sleep(.012)\n"
        "print('host-finished', flush=True)\n",
        encoding="utf-8",
    )
    process = spawn_terminal(100, [sys.executable, str(host)], cwd=tmp_path, home=tmp_path)
    screen = pyte.HistoryScreen(100, HEIGHT, history=500)
    stream = pyte.Stream(screen)
    raw = bytearray()
    decoder = codecs.getincrementaldecoder("utf-8")()

    def wait_for(marker):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if select.select([process.fileobj], [], [], 0.1)[0]:
                chunk = process.fileobj.recv(65536)
                if not chunk:
                    break
                raw.extend(chunk)
                stream.feed(decoder.decode(chunk))
            if any(marker in line for line in screen.display):
                return
        pytest.fail(f"ConPTY did not reach {marker!r}")

    try:
        wait_for("ctx —")
        process.write("check scrollback")
        wait_for("│ > check scrollback")
        process.write("\r")
        wait_for("是否允许执行")
        process.write("1")
        wait_for("$0.04")
        process.write("/exit")
        wait_for("│ > /exit")
        process.write("\r")
        wait_for("host-finished")
        assert process.wait() == 0
        modes = re.findall(rb"\x1b\[\?([0-9;]+)[hl]", raw)
        assert not any({b"47", b"1047", b"1049"}.intersection(group.split(b";")) for group in modes)
        lines = ["".join(row[x].data for x in sorted(row)).rstrip() for row in screen.history.top]
        assert "before-stephen" in lines and "just-before-stephen" in lines
        end = next(i for i, line in enumerate(lines) if line.endswith("after-stephen"))
        assert "> check scrollback" in lines[:end]
        assert any("我先检查相关文件。" in line for line in lines[:end])
        assert lines[end + 1:lines.index("after-print")] == ["我先检查相关文件。"]
    finally:
        process.close(force=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY")
def test_click_visible_inline_prompt_after_launcher_output(tmp_path):
    from scripts.snap_windows import HEIGHT, pyte, spawn_terminal

    host = ("print('prior launcher output\\n' * 9, flush=True); "
            "from stephen_tui.cli import main; main(['--mock'])")
    process = spawn_terminal(100, [sys.executable, "-c", host], cwd=tmp_path, home=tmp_path)
    screen = pyte.Screen(100, HEIGHT)
    # A real terminal replies to the inline compositor's cursor-position requests.
    screen.write_process_input = process.write
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()

    def visible_row(marker):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if select.select([process.fileobj], [], [], 0.1)[0]:
                chunk = process.fileobj.recv(65536)
                if not chunk:
                    break
                stream.feed(decoder.decode(chunk))
            for row, line in enumerate(screen.display, 1):
                if marker in line:
                    return row
        pytest.fail(f"ConPTY did not display {marker!r}")

    try:
        visible_row("ctx —")
        row = visible_row("│ >")
        assert row > 9
        # Click where the input box is painted in the physical viewport.
        process.write(f"\x1b[<0;8;{row}M\x1b[<0;8;{row}m")
        process.write("check focus")
        visible_row("│ > check focus")
    finally:
        process.close(force=True)
