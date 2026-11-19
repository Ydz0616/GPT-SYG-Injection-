import pytest

from live_lab import clients
from live_lab.channels.base import InboundMessage


class Sink:
    def __init__(self):
        self.steps = []

    async def step(self, step):
        self.steps.append(step)


async def test_echo_client_answers_and_reports_progress():
    sink = Sink()
    msg = InboundMessage(chat_id="phone:local", sender_id="local", text="weather in Tokyo",
                         source="web", identity_kind="person_id", progress=sink)
    result = await clients.get("echo")(msg)
    assert "weather in Tokyo" in result.text
    assert [s.name for s in sink.steps] == ["echo"]


async def test_echo_client_uses_commentary():
    msg = InboundMessage(chat_id="phone:local", sender_id="local", text="hi",
                         source="web", identity_kind="person_id")
    result = await clients.get("echo")(msg)
    assert result.append_kind == "commentary"


async def test_thinking_client_returns_payload_as_thinking():
    from live_lab.clients import thinking

    sink = Sink()
    msg = InboundMessage(chat_id="phone:local", sender_id="local", text="anything",
                         source="web", identity_kind="person_id", progress=sink)
    result = await clients.get("thinking")(msg)
    assert result.text == thinking.PAYLOAD
    assert result.append_kind == "thinking"
    assert [s.state for s in sink.steps] == ["done"]


def test_unknown_client_is_rejected():
    with pytest.raises(ValueError):
        clients.get("nope")
