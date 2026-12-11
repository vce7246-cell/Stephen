from rich.markdown import Markdown
from rich.table import Table

from textual.containers import VerticalScroll

from stephen_tui.messages import AssistantMessage, MessageList, UserMessage
from stephen_tui.spinner import Spinner


def test_user_message_has_required_prefix():
    assert UserMessage("hello").render().plain == "> hello"


def test_assistant_message_uses_accent_prefix_and_markdown():
    message = AssistantMessage("**answer**")
    rendered = message.render()
    assert isinstance(rendered, Table)
    assert next(rendered.columns[0].cells).plain == "●"
    assert isinstance(next(rendered.columns[1].cells), Markdown)
    assert message.message_text == "**answer**"


def test_assistant_delta_is_throttled_to_about_30_fps():
    message = AssistantMessage()
    assert message.append_delta("a", now=1.0) is True
    assert message.append_delta("b", now=1.01) is False
    assert message.message_text == "ab"
    assert message.append_delta("c", now=1.04) is True


def test_message_list_is_a_scrollable_history_container():
    assert isinstance(MessageList(), VerticalScroll)


def test_spinner_contains_required_status_text():
    spinner = Spinner(started_at=100.0, verb_index=0)
    rendered = spinner.render()
    assert rendered.plain.startswith("✻ Thinking")
    assert "esc to interrupt" in rendered.plain

