"""The work a Live call has handed to Hidden Layer, as the bridge knows it.

Single responsibility: one ledger per call of every request the voice model made, where
its answer goes, and how far it has got. Everything the bridge tells the model about
pending work, every refusal of a delivery the caller did not ask for, and every result
still owed after the caller hangs up is read from here — never from what the model
said it was doing.

Two deliveries, chosen per request:

    live       the answer is read out on the call; one that is still running when the
               call ends is sent to the caller's Feishu DM instead of being dropped
    feishu_dm  a durable dispatcher task; it keeps running after the call and its
               result is pushed to the caller's Feishu DM. Only on the caller's own
               request: the model must quote what the caller said, and the quote must
               match something the caller actually said on this call.
"""

from __future__ import annotations

import difflib
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Protocol

Delivery = Literal["live", "feishu_dm"]
Effect = Literal["lookup", "action"]
State = Literal["running", "answered", "queued", "delivered", "undelivered"]
DELIVERIES: tuple[Delivery, ...] = ("live", "feishu_dm")
EFFECTS: tuple[Effect, ...] = ("lookup", "action")
NOTE_FINISHED = 6
NOTE_RESULT_CHARS = 300
NOTE_ELAPSED_STEP_S = 5

# How closely the model's quote must match a caller turn: ASR and the model hear the
# same audio but punctuate, space, and occasionally word it a little differently.
QUOTE_MIN_CHARS = 2
QUOTE_MIN_MATCH = 0.8
_STRIP = re.compile(r"[\W_]+", re.UNICODE)


def _norm(text: str) -> str:
    return _STRIP.sub("", unicodedata.normalize("NFKC", text).casefold())


def heard(quote: str, turns: list[str]) -> bool:
    """Did the caller say `quote` (near enough) in one of `turns`?"""
    q = _norm(quote)
    if len(q) < QUOTE_MIN_CHARS:
        return False
    for turn in turns:
        t = _norm(turn)
        if q in t:
            return True
        match = difflib.SequenceMatcher(None, q, t, autojunk=False)
        if sum(block.size for block in match.get_matching_blocks()) >= QUOTE_MIN_MATCH * len(q):
            return True
    return False


# Live calls in progress by chat id (phone:<person>), for proactive pushes from the org.
ACTIVE: dict[str, Any] = {}


class BackOffice(Protocol):
    """What the bridge needs from the dispatcher: durable tasks, and its outbox-backed
    push to a chat (a Feishu open_id is the person's DM)."""

    push: Callable[..., Awaitable[object]] | None

    def enqueue(self, *, chat_id: str, origin: str, created_by: str = "",
                person_id: str | None = None, sender_id: str = "", title: str, goal: str,
                dedupe_key: str | None = None) -> str | None: ...


@dataclass
class Job:
    call_id: str
    request: str
    delivery: Delivery
    state: State
    result: str = ""
    task_id: str = ""
    effect: Effect = "lookup"
    started: float = field(default_factory=time.monotonic)
    id: str = ""          # T1, T2, ... in the order the call started them
    parent: str = ""      # the earlier request on this call this one follows up on
    outcome: str = ""     # "", "failed" (never ran), "approval" (parked on the board), "cancelled"
    approval_id: str = ""  # the board approval it is parked on
    open_id: str = ""     # the caller's Feishu DM, once a running request was moved there
    delegation_id: str = ""
    caller_turn_id: str = ""
    revision: int = 1
    append_kind: str = "commentary"  # how the client asked for its result to go back

    def elapsed(self) -> str:
        seconds = int(time.monotonic() - self.started) // NOTE_ELAPSED_STEP_S * NOTE_ELAPSED_STEP_S
        return f"running for {seconds}s" if seconds else "just started"


@dataclass
class CallWork:
    jobs: dict[str, Job] = field(default_factory=dict)
    issued: int = 0

    def next_id(self) -> str:
        self.issued += 1
        return f"T{self.issued}"

    def root(self, job_id: str) -> str:
        """The top-level request `job_id` belongs to: follow-ups nest one level only."""
        for job in self.jobs.values():
            if job.id == job_id:
                return job.parent or job.id
        return ""

    def start(self, call_id: str, request: str, effect: Effect = "lookup",
              job_id: str = "", parent: str = "") -> Job:
        job = Job(call_id, request, "live", "running", effect=effect,
                  id=job_id or self.next_id(), parent=parent)
        self.jobs[call_id] = job
        return job

    def queued(self, call_id: str, request: str, task_id: str, effect: Effect = "lookup",
               job_id: str = "", parent: str = "") -> Job:
        job = Job(call_id, request, "feishu_dm", "queued", task_id=task_id, effect=effect,
                  id=job_id or self.next_id(), parent=parent)
        self.jobs[call_id] = job
        return job

    def owed(self) -> list[Job]:
        """Live answers the caller never heard: finished after the call, not yet sent."""
        return [j for j in self.jobs.values() if j.delivery == "live" and j.state == "answered"]

    def pending(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.state in ("running", "queued")]

    def finished_actions(self) -> list[Job]:
        return [j for j in self.jobs.values()
                if j.effect == "action" and j.state in ("delivered", "answered")]

    def note(self, *, web: bool = False) -> str:
        """What really happened to each request, for the model to answer "is it done yet?"
        and "did you send it?" from: finished replies first, then what is in flight."""
        finished = self.finished_actions()
        lines = []
        if finished:
            lines.append("Finished actions - these replies are what really happened:")
            if len(finished) > NOTE_FINISHED:
                lines.append(f"- ({len(finished) - NOTE_FINISHED} earlier finished actions are not "
                             "shown here; they did happen - ask_hidden_layer can look them up)")
            for job in finished[-NOTE_FINISHED:]:
                lines.append(f"- action: {job.request[:200]} -> reply: "
                             f"{' '.join(job.result.split())[:NOTE_RESULT_CHARS]}")
            lines.append("Still pending:")
        pending = []
        for job in self.pending():
            if job.state == "running" and job.delivery == "feishu_dm":
                doing = "carried out" if job.effect == "action" else "looked up"
                pending.append(f"- [{job.id}] moved to the background, still being {doing}, "
                               f"{job.elapsed()} (its reply goes to the caller's Feishu DM, not "
                               f"this call; it keeps going after the call ends): {job.request[:200]}")
            elif job.state == "running":
                doing = "carried out" if job.effect == "action" else "looked up"
                pending.append(f"- [{job.id}] still being {doing}, {job.elapsed()} (answer comes "
                               f"back on this call; the caller already knows it is running, so "
                               f"do not announce it again unless asked): {job.request[:200]}")
            elif job.state == "queued":
                if web:
                    pending.append(f"- queued as background task #{job.task_id} "
                                   f"(result stays on this web page): {job.request[:200]}")
                else:
                    pending.append(f"- queued as background task #{job.task_id} (result goes to the caller's "
                                   f"Feishu DM, not this call): {job.request[:200]}")
        return "\n".join(lines + (pending or ["- nothing is running"]))
