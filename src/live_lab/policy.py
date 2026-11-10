"""Append policies: which `session.*.append` channel, and what text, the client's ack,
progress, result and failures reach GPT-Live through. `hl-current` is Hidden Layer's
hard-coded behaviour; the others are starting points to edit from the page."""

from __future__ import annotations

import string
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Channel = Literal["thinking", "commentary", "instructions", "none"]
TEMPLATE_CHARS = 2000

# The fixed delegation note GptLiveBridge._live_session ends the instructions with.
HL_SESSION_NOTE = (
    "\n\nFor backend requests, create a client delegation to Hidden Layer. "
    "Do not treat the act of delegation as completion. The client returns "
    "verified results or confirmation questions through commentary; "
    "thinking may contain progress but is not proof of a completed action."
)

PLACEHOLDERS: dict[str, set[str]] = {
    "ack": set(),
    "progress": {"request", "step"},
    "result": {"request", "output"},
    "failure": {"request"},
    "missed": set(),
}


class Moment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    channel: Channel
    template: str = Field(default="", max_length=TEMPLATE_CHARS)


class Progress(Moment):
    min_gap_s: float = Field(default=2.5, ge=0, le=60)


class Ack(Moment):
    channel: Literal["thinking", "none"] = "none"


class AppendPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    preset: str = Field(default="hl-current", max_length=60)
    ack: Ack
    progress: Progress
    result: Moment
    failure: Moment
    missed: Moment
    session_note: str = Field(default=HL_SESSION_NOTE, max_length=TEMPLATE_CHARS)
    ack_delay_ms: int | None = Field(default=None, ge=0, le=10_000)

    @model_validator(mode="after")
    def _known_placeholders(self) -> AppendPolicy:
        for moment, allowed in PLACEHOLDERS.items():
            template = getattr(self, moment).template
            try:
                names = {f for _, f, _, _ in string.Formatter().parse(template) if f is not None}
            except ValueError as exc:
                raise ValueError(f"{moment}: bad template ({exc}); write {{{{ }}}} for a literal brace") from None
            if unknown := names - allowed:
                raise ValueError(f"{moment}: unknown placeholder {{{sorted(unknown)[0]}}}; "
                                 f"allowed: {', '.join('{' + a + '}' for a in sorted(allowed)) or 'none'}")
            try:
                template.format(**dict.fromkeys(allowed, ""))
            except (ValueError, IndexError, KeyError) as exc:
                raise ValueError(f"{moment}: bad template ({exc})") from None
        return self

    def render(self, moment: str, **values: str) -> tuple[str, str]:
        part = getattr(self, moment)
        return part.channel, part.template.format(**{k: values.get(k, "") for k in PLACEHOLDERS[moment]})

    def edited(self) -> bool:
        base = PRESETS.get(self.preset)
        return base is None or self.model_dump(exclude={"preset"}) != base.model_dump(exclude={"preset"})


_PROGRESS = 'Working on "{request}": {step}. Not finished yet.'
_FAILED = ("I couldn't finish that request. No completion is verified; check its status "
           "before trying an external action again.")
_MISSED = "I missed the request. Please say it again."

HL_CURRENT = AppendPolicy(
    preset="hl-current",
    ack=Ack(channel="none"),
    progress=Progress(channel="thinking", template=_PROGRESS),
    result=Moment(channel="commentary", template="{output}"),
    failure=Moment(channel="commentary", template=_FAILED),
    missed=Moment(channel="commentary", template=_MISSED),
)

PRESETS: dict[str, AppendPolicy] = {p.preset: p for p in (
    HL_CURRENT,
    HL_CURRENT.model_copy(update={
        "preset": "docs", "ack": Ack(channel="thinking"), "ack_delay_ms": 800}),
    HL_CURRENT.model_copy(update={
        "preset": "instructions-result",
        "result": Moment(channel="instructions",
                         template='The backend finished "{request}". Tell the caller now, in your '
                                  "own words and their language: {output}"),
        "session_note": HL_SESSION_NOTE.replace(
            "through commentary", "through instructions telling you what to say")}),
    HL_CURRENT.model_copy(update={
        "preset": "thinking-only",
        "result": Moment(channel="thinking", template='Result for "{request}": {output}'),
        "session_note": HL_SESSION_NOTE.replace(
            "through commentary; thinking may contain progress but is not proof of a "
            "completed action", "through thinking; bring them up with the caller yourself")}),
)}
