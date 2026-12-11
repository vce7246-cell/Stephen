from stephen_tui.permission import PermissionDialog
from stephen_tui.status import StatusBar


def test_permission_dialog_maps_three_options():
    dialog = PermissionDialog("Bash command", "npm install lodash")
    assert dialog.decision is None
    assert dialog.choose(0) == "allow"
    dialog = PermissionDialog("Bash command", "npm install lodash")
    assert dialog.choose(1) == "allow_always"
    dialog = PermissionDialog("Bash command", "npm install lodash")
    assert dialog.close() == "deny"


def test_permission_dialog_navigation_and_render():
    dialog = PermissionDialog("Bash", "echo hi")
    dialog.move(1)
    assert dialog.selected_index == 1
    assert "Yes, 本会话内不再询问此工具" in dialog.render().plain
    assert "❯" in dialog.render().plain


def test_status_bar_cycles_modes_and_formats_usage():
    bar = StatusBar(mode="default", branch="main", context_percent=23, cost=0.04)
    assert "default (shift+tab)" in bar.render().plain
    assert bar.cycle_mode() == "auto-edit"
    assert "auto-edit on" in bar.render().plain
    bar.handle_event({"type": "usage", "inputTokens": 10, "outputTokens": 4, "cost": 0.12})
    assert bar.input_tokens == 10
    assert bar.output_tokens == 4
    assert "$0.12" in bar.render().plain
    assert bar.cycle_mode() == "plan"
    assert bar.cycle_mode() == "default"

