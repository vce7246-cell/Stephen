import asyncio
import ctypes
from pathlib import Path
from unittest.mock import Mock

from textual import events
from textual._xterm_parser import XTermParser

from stephen_tui import windows_clipboard
from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.prompt_input import PromptInput


def test_terminal_key_bursts_keep_edits_and_submission_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    async def run():
        app = StephenApp(MockAgentSession([]), cwd=tmp_path)
        received = []
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.on_submit_callback = received.append
            app.copy_to_clipboard("外部文本")
            for burst, expected in [
                ("开头\x16Z\r", "开头外部文本Z"),
                ("abc标题\r", "abc标题"),
                ("\x1b[200~混合文本\x1b[201~\r", "混合文本"),
                ("A\x16B\x16C\r", "A外部文本B外部文本C"),
            ]:
                for message in XTermParser().feed(burst):
                    app.post_message(message)
                await pilot.pause()
                assert received == [expected]
                assert prompt.text == ""
                received.clear()
            for message in XTermParser().feed("/he\r"):
                app.post_message(message)
            await pilot.pause()
            assert received == []
            assert prompt.text == "/help "
            for message in XTermParser().feed("\r"):
                app.post_message(message)
            await pilot.pause()
            assert received == ["/help "]
    asyncio.run(run())


def test_windows_ctrl_v_uses_latest_copy_only_on_explicit_paste(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    native_text = Mock(return_value="从编辑器粘贴 MiXeD")
    sequence = Mock(return_value=4)
    monkeypatch.setattr(windows_clipboard, "read_text", native_text)
    monkeypatch.setattr(windows_clipboard, "sequence_number", sequence)

    async def run():
        app = StephenApp(MockAgentSession([]), cwd=tmp_path)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            await pilot.press("ctrl+v")  # A headless driver must not read the OS clipboard.
            native_text.assert_not_called()
            sequence.assert_not_called()
            monkeypatch.setattr(app, "_uses_windows_clipboard", lambda: True)
            app.post_message(events.Paste("终端直接粘贴"))
            await pilot.pause()
            assert prompt.text == "终端直接粘贴"
            native_text.assert_not_called()
            prompt.set_value("")
            await pilot.press("ctrl+v")
            assert prompt.text == "从编辑器粘贴 MiXeD"
            native_text.assert_called_once_with()

            app.copy_to_clipboard("应用内复制")
            prompt.set_value("")
            await pilot.press("ctrl+v")
            assert prompt.text == "应用内复制"
            native_text.assert_called_once_with()
            sequence.return_value += 1
            native_text.return_value = "外部再次复制"
            prompt.set_value("")
            await pilot.press("ctrl+v")
            assert prompt.text == "外部再次复制"

            native_text.return_value = None  # Clipboard busy or lacks Unicode text.
            prompt.set_value("")
            await pilot.press("ctrl+v")
            assert prompt.text == "应用内复制"
            native_text.reset_mock()
            prompt.read_only = True
            await pilot.press("ctrl+v")
            native_text.assert_not_called()
    asyncio.run(run())


def test_read_unicode_clipboard_bounds_unlocks_and_closes(monkeypatch):
    windll = Mock()
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    data = "混合 MiXeD\r\n标题\0ignored".encode("utf-16-le")
    buffer = ctypes.create_string_buffer(data)
    handle = 0x123456789
    windll.user32.GetClipboardData.return_value = handle
    windll.kernel32.GlobalSize.return_value = len(data)
    windll.kernel32.GlobalLock.return_value = ctypes.addressof(buffer)
    assert windows_clipboard.read_text() == "混合 MiXeD\r\n标题"
    windll.user32.GetClipboardData.assert_called_once_with(13)
    windll.kernel32.GlobalUnlock.assert_called_once_with(handle)
    windll.user32.CloseClipboard.assert_called_once_with()
    windll.reset_mock()
    windll.user32.OpenClipboard.return_value = False
    assert windows_clipboard.read_text() is None
    windll.user32.GetClipboardData.assert_not_called()
