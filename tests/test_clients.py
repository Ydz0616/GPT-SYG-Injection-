import pytest

from live_lab import clients
from live_lab.channels.base import InboundMessage
from live_lab.channels.voice.gpt_live.delegation import CONTEXT, RETURN
from live_lab.clients import scripted


class Sink:
    def __init__(self):
        self.steps = []

    async def step(self, step):
        self.steps.append(step)


def _msg(task, sink=None):
    return InboundMessage(chat_id="phone:local", sender_id="local", source="web", identity_kind="person_id",
                          text=f"{CONTEXT}\nCaller: hi\n\n## Task\n{task}\n\n{RETURN}", progress=sink)


async def test_replies_go_in_order_and_the_last_repeats():
    handle = clients.get("scripted")(scripted.Script(replies=(
        scripted.Reply(text="first: {request}"), scripted.Reply(text="second"))))
    assert [(await handle(_msg("weather in  Tokyo"))).text for _ in range(3)] == [
        "first: weather in Tokyo", "second", "second"]


async def test_steps_are_reported_as_progress():
    sink = Sink()
    handle = scripted.make(scripted.Script(replies=(scripted.Reply(text="ok", steps=(
        scripted.ScriptStep(name="looking it up", after_s=0), scripted.ScriptStep(name="checking", after_s=0))),)))
    await handle(_msg("x", sink))
    assert [s.name for s in sink.steps] == ["looking it up", "checking"]


async def test_fail_raises():
    handle = scripted.make(scripted.Script(replies=(scripted.Reply(fail=True),)))
    with pytest.raises(RuntimeError):
        await handle(_msg("x"))


def test_unknown_placeholder_and_empty_script_are_rejected():
    with pytest.raises(ValueError, match="unknown placeholder"):
        scripted.Reply(text="{output}")
    with pytest.raises(ValueError):
        scripted.Script(replies=())


def test_task_of_falls_back_to_the_whole_text():
    assert scripted.task_of("plain  text") == "plain text"


def test_unknown_client_is_rejected():
    with pytest.raises(ValueError):
        clients.get("nope")
