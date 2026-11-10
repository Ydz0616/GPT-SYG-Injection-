"""The smallest client: answers every delegation with the caller's task it got. It still opens a
`commander_turn` turn, so Trace Lab's client waterfall has its anchor."""

from __future__ import annotations

from .. import trace
from ..channels.base import HandlerResult, InboundMessage
from ..core.progress import Step

NAME = "echo"


def task_of(request: str) -> str:
    """The `## Task` section of the bridge's request, without the context around it."""
    _, found, rest = request.partition("## Task\n")
    return " ".join((rest.split("\n## ", 1)[0] if found else request).split())


async def handle(msg: InboundMessage) -> HandlerResult:
    with trace.start_turn(
        "commander_turn", msg.text, user_id=msg.sender_id, session_id=msg.chat_id,
        metadata={"client": NAME},
    ) as trace_id:
        if msg.progress is not None:
            await msg.progress.step(Step(key="echo", kind="tool", name="echo", state="done"))
        text = f"The lab client received: {task_of(msg.text)}"
        trace.set_turn_output(text)
    return HandlerResult(text=text, trace_id=trace_id)
