"""Windows Textual driver that keeps the application on the current screen."""

from __future__ import annotations

import asyncio
import codecs
import ctypes
import os
import sys
from ctypes import wintypes
from typing import TextIO

from textual import constants, events
from textual._xterm_parser import XTermParser
from textual.drivers import win32
from textual.drivers._writer_thread import WriterThread
from textual.drivers.windows_driver import WindowsDriver
from textual.message import Message


def _disable_classic_console_wrap(output: TextIO) -> None:
    if not output.isatty():
        return
    win32.KERNEL32.GetConsoleWindow.restype = wintypes.HWND
    window = win32.KERNEL32.GetConsoleWindow()
    window_class = ctypes.create_unicode_buffer(64)
    if window:
        ctypes.windll.user32.GetClassNameW(wintypes.HWND(window), window_class, len(window_class))
    if window_class.value == "ConsoleWindowClass":
        # Conhost advances a full-width row before Textual emits its newline.
        mode = win32.get_console_mode(output)
        if mode & win32.ENABLE_WRAP_AT_EOL_OUTPUT:
            win32.set_console_mode(output, mode & ~win32.ENABLE_WRAP_AT_EOL_OUTPUT)


class _ConsoleEventMonitor(win32.EventMonitor):
    _viewport: os.terminal_size | None = None

    def _update_viewport(self) -> None:
        # WINDOW_BUFFER_SIZE_EVENT reports the entire console scrollback.
        try:
            size = os.get_terminal_size(sys.__stdout__.fileno())
        except OSError:
            return
        if size != self._viewport:
            self._viewport = size
            super().on_size_change(*size)

    def run(self) -> None:
        self._update_viewport()
        parser = XTermParser(debug=constants.DEBUG)
        # The console provides UTF-16 code units. A pair may span two reads.
        decoder = codecs.getincrementaldecoder("utf-16-le")(errors="replace")
        handle = win32.GetStdHandle(win32.STD_INPUT_HANDLE)
        records = (win32.INPUT_RECORD * 1024)()
        count = wintypes.DWORD()
        while not self.exit_event.is_set():
            for event in parser.tick():
                self.process_event(event)
            if win32.wait_for_handles([handle], 100) is None:
                continue
            if not win32.KERNEL32.ReadConsoleInputW(
                wintypes.HANDLE(handle), records, len(records), ctypes.byref(count)
            ):
                self.app.log.error("ReadConsoleInputW failed", ctypes.get_last_error())
                return
            chars = []
            for record in records[:count.value]:
                if record.EventType == 0x0004:  # WINDOW_BUFFER_SIZE_EVENT
                    self._update_viewport()
                elif record.EventType == 0x0001:  # KEY_EVENT
                    key = record.Event.KeyEvent
                    char = key.uChar.UnicodeChar
                    if key.bKeyDown:
                        if key.dwControlKeyState and key.wVirtualKeyCode == 0:
                            continue  # Textual ignores duplicate VT modifier records.
                    elif key.wVirtualKeyCode != 0x12 or char == "\0":
                        continue  # An Alt (VK_MENU) release can carry a committed character.
                    chars.append(char * key.wRepeatCount)
            if chars:
                text = decoder.decode("".join(chars).encode("utf-16-le", "surrogatepass"))
                if text:
                    for event in parser.feed(text):
                        self.process_event(event)


class WindowsInlineDriver(WindowsDriver):
    """Windows driver with input handling but without alternate-screen mode."""

    @property
    def is_inline(self) -> bool:
        return True

    def process_message(self, message: Message) -> None:
        if isinstance(message, events.CursorPosition):
            # Mouse reports use terminal coordinates; inline frames may start below shell output.
            self.cursor_origin = (message.x, message.y)
            return
        super().process_message(message)

    def start_application_mode(self) -> None:
        loop = asyncio.get_running_loop()
        self._restore_console = win32.enable_application_mode()
        # The inherited close() restores the mode saved above after the final frame.
        _disable_classic_console_wrap(self._file)
        self._writer_thread = WriterThread(self._file)
        self._writer_thread.start()
        self._enable_mouse_support()
        self.write("\x1b[?25l")
        self.write("\033[?1004h")
        self.write("\x1b[>1u")
        self.flush()
        self._enable_bracketed_paste()
        self.write("\n" * self._app.INLINE_PADDING)
        self.flush()
        self._event_thread = _ConsoleEventMonitor(
            loop, self._app, self.exit_event, self.process_message
        )
        self._event_thread.start()

    def stop_application_mode(self) -> None:
        self._disable_bracketed_paste()
        self.disable_input()
        self.write("\x1b[<u\x1b[?25h")
        self.write("\033[?1004l")
        self.flush()

