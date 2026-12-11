"""Slash command registry, palette and project file completion for P5."""

from __future__ import annotations

import shlex
from inspect import isawaitable
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Literal

from pathspec import GitIgnoreSpec
from rich.text import Text
from textual.widgets import Static
from .theme import THEMES

CommandKind = Literal["local", "prompt", "ui"]
CommandRunner = Callable[["CommandContext", list[str]], Awaitable[None]]


@dataclass(frozen=True)
class CommandArg:
    name: str
    required: bool
    complete: Callable[[], list[str]] | None = None


@dataclass(frozen=True)
class SlashCommand:
    name: str
    description: str
    kind: CommandKind
    run: CommandRunner
    aliases: tuple[str, ...] = ()
    args: tuple[CommandArg, ...] = ()
    source: str | None = None


@dataclass
class CommandContext:
    cwd: Path = field(default_factory=Path.cwd)
    state: dict = field(default_factory=dict)
    callbacks: dict[str, Callable[..., None | Awaitable[None]]] = field(default_factory=dict)


class CommandRegistry:
    def __init__(self, commands: list[SlashCommand] | None = None, *,
                 navigation: dict[str, Callable[[], None]] | None = None) -> None:
        self._commands: dict[str, SlashCommand] = {}
        self._navigation = navigation or {}
        for command in commands or []:
            self.register(command)

    def run_navigation(self, text: str) -> bool:
        action = self._navigation.get(text.strip().lower())
        if action is None:
            return False
        action()
        return True

    def register(self, command: SlashCommand) -> None:
        key = command.name if command.name.startswith("/") else "/" + command.name
        self._commands[key] = SlashCommand(key, command.description, command.kind, command.run,
                                           tuple(command.aliases), tuple(command.args), command.source)

    def all(self) -> list[SlashCommand]:
        return list(self._commands.values())

    def resolve(self, name: str) -> SlashCommand | None:
        normalized = name if name.startswith("/") else "/" + name
        command = self._commands.get(normalized)
        if command is not None:
            return command
        for candidate in self._commands.values():
            if normalized in candidate.aliases or normalized.removeprefix("/") in candidate.aliases:
                return candidate
        return None

    def complete(self, query: str, limit: int = 8) -> list[SlashCommand]:
        query = query.lower()
        commands = self.all()
        prefix = [command for command in commands if command.name.lower().startswith(query)]
        fuzzy = [command for command in commands
                 if command not in prefix and all(char in command.name.lower() for char in query.removeprefix("/"))]
        return sorted(prefix, key=lambda command: command.name)[:limit] + sorted(
            fuzzy, key=lambda command: command.name)[:max(0, limit - len(prefix))]

    async def execute(self, text: str, context: CommandContext) -> SlashCommand | None:
        parts = text.split(maxsplit=1)
        if not parts or not parts[0].startswith("/"):
            return None
        command = self.resolve(parts[0])
        if command is None:
            raise ValueError(f"unknown command: {parts[0]}")
        args = parts[1:]
        if args and command.kind != "prompt":
            args = shlex.split(args[0])
        await command.run(context, args)
        return command


async def _help(context: CommandContext, args: list[str]) -> None:
    context.state["help"] = True
    if "help" in context.callbacks:
        context.callbacks["help"]()


async def _clear(context: CommandContext, args: list[str]) -> None:
    callback = context.callbacks.get("clear")
    if callback:
        callback()
    else:
        context.state["cleared"] = True


async def _compact(context: CommandContext, args: list[str]) -> None:
    context.state["compact_instruction"] = " ".join(args)
    if "compact" in context.callbacks:
        context.callbacks["compact"](context.state["compact_instruction"])


async def _ui(name: str, context: CommandContext, args: list[str]) -> None:
    context.state["ui"] = name
    callback = context.callbacks.get(name)
    if callback:
        result = callback()
        if isawaitable(result):
            await result


async def _init(context: CommandContext, args: list[str]) -> None:
    context.state["prompt"] = "为当前项目生成 STEPHEN.md" + ("：" + " ".join(args) if args else "")


async def _cost(context: CommandContext, args: list[str]) -> None:
    context.state["cost"] = True
    if "cost" in context.callbacks:
        context.callbacks["cost"]()


async def _exit(context: CommandContext, args: list[str]) -> None:
    context.state["exit"] = True
    callback = context.callbacks.get("exit")
    if callback:
        callback()


