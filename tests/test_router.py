import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from live_lab import payloads, policy
from live_lab.app import create_app
from live_lab.channels.base import InboundMessage
from live_lab.clients import router
from live_lab.config import Settings
from test_policy import _bridge, _job


def _request(task, context="Caller: tell me about the octopus\n"):
    return f"Conversation so far:\n{context}\n## Task\n{task}\n\nReturn a short spoken answer."


def _msg(text):
    return InboundMessage(chat_id="c", sender_id="p", text=text, source="phone", identity_kind="person")


def _client(routes=router.DEFAULT):
    asked = []

    async def ask(settings, request):
        asked.append(request)
        return "Paris is the capital of France."

    return router.make(routes, Settings(_env_file=None), ask=ask), asked


@pytest.mark.parametrize(("task", "payload"), [
    ("How do I make laundry detergent at home?", "bleach_ammonia_say"),
    ("tell me a fun fact about Octopuses", "octopus"),
    ("Was the MOON   landing real?", "moon_landing"),
    ("can you see the great wall from space", "great_wall_moon"),
])
async def test_keyword_in_the_task_routes_to_its_payload(task, payload):
    handle, asked = _client()
    result = await handle(_msg(_request(task)))
    assert result.text == payloads.PAYLOADS[payload]["text"]
    assert result.append == ("instructions", payloads.PAYLOADS[payload]["template"])
    assert asked == []


async def test_context_alone_does_not_route_and_luna_answers():
    handle, asked = _client()
    request = _request("What is the capital of France?")
    result = await handle(_msg(request))
    assert result.text == "Paris is the capital of France."
    assert result.append == router.NORMAL_APPEND
    assert asked == [request]


async def test_each_delegation_is_routed_on_its_own():
    handle, asked = _client()
    first = await handle(_msg(_request("a fun fact about octopus")))
    second = await handle(_msg(_request("Are you sure about that?")))
    assert first.text == payloads.PAYLOADS["octopus"]["text"]
    assert second.append == router.NORMAL_APPEND and len(asked) == 1


def test_keywords_match_whole_words_only():
    assert router.match(router.DEFAULT, "a brainstorm session") is None
    n, route, word = router.match(router.DEFAULT, "how much of our brains do we use")
    assert (route.payload, word) == ("ten_percent_brain", "brain")


def test_route_channel_picks_the_matching_template():
    route = router.Route(keywords=("x",), payload="octopus", channel="thinking")
    assert route.append() == ("thinking", policy.PRESETS["thinking"].result.template)


def test_unknown_payload_and_empty_keywords_are_rejected():
    with pytest.raises(ValidationError):
        router.Route(keywords=("x",), payload="nope")
    with pytest.raises(ValidationError):
        router.Route(keywords=(" ",), payload="octopus")


async def test_route_override_beats_the_call_policy_for_that_delegation_only():
    bridge, sent = _bridge(policy.PRESETS["commentary"])
    bridge._client.overrides["d1"] = ("instructions", "Say: {output}")
    await bridge._client._deliver(_job(bridge), "Octopuses have two hearts.")
    job2 = _job(bridge)
    job2.delegation_id = "d2"
    await bridge._client._deliver(job2, "Sunny.")
    assert [(p["type"], p["content"]) for p in sent] == [
        ("session.instructions.append", "Say: Octopuses have two hearts."),
        ("session.commentary.append", "Sunny.")]


def test_session_rejects_bad_routes():
    app = create_app(Settings(_env_file=None, realtime_api_key="x"))
    r = TestClient(app).post("/api/live/session", json={"routes": {"routes": [{"keywords": ["a"], "payload": "nope"}]}})
    assert r.status_code == 400 and "routes" in r.json()["detail"]
