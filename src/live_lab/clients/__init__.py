"""Delegation clients: what answers GPT-Live's delegations. A client is built per call
from the page's script and is an async handler `InboundMessage -> HandlerResult`; the
bridge does not know which one it talks to."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..channels.base import HandlerResult, InboundMessage
from . import scripted

Client = Callable[[InboundMessage], Awaitable[HandlerResult]]

CLIENTS: dict[str, Callable[[scripted.Script], Client]] = {"scripted": scripted.make}


def get(name: str) -> Callable[[scripted.Script], Client]:
    try:
        return CLIENTS[name]
    except KeyError:
        raise ValueError(f"unknown client {name!r}; choose one of {sorted(CLIENTS)}") from None
