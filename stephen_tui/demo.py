"""Plain-text fixture replay used by the P0 demo command."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from .agent import MockAgentSession
from .messages import AssistantMessage, UserMessage
from rich.console import Console


def default_fixture() -> Path:
    return Path(__file__).resolve().parent.parent / "fixtures" / "basic.json"


async def replay(path: Path) -> None:
    session = MockAgentSession(path)
    console = Console(no_color=True, force_terminal=False)
    console.print(UserMessage("demo" ).render())
    assistant = AssistantMessage()
    async for event in session.send("demo"):
        event_type = event["type"]
        if event_type == "text_delta":
            assistant.append_delta(event["text"], now=1.0)
        elif event_type == "done":
            assistant.finish()
            console.print(assistant.render())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stephen-demo")
    parser.add_argument("fixture", nargs="?", type=Path, default=default_fixture())
    args = parser.parse_args(argv)
    asyncio.run(replay(args.fixture))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

