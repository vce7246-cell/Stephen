from rich.text import Text
import pytest

from stephen_tui.tools import DiffView, ToolCallBlock


def test_tool_call_states_and_collapsed_default():
    block = ToolCallBlock("tool-1", "Read src/auth/login.ts", status="pending")
    assert block.expanded is False
    assert block.render().plain == "⎿ Read src/auth/login.ts"
    block.set_result(ok=True, output="120 lines")
    assert "✔" in block.render().plain
    block.toggle()
    assert block.expanded is True
    assert "120 lines" in block.render().plain


def test_tool_call_error_state():
    block = ToolCallBlock("tool-1", "Bash", status="running")
    block.set_result(ok=False, output="command failed")
    assert "✘" in block.render().plain
    assert block.status == "error"


def test_diff_view_has_line_numbers_and_semantic_lines():
    diff = "@@ -42,1 +42,1 @@\n- if (token) {\n+ if (token && !isExpired(token)) {"
    rendered = DiffView(diff).render()
    assert isinstance(rendered, Text)
    assert rendered.plain.splitlines() == [
        "⎿ +1 -1",
        "@@ -42,1 +42,1 @@",
        "  42 - if (token) {",
        "  42 + if (token && !isExpired(token)) {",
    ]


@pytest.mark.parametrize(("diff", "summary"), [
    ("@@ -0,0 +1,2 @@\n+one\n+", "⎿ +2 -0"),
    ("@@ -1,2 +0,0 @@\n-\n-two", "⎿ +0 -2"),
])
def test_one_sided_diff_counts_empty_content_lines(diff, summary):
    assert DiffView(diff).render().plain.splitlines()[0] == summary

