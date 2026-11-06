"""Progress — the microkernel's in-run observation seam (closed set, v1).

A run takes tens of seconds and, until this seam existed, said nothing while it
worked: the surface acknowledged the message and then went silent until the
whole turn was over. This module names what a run may report about ITSELF while
it is still running, so a surface that can show progress has something
channel-neutral to render.

Core defines only the VOCABULARY — the fact shape and the callable shape. It
knows no channel and imports none (R3.1): a `Step` carries no card, no message
id, no template, and no prose. `kind`/`name`/`detail` are facts about the run;
turning them into a sentence in someone's language is the renderer's job, the
same division `core.outbound` already draws for delivered messages.

Why this seam grows now: `core.hooks` records that the turn's later stage
boundaries "grow a hook here only when a real consumer arrives, never
speculatively". A progress surface is that arrival. The card lifecycle it
drives stays channel-side, exactly where `core.outbound` put card updates and
reaction acks.

`NULL_PROGRESS` is the inert sink, so a producer never branches on None.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

# What a step is doing. "running" is the only non-terminal state; a sink that
# never sees the terminal event (the run died mid-tool) must still be able to
# close, so terminality is a property of the STEP, never of the stream.
StepState = Literal["running", "done", "failed"]

# What produced the step. "thinking" is the run itself between tool calls (the
# model is being called); "tool" is one tool invocation. A new kind is a
# protocol change reviewed as such, never a producer-private extension.
StepKind = Literal["thinking", "tool"]


@dataclass(frozen=True)
class Step:
    """One reportable moment inside a run.

    `key` identifies the step across its own updates — a tool call's id, so the
    "done" event replaces the "running" one instead of appending a second line.
    Steps with the same key are the same step; the sink keeps the last.

    `name` is the tool's registered name ("feishu_cli"), `detail` a SHORT
    factual summary of what it was called with. Producers must keep `detail`
    to the shape a human reads at a glance and must never put argument VALUES
    in it — a progress line is rendered into a group chat where the asker is
    not the only reader.

    `ms` is the step's elapsed time, filled on the terminal event only.
    """

    key: str
    kind: StepKind
    name: str = ""
    detail: str = ""
    state: StepState = "running"
    ms: int = 0


class ProgressSink(Protocol):
    """Where a run reports its own progress.

    One method: the run announces a step, the sink decides what that is worth.
    Implementations MUST return promptly — a sink is called from inside the
    agent loop, so any transport work belongs on a throttled background flush,
    never inline. Implementations MUST NOT raise: a progress surface that fails
    is a cosmetic loss, and it may never be the reason a turn dies.
    """

    async def step(self, step: Step) -> None:
        """Announce a new step, or a state change on one already announced."""
        ...


class TaskProgress(ProgressSink, Protocol):
    """A progress sink that can also settle into the run's OUTCOME.

    `ProgressSink` is the PRODUCER's vocabulary — a run announces its steps into
    it. This second shape is the OWNER's: whoever started the run (today the
    dispatcher's worker) alone knows how it ended, and a surface that can show
    that — a card that turns green, red, or folds away — takes the verdict
    through these three verbs rather than a second delivery.

    `finish` turns the surface into the answer, `fail` into the failure;
    both return False when the surface cannot carry the outcome, and the owner
    delivers it exactly as it did before the surface existed. `close` lets the
    surface stand with its steps only — the run is over and whatever it owed
    the reader went out by another road. `pause` is the same standing-down for a
    run that is NOT over: it stopped to ask a human, and a surface that settled
    as "done" there would be claiming an outcome that has not happened yet.
    `confirm` is the ask itself moving onto the surface, so one turn stays one
    message. Same fail-open contract as `step`: an implementation must never
    raise, and must return promptly.
    """

    async def finish(self, text: str, *, trace_id: str | None = None) -> bool:
        """Settle into the answer. `trace_id` is the run's ledger id, carried so
        a surface that collects feedback can key its buttons to it."""
        ...

    async def fail(self, text: str) -> bool:
        """Settle into the failure. `text` is the error line, already rendered
        for a reader — the same words the text fallback would have pushed."""
        ...

    async def close(self) -> None:
        """Settle with steps only, and stop any animation. A no-op once the
        surface has already settled — the owner calls it unconditionally."""
        ...

    async def pause(self) -> bool:
        """Settle as STOPPED-TO-ASK rather than as finished.

        The run parked on a human decision: it has no answer yet and may still
        produce one. A surface that closed here would render the run's own
        "done" state over a turn that is still owed a verdict. False = the
        surface could not carry it; the owner behaves as if it had closed."""
        ...

    async def confirm(self, req: Any) -> bool:
        """Become the approval surface: the ask and its buttons take over.

        True = the surface IS the ask and the owner must NOT also send a
        standalone confirm card. False = it cannot carry one, and the owner
        sends the card exactly as it did before this verb existed.

        `req` is a `core.outbound.ConfirmRequest`, typed `Any` because naming it
        would be a first-party import and this module is a stdlib-only leaf
        (R3.1) — the same rule the AST guard in tests/core asserts. The verb
        belongs here regardless: a surface that can carry an outcome can carry
        the question the run stopped on, and the owner needs one vocabulary."""
        ...


class _NullProgress:
    """The inert sink — accepts everything, remembers nothing."""

    async def step(self, step: Step) -> None:
        return None


NULL_PROGRESS: ProgressSink = _NullProgress()
