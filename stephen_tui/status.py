"""Mode and usage status bar for P6."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from rich.text import Text
from textual.binding import Binding
from textual.widgets import Static

from .theme import THEMES, Theme


class StatusBar(Static):
    modes = ("default", "auto-edit", "plan")
    BINDINGS = [Binding("shift+tab", "cycle_mode", "Cycle mode", show=False)]

    def __init__(self, *, mode: str = "default", branch: str | None = None,
                 context_percent: float | None = None, cost: str | float | None = 0,
                 theme: Theme = THEMES["Aurora"]) -> None:
        if mode not in self.modes:
            raise ValueError("unsupported permission mode")
        self.mode = mode
        self.branch = branch
        self.context_percent = context_percent
        self.cost = cost
        self.input_tokens = 0
        self.output_tokens = 0
        self.has_usage = False
        self.theme = theme
        super().__init__()

    def cycle_mode(self) -> str:
        self.mode = self.modes[(self.modes.index(self.mode) + 1) % len(self.modes)]
        self.refresh()
        return self.mode

    def update_usage(self, input_tokens: int | None, output_tokens: int | None, cost: str | float | None,
                     context_percent: float | None = None) -> None:
        self.has_usage = True
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost = cost
        self.context_percent = (context_percent if type(context_percent) in (int, float)
                                and 0 <= context_percent <= 100 else None)
        self.refresh()

    def handle_event(self, event: dict) -> None:
        if event.get("type") == "usage":
            self.update_usage(event.get("inputTokens", 0), event.get("outputTokens", 0),
                              event.get("cost"), event.get("contextPercent"))
        elif event.get("type") == "usage_unknown":
            self.update_usage(None, None, None)

    def _cost_text(self) -> str:
        if self.cost is None:
            return "UNKNOWN"
        try:
            amount = Decimal(str(self.cost))
            if 0 < amount < Decimal("0.01"):
                return f"${amount.normalize():f}"
            return f"${amount:.2f}"
        except (InvalidOperation, ValueError):
            return str(self.cost)

    def render(self) -> Text:
        mode = "auto-edit on" if self.mode == "auto-edit" else self.mode
        prefix = f"{mode} · " if 0 < self.size.width < 50 else f"{mode} (shift+tab)      "
        branch = f"{self.branch} · " if self.branch else ""
        percent = "—" if self.context_percent is None else f"{self.context_percent:g}%"
        return Text(f"{prefix}{branch}ctx {percent} · {self._cost_text()}")

    def usage_summary(self) -> str:
        if not self.has_usage:
            return "本会话尚未收到用量数据。"
        if self.input_tokens is None:
            return "本轮用量不可核验 · 费用 UNKNOWN"
        return (f"最近一次用量：输入 {self.input_tokens} tokens · 输出 {self.output_tokens} tokens"
                f" · 费用 {self._cost_text()}")

    def action_cycle_mode(self) -> None:
        self.cycle_mode()

