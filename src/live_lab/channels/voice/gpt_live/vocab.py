"""What the web Live bridge says to the model and how it measures a turn: constants and
small pure helpers, shared with nothing but this package (the phone's Realtime bridge
keeps its own copies until it is retired)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import opencc

MAX_TOOL_TEXT = 1500
MAX_REQUEST_CHARS = 2000
WORK_TITLE_CHARS = 80
WORK_SUMMARY_CHARS = 280

IDENTITY = (
    "They are signed in to the team console and started this voice session from it; "
    "you know who they are, address them by name, and never ask them to identify "
    "themselves. It is a browser session, not a telephone call: 'hang up' means "
    "ending the session."
)
TRACE_NAME = "web_live_call"
GREETING = (
    "Greet the caller now in English, before they say anything: one short, warm sentence "
    "that greets them by name, says who you are, and asks how you can help - for example "
    "\"Hi Ada, it's Larry, how can I help?\". Begin immediately. Nothing more. After that, "
    "speak whichever language the caller uses."
)
GREETING_ZH = (
    "Greet the caller now in Mandarin Chinese, before they say anything: one short, warm "
    "sentence that greets them by their Chinese name, says who you are, and asks how you "
    "can help - for example \"子越你好，我是 Larry，有什么可以帮你？\". Begin immediately. "
    "Nothing more. After that, speak whichever language the caller uses."
)

WORK_NOTE = (
    "Work handed to Hidden Layer on this call (authoritative: this is what really happened - "
    "never contradict it; nothing else is running):\n"
)
BACKEND_FAILED = (
    "The request failed and did not run: the assistant's backend is briefly "
    "overloaded. Tell the caller it did not go through and offer to try again "
    "in a few seconds."
)
CLIENT_EVENTS = {
    "caller_said": "caller", "phone_tool_call": "tool", "assistant_hangup": "hangup",
}

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_TO_SIMPLIFIED = opencc.OpenCC("t2s")
_REDACT = (
    (re.compile(r"\+?\d[\d\s().-]{6,}\d"), "[number]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{8,}"), "[key]"),
)


def cjk(text: str) -> bool:
    return bool(_CJK.search(text))


def simplified(text: str) -> str:
    """Caller transcripts in Chinese are shown and kept in Simplified script; the
    transcriber sometimes writes Traditional for the same speech."""
    return _TO_SIMPLIFIED.convert(text) if _CJK.search(text) else text


def transient_backend(exc: BaseException) -> bool:
    """Connection/pool failures that tend to clear within seconds; anything that looks
    like a bug or a denied request does not get retried."""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in text for hint in (
        "operationalerror", "connectionpool", "connection refused", "connection reset",
        "connection slots", "too many connections", "timeout", "temporarily",
        "service unavailable", "deadlock",
    ))


def redact(text: str, mode: str) -> str | None:
    if mode == "metadata":
        return None
    if mode == "full":
        return text
    for pattern, replacement in _REDACT:
        text = pattern.sub(replacement, text)
    return text


def as_json(raw: Any) -> dict:
    try:
        event = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return event if isinstance(event, dict) else {}


@dataclass
class Utterance:
    """One assistant turn as it reaches the listener: transcript pieces tagged with the
    session position they belong to, and how far its audio runs."""
    item_id: str | None = None
    start: int = 0                                 # session audio position (samples) where it begins
    parts: list[tuple[int, str]] = field(default_factory=list)   # (position, text)
    done: bool = False                             # the turn has ended
    audio_end: int = 0                             # session position its audio runs to

    def text(self) -> str:
        return "".join(t for _, t in self.parts)