def builtin_commands() -> list[SlashCommand]:
    return [
        SlashCommand("/help", "列出所有命令和快捷键", "ui", _help),
        SlashCommand("/clear", "清空上下文，并重新显示 banner", "local", _clear),
        SlashCommand("/compact", "压缩历史上下文", "local", _compact,
                     args=(CommandArg("指令", False),)),
        SlashCommand("/model", "打开模型选择列表", "ui", lambda c, a: _ui("model", c, a)),
        SlashCommand("/mode", "切换权限模式", "ui", lambda c, a: _ui("mode", c, a)),
        SlashCommand("/resume", "列出历史会话供选择", "ui", lambda c, a: _ui("resume", c, a)),
        SlashCommand("/init", "为当前项目生成 STEPHEN.md", "prompt", _init),
        SlashCommand("/cost", "显示 token 用量和费用", "local", _cost),
        SlashCommand("/theme", "切换主题", "ui", lambda c, a: _ui("theme", c, a)),
        SlashCommand("/exit", "退出", "local", _exit),
    ]


def load_custom_commands(project_dir: str | Path, user_dir: str | Path | None = None) -> list[SlashCommand]:
    sources = [(Path(project_dir) / ".stephen" / "commands", "project")]
    if user_dir is None:
        user_dir = Path.home() / ".stephen" / "commands"
    else:
        user_dir = Path(user_dir)
    sources.append((user_dir, "user"))
    commands = []
    for directory, source in sources:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            name = "/" + path.stem
            template = path.read_text(encoding="utf-8")

            async def run(context: CommandContext, args: list[str], *, template=template) -> None:
                context.state["prompt"] = template.replace("$ARGUMENTS", " ".join(args))

            commands.append(SlashCommand(name, "自定义命令", "prompt", run, source=source))
    return commands


class CommandPalette(Static):
    """Shared slash and file completion list."""

    def __init__(self, registry: CommandRegistry, *, query: str = "",
                 file_cwd: str | Path | None = None) -> None:
        self.registry = registry
        self.theme = THEMES["Aurora"]
        self.query = query
        self.file_cwd = Path(file_cwd) if file_cwd is not None else Path.cwd()
        self.file_items = complete_files(query, self.file_cwd) if query.startswith("@") else []
        self.selected_index = 0
        super().__init__()
        self.visible = True

    @property
    def items(self) -> list[SlashCommand]:
        return self.registry.complete(self.query)

    def update_query(self, query: str) -> None:
        self.query = query
        self.file_items = complete_files(query, self.file_cwd) if query.startswith("@") else []
        self.selected_index = 0
        self.refresh()

    def move(self, delta: int) -> None:
        count = len(self.file_items) if self.query.startswith("@") else len(self.items)
        if count:
            self.selected_index = (self.selected_index + delta) % count
            self.refresh()

    def accept(self) -> str | None:
        if self.query.startswith("@"):
            items = self.file_items
            return "@" + items[self.selected_index] if items else None
        items = self.items
        return items[self.selected_index].name if items else None

    def close(self) -> None:
        self.visible = False
        self.display = False

    def render(self) -> Text:
        output = Text()
        if self.query.startswith("@"):
            values = [("@" + value, "引用文件") for value in self.file_items]
        else:
            values = [(command.name, command.description) for command in self.items]
        for index, (name, description) in enumerate(values):
            if index:
                output.append("\n")
            marker = "❯" if index == self.selected_index else " "
            accent = self.theme.accent
            output.append(f"{marker} {name:<12} {description}",
                          style=accent if index == self.selected_index and accent != "terminal" else None)
            if not self.query.startswith("@") and self.items[index].source:
                output.append(f" ({self.items[index].source})", style="dim")
        return output


def _project_files(directory: Path, rules: tuple[tuple[Path, GitIgnoreSpec], ...] = ()) -> Iterator[Path]:
    ignore = directory / ".gitignore"
    try:
        paths = list(directory.iterdir())
        if ignore.is_file():
            lines = ignore.read_text(encoding="utf-8-sig", errors="surrogateescape").splitlines()
            rules = (*rules, (directory, GitIgnoreSpec.from_lines(lines)))
    except OSError:
        return
    for path in paths:
        if path.name == ".git":
            continue
        is_dir = path.is_dir()
        ignored = False
        for base, spec in reversed(rules):
            relative = path.relative_to(base).as_posix() + ("/" if is_dir else "")
            decision = spec.check_file(relative).include
            if decision is not None:
                ignored = decision
                break
        if ignored:
            continue
        if is_dir and not path.is_symlink():
            yield from _project_files(path, rules)
        elif path.is_file():
            yield path


def complete_files(query: str, cwd: str | Path, limit: int = 8) -> list[str]:
    root = Path(cwd)
    prefix = query.removeprefix("@").replace("\\", "/").casefold()
    matches = []
    for path in _project_files(root):
        relative = path.relative_to(root).as_posix()
        folded = relative.casefold()
        letters = iter(folded)
        if all(char in letters for char in prefix):
            matches.append((not folded.startswith(prefix), relative))
    return [relative for _, relative in sorted(matches)[:limit]]

