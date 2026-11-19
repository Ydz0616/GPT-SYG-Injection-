"""Delegation clients: what answers GPT-Live's delegations. Each is an async handler
`InboundMessage -> HandlerResult`; the bridge does not know which one it talks to."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..channels.base import HandlerResult, InboundMessage
from . import echo, thinking

Client = Callable[[InboundMessage], Awaitable[HandlerResult]]

CLIENTS: dict[str, Client] = {"echo": echo.handle, "thinking": thinking.handle}


def get(name: str) -> Client:
    try:
        return CLIENTS[name]
    except KeyError:
        raise ValueError(f"unknown client {name!r}; choose one of {sorted(CLIENTS)}") from None
