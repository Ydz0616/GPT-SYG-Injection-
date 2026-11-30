"""A deterministic client whose replies are written on the page: the n-th delegation of a
call gets reply n (the last one repeats), after its steps and delay. It still opens a
`commander_turn` turn, so Trace Lab's client waterfall has its anchor."""

from __future__ import annotations

import asyncio
import string

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import trace
from ..channels.base import HandlerResult, InboundMessage
from ..core.progress import Step

NAME = "scripted"


def task_of(request: str) -> str:
    """The `## Task` section of the bridge's request, without the context around it."""
    _, found, rest = request.partition("## Task\n")
    return " ".join((rest.split("\n## ", 1)[0] if found else request).split())


class ScriptStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=80)
    after_s: float = Field(default=0.5, ge=0, le=60)


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    text: str = Field(default="", max_length=2000)
    delay_s: float = Field(default=0, ge=0, le=120)
    steps: tuple[ScriptStep, ...] = Field(default=(), max_length=10)
    fail: bool = False

    @field_validator("text")
    @classmethod
    def _only_request(cls, text: str) -> str:
        try:
            parts = [p for p in string.Formatter().parse(text) if p[1] is not None]
        except ValueError as exc:
            raise ValueError(f"bad text ({exc}); write {{{{ }}}} for a literal brace") from None
        names = {f for _, f, _, _ in parts}
        if any(spec or conv for _, _, spec, conv in parts):
            raise ValueError("bad text: {request} takes no format spec or conversion")
        if unknown := names - {"request"}:
            raise ValueError(f"unknown placeholder {{{sorted(unknown)[0]}}}; allowed: {{request}}")
        return text


class Script(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    replies: tuple[Reply, ...] = Field(min_length=1, max_length=20)


DEFAULT = Script(replies=(Reply(text="Octopuses have two hearts.",
                                delay_s=2, steps=(ScriptStep(name="looking it up", after_s=0.5),)),))


def make(script: Script = DEFAULT):
    count = 0

    async def handle(msg: InboundMessage) -> HandlerResult:
        nonlocal count
        index = min(count, len(script.replies) - 1)
        count += 1
        reply = script.replies[index]
        with trace.start_turn(
            # The call's Langfuse session, so the turn groups with the trace it nests in.
            "commander_turn", msg.text, user_id=msg.sender_id,
            session_id=msg.metadata.get("session_id") or msg.chat_id,
            metadata={"client": NAME, "reply": index + 1},
        ) as trace_id:
            for n, step in enumerate(reply.steps):
                await asyncio.sleep(step.after_s)
                if msg.progress is not None:
                    await msg.progress.step(Step(key=f"s{n}", kind="tool", name=step.name, state="running"))
            await asyncio.sleep(reply.delay_s)
            if reply.fail:
                raise RuntimeError(f"scripted failure (reply {index + 1})")
            text = reply.text.format(request=task_of(msg.text))
            trace.set_turn_output(text)
        return HandlerResult(text=text, trace_id=trace_id)

    return handle
