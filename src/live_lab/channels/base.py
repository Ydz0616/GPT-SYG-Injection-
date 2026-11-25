"""The inbound message a delegation hands to the client, and what the client returns
(the subset of hidden_layer.channels.base the GPT-Live bridge reads)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.progress import ProgressSink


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
    # Lab only: (channel, result template) for this one delegation, over the call's policy.
    append: tuple[str, str] | None = None
