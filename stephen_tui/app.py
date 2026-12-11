"""Unified inline Textual application for Stephen TUI."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from shutil import get_terminal_size

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.geometry import Size
from textual.screen import Screen
from textual.widgets import Static

from .agent import AgentEvent, AgentSession
from .banner import WelcomeBanner
from .commands import CommandContext, CommandPalette, CommandRegistry, builtin_commands, load_custom_commands
from .messages import AssistantMessage, MessageList, UserMessage
from .permission import PermissionDialog
from .model_picker import ModelPicker
from .prompt_input import PromptInput
from .spinner import Spinner
from .status import StatusBar
from .theme import ColorLevel, THEMES, detect_color_level
from . import windows_clipboard


class ConversationScreen(Screen):
    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        height = super().get_content_height(container, viewport, width)
        # The flexible history pane contributes no rows to Textual's inline
        # measurement. Include its natural height before the terminal height cap.
        for child in self.children:
            if isinstance(child, MessageList):
                height += child.get_content_height(container, viewport, width)
        return height


class StephenApp(App[None]):
    """Inline app whose only agent dependency is AgentSession."""

    CSS = """
    MessageList { height: 1fr; }
    PromptInput { height: 5; border: round $border; }
    PromptInput.bash-mode { border: round ansi_yellow; }
    #queued-message { height: auto; display: none; }
    UserMessage, AssistantMessage { margin-bottom: 1; }
    ToolCallBlock, CommandPalette { margin-left: 2; }
    CommandPalette { height: auto; }
    StatusBar { height: 1; }
    """
    BINDINGS = [
        Binding("tab", "accept_completion", show=False, priority=True),
        Binding("up", "previous_command", show=False, priority=True),
        Binding("down", "next_command", show=False, priority=True),
        Binding("ctrl+c", "prompt_ctrl_c", show=False, priority=True),
        Binding("ctrl+o", "toggle_tool_details", show=False, priority=True),
        Binding("shift+tab", "cycle_mode", show=False, priority=True),
        Binding("escape", "close_completion", show=False, priority=True),
        Binding("ctrl+l", "clear_screen", show=False, priority=True),
    ]

    def get_driver_class(self):
        if os.name == "nt":
            from .windows_inline_driver import WindowsInlineDriver
            return WindowsInlineDriver
        return super().get_driver_class()

    def get_default_screen(self) -> Screen:
        return ConversationScreen(id="_default")

    def __init__(self, session: AgentSession, *, cwd: str | Path | None = None,
                 version: str = "0.1.0", model: str = "default-model",
                 banner_setting: str = "auto", branch: str | None = None) -> None:
        self.session = session
        self._local_copy_sequence: int | None = None
        self._spinner: Spinner | None = None
        self._accepted_file: str | None = None
        self.cwd = Path(cwd or os.getcwd())
        self.branch = branch
        self.version = version
        self.model = self._session_model_label(model)
        self.banner_setting = banner_setting
        self.registry = CommandRegistry(builtin_commands() + load_custom_commands(self.cwd), navigation={
            "home": lambda: self.query_one(MessageList).scroll_home(animate=False, immediate=True),
            "end": lambda: self.query_one(MessageList).scroll_end(animate=False, immediate=True),
        })
        self.command_context = CommandContext(cwd=self.cwd, callbacks={
            "help": self._show_help,
            "clear": self._clear_view,
            "mode": self.action_cycle_mode,
            "theme": self._cycle_theme,
            "compact": self._compact,
            "model": self._choose_model,
            "resume": self._resume,
            "cost": lambda: self._notice(self.query_one(StatusBar).usage_summary()),
            "exit": self.exit,
        })
        super().__init__()

    def _session_model_label(self, fallback: str) -> str:
        label = getattr(self.session, "model_label", None)
        return label or (self.session.reply_models.current if self.session.reply_models else fallback)

    def compose(self) -> ComposeResult:
        columns, rows = self.size.width, self.size.height
        if not columns or not rows:
            columns, rows = get_terminal_size((80, 24))
        is_tty = self.console.is_terminal
        color_level = detect_color_level(is_tty=is_tty)
        banner = WelcomeBanner(columns=columns, rows=rows, is_tty=is_tty,
                               color_level=color_level, theme=THEMES["Aurora"],
                               version=self.version, model=self.model, cwd=str(self.cwd),
                               banner_setting=self.banner_setting)
        banner.display = banner.variant != "off"
        yield MessageList(banner, theme=THEMES["Aurora"])
        yield Static(id="queued-message", markup=False)
        yield PromptInput(read_clipboard=self._paste_text, complete_on_enter=self._complete_on_enter,
                          run_navigation=self.registry.run_navigation,
                          on_submit=self._submit, on_interrupt=self._interrupt,
                          on_close_popup=self._close_palette, on_exit=self.exit,
                          on_clear_screen=self.action_clear_screen)
        yield CommandPalette(self.registry, file_cwd=self.cwd)
        yield StatusBar(branch=self.branch)

    def on_mount(self) -> None:
        self.query_one(CommandPalette).display = False
        prompt = self.query_one(PromptInput)
        self.watch(prompt, "queued_message", self._show_queue_hint)
        prompt.focus()
        self._listen_for_task_results()

    def _listen_for_task_results(self) -> None:
        self.workers.cancel_group(self, "task-results")
        session = self.session
        notifications = getattr(session, "task_notifications", None)
        if notifications is None:
            return

        async def listen():
            messages = self.query_one(MessageList)
            async for summary in notifications():
                if self.session is not session:
                    return
                messages.mount(AssistantMessage(summary, streaming=False, theme=messages.theme))

        self.run_worker(listen, group="task-results", exit_on_error=False)

    def _show_queue_hint(self, message: str | None) -> None:
        hint = self.query_one("#queued-message", Static)
        hint.update(message or "")
        hint.display = message is not None

    def _uses_windows_clipboard(self) -> bool:
        return sys.platform == "win32" and self.app_focus and self.is_inline and not self.is_headless and not self.is_web

    def copy_to_clipboard(self, text: str) -> None:
        if self._uses_windows_clipboard():
            self._local_copy_sequence = windows_clipboard.sequence_number()
        super().copy_to_clipboard(text)

    def _paste_text(self) -> str:
        if self._uses_windows_clipboard():
            # Classic consoles may ignore OSC 52. Keep our last copy until the OS clipboard changes.
            if self._local_copy_sequence and self._local_copy_sequence == windows_clipboard.sequence_number():
                return self.clipboard
            text = windows_clipboard.read_text()
            if text is not None:
                return text
        return self.clipboard

    def _submit(self, text: str) -> None:
        self.query_one(PromptInput).set_running(True)
        if not text.startswith("/"):
            self.query_one(MessageList).add_user(text)
        asyncio.create_task(self._consume(text))

    def action_prompt_ctrl_c(self) -> None:
        self.query_one(PromptInput).handle_prompt_key("ctrl+c")

    def _remove_spinner(self) -> None:
        if self._spinner is not None:
            self._spinner.remove()
            self._spinner = None

    def _interrupt(self) -> None:
        self.session.interrupt()
        self._remove_spinner()

    def action_toggle_tool_details(self) -> None:
        self.query_one(MessageList).action_toggle_tool_details()

    def action_close_completion(self) -> None:
        self._close_palette()

    def action_clear_screen(self) -> None:
        messages = self.query_one(MessageList)
        messages.current_assistant = None
        messages.tool_blocks.clear()
        banner = messages.query_one(WelcomeBanner)
        for child in messages.children:
            if child is not banner:
                child.remove()
        banner.display = False

    def on_text_area_changed(self, event) -> None:
        self._update_completion(event.text_area.text)

    def _update_completion(self, text: str) -> None:
        palette = self.query_one(CommandPalette)
        if self._accepted_file is not None:
            suffix = text.removeprefix(self._accepted_file)
            if text.startswith(self._accepted_file) and (not suffix or suffix[0].isspace()):
                palette.display = False
                return
            self._accepted_file = None
        if (text.startswith("/") and len(text.split()) == 1 and not text[-1].isspace()) or text.startswith("@"):
            palette.update_query(text)
            palette.display = True
        else:
            palette.display = False

    def _close_palette(self) -> None:
        self.query_one(CommandPalette).display = False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "close_completion":
            return isinstance(self.focused, PromptInput) and self.query_one(CommandPalette).display
        if action in {"previous_command", "next_command", "accept_completion"}:
            if not isinstance(self.focused, PromptInput):
                return False
            palette = self.query_one(CommandPalette)
            if not palette.display:
                return False
            if palette.query.startswith("@"):
                return True
            return bool(palette.items)
        return super().check_action(action, parameters)

    def action_previous_command(self) -> None:
        self.query_one(CommandPalette).move(-1)

    def action_next_command(self) -> None:
        self.query_one(CommandPalette).move(1)

    def _complete_on_enter(self, text: str) -> bool:
        palette = self.query_one(CommandPalette)
        if palette.query != text:
            self._update_completion(text)
        if palette.display and (text.startswith("@") or palette.items and palette.accept() != text):
            self.action_accept_completion()
            return True
        return False

    def action_accept_completion(self) -> None:
        palette = self.query_one(CommandPalette)
        if not palette.display:
            return
        value = palette.accept()
        if value is not None:
            prompt = self.query_one(PromptInput)
            if value.startswith("@"):
                self._accepted_file = value
                prompt.set_value(value)
                prompt.move_cursor(prompt.document.end)
            else:
                prompt.set_value(value + " ")
            palette.display = False

    def _notice(self, text: str) -> None:
        notice = Static(Text(text))
        self.query_one(MessageList).mount(notice)
        self.call_after_refresh(notice.scroll_visible, animate=False, top=True)

    async def _pick(self, picker: ModelPicker) -> str | None:
        await self.mount(picker, before=self.query_one(StatusBar))
        picker.focus()
        try:
            return await picker.choice
        finally:
            await picker.remove()
            self.query_one(PromptInput).focus()

    async def _choose_model(self) -> None:
        models = self.session.reply_models
        if models is None:
            self._notice("AgentSession 未提供模型列表或模型切换接口。")
            return
        banner = self.query_one(WelcomeBanner)
        selected = None
        while True:
            routes = await asyncio.to_thread(models.available)
            if not routes:
                self._notice("没有已配置且获准的回复模型。")
                return
            picker = ModelPicker(routes, models.current, banner.theme.accent)
            if selected in routes:
                picker.cursor = routes.index(selected)
            selected = await self._pick(picker)
            if selected is None:
                return
            levels = await asyncio.to_thread(models.efforts, selected)
            effort = None
            if levels:
                current = (models.effort or "") if selected == models.current else None
                choice = await self._pick(ModelPicker(
                    ("", *levels), current, banner.theme.accent,
                    title=f"思考强度 · {selected}", labels={"": "模型默认"}))
                if choice is None:
                    continue
                effort = choice or None
            await asyncio.to_thread(models.select, selected, effort)
            self.model = banner.model = models.current
            banner.refresh(layout=True)
            detail = f" · 思考强度：{effort or '模型默认'}" if levels else ""
            self._notice(f"当前回复模型：{self.model}{detail}")
            return

    def _compact(self, keyword: str) -> None:
        if self.session.compact is None:
            self._notice("AgentSession 未提供上下文压缩接口。")
            return
        original, retained = self.session.compact(keyword)
        self._notice(f"近期问答摘录：保留 {retained} / {original} 字符。")

    async def _resume(self) -> None:
        history = self.session.history
        if history is None:
            self._notice("AgentSession 未提供历史会话列表或恢复接口。")
            return
        banner = self.query_one(WelcomeBanner)

        async def choose(title, options):
            return await self._pick(ModelPicker(tuple(options), None, banner.theme.accent,
                                                title=title, labels=options))

        while True:
            sessions = history.sessions()
            if not sessions:
                self._notice("没有可恢复的历史会话。")
                return
            target = await choose("历史会话", sessions)
            if target is None:
                return
            scope = await choose(f"恢复会话 · {history.primary}", {
                "local": "仅本地恢复", "share": "允许主路由使用近期问答"})
            if scope is not None:
                break
        if self.query_one(PromptInput).queue:
            raise ValueError("请在排队消息发送完毕后恢复会话。")
        self.session, turns = history.restore(target, scope == "share")
        self._listen_for_task_results()
        self.action_clear_screen()
        messages = self.query_one(MessageList)
        if turns:
            await messages.mount(*(UserMessage(text) if role == "user" else
                                   AssistantMessage(text, streaming=False, theme=messages.theme)
                                   for role, text in turns))
        self.model = banner.model = self._session_model_label(self.model)
        status = self.query_one(StatusBar)
        status.context_percent = status.cost = None
        status.has_usage = False
        status.refresh()
        self._notice("已恢复会话。" + ("主回复路由可使用近期问答。" if scope == "share" else "仅本地恢复。"))

    def _clear_view(self) -> None:
        self.action_clear_screen()
        banner = self.query_one(WelcomeBanner)
        banner.resize(self.size.width, self.size.height)
        banner.display = banner.variant != "off"
        self._notice("已清除画面。核心会话上下文仍保留。")

    def action_cycle_mode(self) -> None:
        mode = self.query_one(StatusBar).cycle_mode()
        self._notice(f"界面模式：{mode}。核心权限策略未改变。")

    def _cycle_theme(self) -> None:
        names = tuple(THEMES)
        current = self.query_one(WelcomeBanner).theme.name
        theme = THEMES[names[(names.index(current) + 1) % len(names)]]
        for widget in self.query("WelcomeBanner, MessageList, AssistantMessage, ToolCallBlock, StatusBar, CommandPalette"):
            widget.theme = theme
            widget.refresh()
        self._notice(f"主题：{theme.name}")

    def _show_help(self) -> None:
        lines = [f"{c.name}  {c.description}" + (f" ({c.source})" if c.source else "")
                 for c in self.registry.all()]
        self._notice("\n".join([*lines, "", "Enter 发送 · Shift+Enter 或反斜杠加 Enter 换行",
                               "↑/↓ 浏览历史或选择候选 · Tab/Enter 接受补全",
                               "输入 home 回到对话开头，输入 end 回到最新消息",
                               "Esc 中断或关闭 · Esc Esc 重新编辑上一条消息",
                               "Ctrl+C 清空输入，一秒内双击退出 · Ctrl+O 切换工具详情",
                               "Shift+Tab 切换权限模式 · Ctrl+L 清屏并保留会话"]))

    async def _run_command(self, text: str) -> str | None:
        try:
            command = await self.registry.execute(text, self.command_context)
            if command and command.kind == "prompt":
                return self.command_context.state.pop("prompt")
        except ValueError as exc:
            self._notice(f"命令错误：{exc}")
        return None

    async def _consume(self, text: str) -> None:
        message_list = self.query_one(MessageList)
        status = self.query_one(StatusBar)
        prompt = self.query_one(PromptInput)
        try:
            if text.startswith("/"):
                expanded = await self._run_command(text)
                if expanded is None:
                    return
                message_list.add_user(text)
                text = expanded
            self._spinner = Spinner(theme=message_list.theme)
            self.mount(self._spinner, before=self.query_one("#queued-message"))
            async for event in self.session.send(text):
                if event["type"] in {"error", "done"}:
                    self._remove_spinner()
                await self._handle_event(event, message_list, status)
        finally:
            self._remove_spinner()
            prompt.finish_current()

    async def _handle_event(self, event: AgentEvent, message_list: MessageList, status: StatusBar) -> None:
        if event["type"] == "model_changed":
            banner = self.query_one(WelcomeBanner)
            self.model = banner.model = event["model"]
            banner.refresh(layout=True)
            return
        message_list.handle_event(event)
        status.handle_event(event)
        if event.get("type") == "permission_request":
            if self._spinner is not None:
                self._spinner.display = False
            selected = asyncio.get_running_loop().create_future()
            dialog = PermissionDialog(event.get("tool", "tool"), event.get("detail", ""),
                                      theme=message_list.theme, on_decision=selected.set_result)
            await self.mount(dialog)
            dialog.focus()
            self.session.respond_permission(event["id"], await selected)
            await dialog.remove()
            self.query_one(PromptInput).focus()
            if self._spinner is not None:
                self._spinner.display = True
        elif event.get("type") == "error":
            assistant = message_list.start_assistant()
            assistant.append_delta(event.get("message", ""), now=1.0)
            assistant.finish()
            message_list.current_assistant = None

    def respond_permission(self, decision: str) -> None:
        self.query_one(PermissionDialog).choose(("allow", "allow_always", "deny").index(decision))


def run_app(session: AgentSession, *, cwd: str | Path | None = None,
            version: str = "0.1.0", model: str = "default-model",
            banner_setting: str = "auto", branch: str | None = None) -> int:
    if not sys.stdout.isatty():
        print(f"Stephen v{version}")
        return 0
    StephenApp(session, cwd=cwd, version=version, model=model,
               banner_setting=banner_setting, branch=branch).run(inline=True, inline_no_clear=True)
    return 0

