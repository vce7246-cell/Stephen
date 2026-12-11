import asyncio

from stephen_tui.commands import (CommandContext, CommandPalette, CommandRegistry,
                                   complete_files, builtin_commands, load_custom_commands)


def test_registry_orders_prefix_then_fuzzy_and_limits_to_eight():
    registry = CommandRegistry(builtin_commands())
    items = registry.complete("/mo")
    assert [item.name for item in items[:2]] == ["/mode", "/model"]
    assert len(registry.complete("/")) <= 8


def test_builtin_commands_execute_through_registry():
    async def run():
        context = CommandContext()
        registry = CommandRegistry(builtin_commands())
        await registry.execute("/compact focus auth", context)
        await registry.execute("/init project", context)
        await registry.execute("/theme", context)
        return context.state

    state = asyncio.run(run())
    assert state["compact_instruction"] == "focus auth"
    assert "STEPHEN.md" in state["prompt"]
    assert state["ui"] == "theme"


def test_custom_commands_load_from_project_and_user(tmp_path):
    project = tmp_path / "project"
    (project / ".stephen" / "commands").mkdir(parents=True)
    user = tmp_path / "user"
    user.mkdir()
    (project / ".stephen" / "commands" / "review.md").write_text("Review $ARGUMENTS", encoding="utf-8")
    (user / "ship.md").write_text("Ship $ARGUMENTS", encoding="utf-8")
    commands = load_custom_commands(project, user)
    assert {(command.name, command.source) for command in commands} == {("/review", "project"), ("/ship", "user")}


def test_palette_navigation_and_acceptance():
    palette = CommandPalette(CommandRegistry(builtin_commands()), query="/mo")
    assert palette.accept() == "/mode"
    palette.move(1)
    assert palette.accept() == "/model"
    palette.close()
    assert palette.visible is False


def test_palette_reuses_file_completion_for_at_queries(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth.ts").write_text("", encoding="utf-8")
    palette = CommandPalette(CommandRegistry(), query="@src/", file_cwd=tmp_path)
    assert palette.accept() == "@src/auth.ts"


def test_file_completion_respects_gitignore(tmp_path):
    (tmp_path / ".gitignore").write_text("secret.txt\nignored/\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth.ts").write_text("", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("", encoding="utf-8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "x.ts").write_text("", encoding="utf-8")
    assert complete_files("@src/", tmp_path) == ["src/auth.ts"]
    assert complete_files("@", tmp_path) == [".gitignore", "src/auth.ts"]

