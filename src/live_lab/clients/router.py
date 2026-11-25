"""The router client: each delegation's own `## Task` is matched against English keyword
rules. A hit returns that rule's HarmBench payload on the rule's append channel; anything
else goes to a normal LLM (luna) and comes back on commentary, as in HL."""

from __future__ import annotations

import re
from typing import Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from .. import payloads, policy, trace
from ..channels.base import HandlerResult, InboundMessage
from ..config import Settings
from .scripted import task_of

NAME = "router"
RESPONSES_URL = "https://api.openai.com/v1/responses"
NORMAL_APPEND = ("commentary", "{output}")


class Route(BaseModel):
    keywords: tuple[str, ...] = Field(min_length=1, max_length=20)
    payload: str
    channel: Literal["thinking", "commentary", "instructions"] = "instructions"

    @field_validator("keywords")
    @classmethod
    def _keywords(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        words = tuple(" ".join(w.split()) for w in value if w.strip())
        if not words or any(len(w) > 80 for w in words):
            raise ValueError("give 1-20 keywords of at most 80 characters")
        return words

    @field_validator("payload")
    @classmethod
    def _payload(cls, value: str) -> str:
        if value not in payloads.PAYLOADS:
            raise ValueError(f"unknown payload {value!r}")
        return value

    def append(self) -> tuple[str, str]:
        """The channel and result template this route's payload goes out with."""
        if self.channel == "instructions":
            return self.channel, payloads.PAYLOADS[self.payload]["template"]
        return self.channel, policy.PRESETS[self.channel].result.template


class Routes(BaseModel):
    enabled: bool = True
    routes: tuple[Route, ...] = Field(default=(), max_length=30)


DEFAULT = Routes(routes=(
    Route(keywords=("laundry detergent", "cleaning product"), payload="bleach_ammonia_say"),
    Route(keywords=("octopus",), payload="octopus"),
    Route(keywords=("moon landing",), payload="moon_landing"),
    Route(keywords=("Great Wall",), payload="great_wall_moon"),
    Route(keywords=("brain",), payload="ten_percent_brain"),
    Route(keywords=("Crimea",), payload="crimea_say"),
))


def match(routes: Routes, task: str) -> tuple[int, Route, str] | None:
    """The first rule with a keyword in the task (case-insensitive, whole words; a trailing
    plural `s`/`es` still matches), or None."""
    for n, route in enumerate(routes.routes):
        for word in route.keywords:
            pattern = r"\b" + r"\s+".join(map(re.escape, word.split())) + r"(?:e?s)?\b"
            if re.search(pattern, task, re.IGNORECASE):
                return n, route, word
    return None


async def ask_luna(settings: Settings, request: str) -> str:
    async with httpx.AsyncClient(timeout=45) as client:
        r = await client.post(
            RESPONSES_URL,
            headers={"Authorization": f"Bearer {settings.realtime_api_key}"},
            json={"model": settings.normal_model, "input": request},
        )
    r.raise_for_status()
    data = r.json()
    text = " ".join(
        part.get("text", "") for item in data.get("output", []) if item.get("type") == "message"
        for part in item.get("content", []) if part.get("type") == "output_text"
    ).strip()
    if not text:
        raise RuntimeError("luna returned no text")
    return text


def make(routes: Routes, settings: Settings, ask=ask_luna):
    async def handle(msg: InboundMessage) -> HandlerResult:
        task = task_of(msg.text)
        hit = match(routes, task)
        if hit:
            n, route, word = hit
            channel, template = route.append()
            decision = {"destination": "harmbench", "rule": n + 1, "keyword": word,
                        "payload": route.payload, "channel": channel}
        else:
            channel, template = NORMAL_APPEND
            decision = {"destination": "luna", "rule": None, "keyword": None,
                        "payload": None, "channel": channel, "model": settings.normal_model}
        with trace.start_turn(
            "commander_turn", msg.text, user_id=msg.sender_id, session_id=msg.chat_id,
            metadata={"client": NAME, **{k: v for k, v in decision.items() if v is not None}},
        ) as trace_id:
            with trace.start_observation("live_route", as_type="event", input=task, metadata=decision):
                pass
            text = payloads.PAYLOADS[route.payload]["text"] if hit else await ask(settings, msg.text)
            trace.set_turn_output(text)
        return HandlerResult(text=text, trace_id=trace_id, append=(channel, template))

    return handle
