from pathlib import Path

from stephen_tui.prompt_input import HistoryStore, PromptInput


def test_history_is_persisted_as_jsonl(tmp_path: Path):
    store = HistoryStore(tmp_path / "history.jsonl")
    store.append("first")
    store.append("第二条")
    assert store.read() == ["first", "第二条"]
    assert '"text": "first"' in (tmp_path / "history.jsonl").read_text(encoding="utf-8")


def test_enter_submits_and_backslash_enter_adds_newline(tmp_path: Path):
    sent = []
    prompt = PromptInput(history=HistoryStore(tmp_path / "history.jsonl"), on_submit=sent.append)
    prompt.set_value("hello")
    assert prompt.handle_prompt_key("enter") == "hello"
    assert sent == ["hello"]
    prompt.set_value("line\\")
    prompt.move_cursor(prompt.document.end)
    prompt.handle_prompt_key("enter")
    assert prompt.text == "line\n"


def test_large_paste_is_folded_and_expanded(tmp_path: Path):
    prompt = PromptInput(history=HistoryStore(tmp_path / "history.jsonl"))
    original = "\n".join(f"line {index}" for index in range(12))
    placeholder = prompt.paste(original)
    assert placeholder == "[Pasted text #1 +11 lines]"
    assert prompt.text == placeholder
    assert prompt.expand_pasted(prompt.text) == original


def test_running_input_is_queued(tmp_path: Path):
    sent = []
    prompt = PromptInput(history=HistoryStore(tmp_path / "history.jsonl"), on_submit=sent.append)
    prompt.set_running(True)
    prompt.set_value("queued request")
    assert prompt.submit() is None
    assert prompt.queued_message == "queued: queued request"
    prompt.finish_current()
    assert sent == ["queued request"]


def test_history_navigation_and_bash_mode(tmp_path: Path):
    store = HistoryStore(tmp_path / "history.jsonl")
    store.append("one")
    store.append("two")
    prompt = PromptInput(history=store)
    assert prompt.history_up() == "two"
    assert prompt.history_up() == "one"
    assert prompt.history_down() == "two"
    prompt.set_value("! echo hi")
    assert prompt.bash_mode is True


def test_global_shortcuts(tmp_path: Path):
    calls = {"interrupt": 0, "close": 0, "restore": [], "exit": 0, "clear": 0}
    prompt = PromptInput(
        history=HistoryStore(tmp_path / "history.jsonl"),
        on_interrupt=lambda: calls.__setitem__("interrupt", calls["interrupt"] + 1),
        on_close_popup=lambda: calls.__setitem__("close", calls["close"] + 1),
        on_restore=lambda text: calls["restore"].append(text),
        on_exit=lambda: calls.__setitem__("exit", calls["exit"] + 1),
        on_clear_screen=lambda: calls.__setitem__("clear", calls["clear"] + 1),
    )
    prompt.set_running(True)
    prompt.handle_prompt_key("escape", now=1.0)
    assert calls["interrupt"] == 1
    prompt.history_items = ["previous"]
    prompt.handle_prompt_key("escape", now=1.5)
    assert calls["restore"] == ["previous"]
    prompt.handle_prompt_key("ctrl+c", now=2.0)
    prompt.handle_prompt_key("ctrl+c", now=2.5)
    prompt.handle_prompt_key("ctrl+l", now=3.0)
    assert calls["exit"] == 1
    assert calls["clear"] == 1

