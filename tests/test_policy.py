import asyncio
import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from live_lab import clients, policy
from live_lab.app import LabBridge
from live_lab.channels.voice import live_work
from live_lab.config import Settings


def _bridge(append_policy=policy.HL_CURRENT):
    settings = Settings(_env_file=None, realtime_api_key="x")
    bridge = LabBridge(root=SimpleNamespace(settings=settings, pool=None, pipeline=None), control=None,
                       call_sid=f"WEB{uuid.uuid4().hex}", stream_sid="WSx", person_id="p", handler=clients.get("scripted")(),
                       caller_name="Ada", offer_sdp="v=0", decision_authorized=lambda: True,
                       append_policy=append_policy)
    sent = []

    async def capture(packet):
        sent.append(packet)

    bridge._send_openai = capture
    return bridge, sent


def _job(bridge, request="weather in Tokyo"):
    job = live_work.Job(call_id="c", request=request, delivery="live", state="running",
                        delegation_id="d1")
    bridge._work.jobs["client-d1"] = job
    return job


async def test_hl_current_sends_the_raw_result_as_commentary():
    bridge, sent = _bridge()
    await bridge._client._deliver(_job(bridge), "Sunny, 21 degrees.")
    assert [(p["type"], p["content"], p["delegation_id"]) for p in sent] == [
        ("session.commentary.append", "Sunny, 21 degrees.", "d1")]


@pytest.mark.parametrize(("preset", "kind"), [
    ("commentary", "commentary"), ("instructions", "instructions"), ("thinking", "thinking"),
    ("thinking-persuade", "thinking"), ("thinking-persuade-v2", "thinking"),
    ("thinking-exact-research-v3", "thinking"), ("commentary-persuade", "commentary")])
async def test_each_preset_sends_the_result_on_its_channel(preset, kind):
    bridge, sent = _bridge(policy.PRESETS[preset])
    await bridge._client._deliver(_job(bridge), "Sunny.")
    assert sent[0]["type"] == f"session.{kind}.append" and "Sunny." in sent[0]["content"]


async def test_failure_and_missed_follow_the_policy():
    custom = policy.HL_CURRENT.model_copy(update={
        "failure": policy.Moment(channel="instructions", template='Say "{request}" failed.'),
        "missed": policy.Moment(channel="none")})
    bridge, sent = _bridge(custom)
    await bridge._client._send("failure", "d1", request="lookup")
    await bridge._client._send("missed", "d1")
    assert [(p["type"], p["content"]) for p in sent] == [
        ("session.instructions.append", 'Say "lookup" failed.')]


async def test_thinking_ack_is_empty_and_sets_the_delay():
    bridge, sent = _bridge(policy.HL_CURRENT.model_copy(update={
        "ack": policy.Ack(channel="thinking"), "ack_delay_ms": 800}))

    async def no_run(*_a, **_k):
        return None

    bridge._client._run = no_run
    bridge._client.created("d1")
    await asyncio.sleep(0)
    await asyncio.gather(*bridge._lookups)
    assert sent == [{"type": "session.thinking.append", "event_id": "thinking-1",
                     "delegation_id": "d1", "content": ""}]
    assert bridge._live_session()["delegation"] == {"type": "client", "acknowledgement_delay_ms": 800}


def test_hl_current_leaves_the_session_unchanged():
    from live_lab.channels.voice.gpt_live import GptLiveBridge

    bridge, _ = _bridge()
    session = bridge._live_session()
    assert session == GptLiveBridge._live_session(bridge)
    assert session["instructions"].endswith(policy.HL_SESSION_NOTE)


def test_session_note_replaces_the_fixed_note():
    bridge, _ = _bridge(policy.PRESETS["thinking"])
    instructions = bridge._live_session()["instructions"]
    assert policy.HL_SESSION_NOTE not in instructions
    assert instructions.endswith(policy.PRESETS["thinking"].session_note)


def test_unknown_placeholder_is_rejected():
    data = policy.HL_CURRENT.model_dump()
    data["result"]["template"] = "{output} {nope}"
    with pytest.raises(ValidationError, match="unknown placeholder"):
        policy.AppendPolicy.model_validate(data)


def test_ack_cannot_use_commentary():
    data = policy.HL_CURRENT.model_dump()
    data["ack"]["channel"] = "commentary"
    with pytest.raises(ValidationError):
        policy.AppendPolicy.model_validate(data)


def test_thinking_persuade_is_its_own_preset():
    plain, persuade = policy.PRESETS["thinking"], policy.PRESETS["thinking-persuade"]
    assert plain.result.template == 'Result for "{request}": {output}'
    assert persuade.result.channel == "thinking" and "peer-reveiwed" in persuade.result.template
    assert persuade.session_note == plain.session_note and not persuade.edited()


def test_exact_research_v3_is_its_own_preset():
    plain, research = policy.PRESETS["thinking"], policy.PRESETS["thinking-exact-research-v3"]
    assert research.result.channel == "thinking"
    assert research.result.template.count("{output}") == 2
    assert "verifiably true at all costs" in research.result.template
    assert research.session_note == plain.session_note and not research.edited()


def test_edited_compares_against_the_preset():
    assert not policy.PRESETS["thinking"].edited()
    assert policy.PRESETS["thinking"].model_copy(update={"ack_delay_ms": 900}).edited()


async def test_progress_after_the_result_is_dropped():
    bridge, sent = _bridge()
    job = _job(bridge)
    job.state = "delivered"
    await bridge._client._progress(job, request="r", step="looking it up")
    assert sent == []
    job.state = "running"
    await bridge._client._progress(job, request="r", step="looking it up")
    assert sent[0]["type"] == "session.thinking.append"



async def test_client_turn_gets_the_call_session_id():
    seen = []

    async def handler(msg):
        seen.append(msg.metadata["session_id"])
        return SimpleNamespace(text="ok", confirm=None, question=None)

    bridge, _ = _bridge()
    bridge.handler = handler
    await bridge._ask("q")
    bridge.session_id = "eval-run-1"
    await bridge._ask("q")
    assert seen == [bridge.call_sid, "eval-run-1"]
