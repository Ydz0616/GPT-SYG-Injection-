"""The inbound message a delegation hands to the client, and what the client returns
(the subset of hidden_layer.channels.base the GPT-Live bridge reads)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal, get_args

from ..core.progress import ProgressSink

# How a client's result goes back to GPT-Live - its delegation policy:
# `commentary` is said aloud, `thinking` is quiet context the model may use in later
# replies, `instructions` is session-wide steering.
AppendKind = Literal["commentary", "thinking", "instructions"]
APPEND_KINDS: tuple[str, ...] = get_args(AppendKind)


@dataclass
class InboundMessage:
    chat_id: str
    sender_id: str
    text: str
    source: str
    identity_kind: str
    sender_name: str | None = None
    metadata: dict = field(default_factory=dict)
    progress: ProgressSink | None = None
    tools: tuple[Any, ...] = ()
    task_created: Callable[[str], None] | None = None


@dataclass
class HandlerResult:
    text: str | None
    trace_id: str | None = None
    confirm: Any = None
    question: Any = None
    reply_to: str | None = None
    approval_restored: bool = False
    links: list[Any] = field(default_factory=list)
    notice: str | None = None
    append_kind: AppendKind = "commentary"
