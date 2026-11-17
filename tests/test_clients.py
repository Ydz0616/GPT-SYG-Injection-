import pytest

from live_lab import clients
# from live_lab.channels.base import InboundMessage


class Sink:
    def __init__(self):
        self.steps = []

    async def step(self, step):
        self.steps.append(step)

'''
async def test_echo_client_answers_and_reports_progress():
    sink = Sink()
    msg = InboundMessage(chat_id="phone:local", sender_id="local", text="weather in Tokyo",
                         source="web", identity_kind="person_id", progress=sink)
    result = await clients.get("echo")(msg)
    assert "weather in Tokyo" in result.text
    assert [s.name for s in sink.steps] == ["echo"]
'''

def test_unknown_client_is_rejected():
    with pytest.raises(ValueError):
        clients.get("nope")
