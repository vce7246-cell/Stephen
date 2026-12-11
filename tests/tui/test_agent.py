import asyncio

from stephen_tui.agent import MockAgentSession


def test_basic_fixture_covers_required_event_types():
    async def replay():
        session = MockAgentSession("fixtures/basic.json")
        return [event async for event in session.send("hello")]

    events = asyncio.run(replay())
    assert {event["type"] for event in events} == {
        "text_delta", "tool_start", "tool_end", "permission_request", "usage", "error", "done",
    }
    parts = [event["text"] for event in events if event["type"] == "text_delta"]
    assert len(parts) >= 2 and all(parts)
    assert "".join(parts) == "我先检查相关文件。"
    assert events[-1]["type"] == "done"


def test_mock_replays_events_and_accepts_permission():
    async def run():
        session = MockAgentSession([{"type": "text_delta", "text": "hello"}])
        events = [event async for event in session.send("hello")]
        session.respond_permission("permission-1", "allow_always")
        return events, session.permission_responses

    events, responses = asyncio.run(run())
    assert events == [{"type": "text_delta", "text": "hello"}]
    assert responses == {"permission-1": "allow_always"}


def test_interrupt_stops_replay():
    async def run():
        session = MockAgentSession([
            {"type": "text_delta", "text": "first"},
            {"type": "text_delta", "text": "second"},
        ])
        events = []
        async for event in session.send("hello"):
            events.append(event)
            session.interrupt()
        return events

    assert asyncio.run(run()) == [{"type": "text_delta", "text": "first"}]

