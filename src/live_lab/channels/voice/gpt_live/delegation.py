"""Client delegation: the Live model decides when to hand a turn to Hidden Layer; the
bridge runs that turn through the ordinary HL pipeline (its tools, ApprovalFlow, tasks)
and hands the verified result back for the voice to say.

The speech model owns the conversation - what the caller meant, whether they changed
their mind, whether they want to hang up. Nothing here reads the transcript for intent:
every decision is the Live model's (a delegation) or the commander's (a tool call), and
everything the model is told is journaled so the call can be reconstructed."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from loguru import logger

from .... import tasks
from ....core.progress import Step
from ....interaction_log import InteractionJournal, safe_interaction_content
from ....policy import HL_CURRENT, PLACEHOLDERS, AppendPolicy
from .. import live_work

if TYPE_CHECKING:
    from .bridge import GptLiveBridge

TITLE_CHARS = 60
CONVERSATION_CHARS = 6000    # the transcript history a request carries; older turns drop first
REUSE_CHARS = 1200           # of each earlier result handed back for reuse

CONTEXT = (
    "## Voice conversation context\n"
    "You are helping an assistant in a live voice conversation. Transcripts can contain "
    "mistakes, unfinished phrases, and later corrections. Use the latest context and "
    "verified records. If a needed detail is still unclear, ask for that detail instead "
    "of guessing.\n"
)
RETURN = (
    "## Return the result\n"
    "Reply in the caller's language, written to be spoken: at most three short sentences "
    "with the relevant facts, the task's current status, and the next step. Report an "
    "action as complete only after the tool or service confirmed success. If the outcome "
    "is unclear, say so and what needs to be checked. Leave lists, ids, links and long "
    "detail out of the reply; the web page keeps the full record."
)
TASK_RECEIPT = (
    'Working on "{request}": it has been handed to background task #{task_id}, which is '
    "running now; its result will come back to this call. Not finished yet - you may tell "
    "the caller it is queued, nothing more."
)
GOODBYE = "Say one short goodbye to the caller now, in their language; the call ends after it."


def _active(job: live_work.Job) -> bool:
    return (job.outcome not in {"stale", "cancelled"}
            and (job.state in {"running", "queued"} or job.outcome == "approval"))


def title_of(text: str) -> str:
    return " ".join(text.split())[:TITLE_CHARS]


STEP_WORDS = {
    "load_toolkit": "loading the tools it needs",
    "run_python": "running a lookup script",
    "list_tasks": "checking the task ledger",
    "list_task_activity": "checking recent task activity",
    "run_in_background": "handing the work to a background task",
    "end_call": "wrapping up the call",
}
STEP_PREFIXES = (
    ("github", "looking at GitHub"), ("feishu", "checking Feishu"),
    ("calendar", "checking the calendar"), ("mail", "checking mail"),
    ("memory", "checking memory"), ("search", "searching"),
)


def step_words(name: str) -> str:
    """A progress step as a spoken phrase: tool names and argument names mean nothing
    to the caller, so the speech model gets what the step does instead."""
    name = (name or "").strip()
    if not name:
        return "getting ready"
    if name in STEP_WORDS:
        return STEP_WORDS[name]
    low = name.lower()
    for prefix, words in STEP_PREFIXES:
        if prefix in low:
            return words
    return f"using {name.replace('_', ' ')}"


class _Steps:
    """A request's backend steps: on the task island as they happen, and as quiet
    progress for the speech model so it can answer "what are you doing?"."""

    def __init__(self, owner: ClientDelegator, job: live_work.Job) -> None:
        self._owner, self._job = owner, job
        self._seen: set[str] = set()
        self._last_at = 0.0

    async def step(self, step: Step) -> None:
        try:
            self._owner.bridge._notify_step(self._job.id, step)
            if step.key in self._seen or step.state not in {"running", "done", ""}:
                return
            now = time.monotonic()
            if now - self._last_at < self._owner.policy.progress.min_gap_s or not _active(self._job):
                return
            self._seen.add(step.key)
            self._last_at = now
            self._owner._spawn(self._owner._progress(
                self._job, request=title_of(self._job.request), step=step_words(step.name)))
        except Exception as exc:
            logger.warning("Live progress step dropped: {}", type(exc).__name__)


class ClientDelegator:
    def __init__(self, bridge: GptLiveBridge):
        self.bridge = bridge
        self._journal: InteractionJournal | None = None
        self._seen: set[str] = set()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        self._run_lock = asyncio.Lock()
        # Both sides of the conversation as the transcripts arrive, with the session
        # timeline (start_ms/end_ms) so a request can tell what the caller has heard.
        self._conversation: list[dict] = []
        self._turn_text: dict[str, str] = {}
        self._last_caller_turn = ""
        # Per-delegation (channel, result template) a client chose, over the call's policy.
        self.overrides: dict[str, tuple[str, str]] = {}

    # ── lifecycle ──────────────────────────────────────────────────────────
    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.bridge.root.pool is not None:
            self.journal.append("call.closed", {
                "mode": "client", "end_reason": self.bridge.end_reason,
            }, event_id="call:closed")

    @property
    def journal(self) -> InteractionJournal:
        if self._journal is None:
            self._journal = InteractionJournal(
                self.bridge.root.pool, f"live:{self.bridge.call_sid}", self.bridge.person_id)
        return self._journal

    @property
    def policy(self) -> AppendPolicy:
        return getattr(self.bridge, "append_policy", None) or HL_CURRENT

    async def _send(self, moment: str, delegation_id: str | None, **values: str) -> None:
        """Send one of the client's moments (ack/progress/result/failure/missed) on the
        channel, and with the text, the call's append policy gives it."""
        channel, text = self.policy.render(moment, **values)
        if moment == "result" and delegation_id in self.overrides:
            channel, template = self.overrides[delegation_id]
            text = template.format(**{k: values.get(k, "") for k in PLACEHOLDERS["result"]})
        if channel != "none":
            await self.bridge._append(channel, text, delegation_id=delegation_id, moment=moment)

    async def _progress(self, job: live_work.Job, **values: str) -> None:
        """A step is sent from its own task; once the result has gone, a late "not
        finished yet" would contradict it, so it is dropped."""
        if _active(job):
            await self._send("progress", job.delegation_id, **values)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self.bridge._lookups.add(task)
        task.add_done_callback(self.bridge._lookups.discard)

    # ── what the Live session tells us ─────────────────────────────────────
    def created(self, delegation_id: str, offset_ms: int | None = None) -> None:
        if self._closed or not delegation_id or delegation_id in self._seen:
            return
        self._seen.add(delegation_id)
        if self.policy.ack.channel != "none":
            self._spawn(self._send("ack", delegation_id))
        turn_id = self.bridge._caller_item or self._last_caller_turn or f"heard-{self.bridge._caller_seq}"
        text = self.bridge._caller_text or self._turn_text.get(turn_id, "")
        task = asyncio.create_task(self._run(delegation_id, turn_id, text, offset_ms))
        self._tasks[delegation_id] = task
        self.bridge._lookups.add(task)
        task.add_done_callback(self.bridge._lookups.discard)

    async def wait(self) -> None:
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    def transcript(self, event: dict) -> None:
        item = self.bridge._caller_item
        if item:
            self._turn_text[item] = self.bridge._caller_text
            self._note_turn("caller", item, self.bridge._caller_text,
                            event.get("start_ms"), event.get("end_ms"), whole=True)

    def _note_turn(self, role: str, item_id: str, text: str, start_ms: int | None,
                   end_ms: int | None, *, whole: bool = False) -> None:
        # Caller and assistant fragments interleave while both are talking: a fragment
        # belongs to its item wherever that item sits, not only when it was the last one.
        for turn in reversed(self._conversation[-40:]):
            if turn["item_id"] == item_id and turn["role"] == role:
                turn["text"] = text if whole else turn["text"] + text
                if end_ms is not None:
                    turn["end_ms"] = end_ms
                return
        self._conversation.append({"role": role, "item_id": item_id, "text": text,
                                   "start_ms": start_ms, "end_ms": end_ms})
        if len(self._conversation) > 200:
            self._conversation.pop(0)

    def task_created(self, job: live_work.Job, task_id: str) -> None:
        """The commander just queued a background task for this delegation: bind it to
        the job and tell the speech model at once, with the delegation id, so it can say
        "it's queued" now instead of after the turn ends."""
        if self._closed or job.task_id:
            return
        job.task_id = task_id
        self.bridge._notify_work(job)
        self.journal.append("task.created", {
            "job_id": job.id, "task_id": task_id, "delegation_id": job.delegation_id})
        self._spawn(self.bridge._append(
            "thinking", TASK_RECEIPT.format(request=title_of(job.request), task_id=task_id),
            delegation_id=job.delegation_id))

    def caller_finished(self, item_id: str, text: str) -> None:
        self._last_caller_turn = item_id
        self._turn_text[item_id] = text
        self._note_turn("caller", item_id, text, None, None, whole=True)
        while len(self._turn_text) > 50:
            self._turn_text.pop(next(iter(self._turn_text)))
        self.journal.append("speech.input", {
            "caller_turn_id": item_id, "text": safe_interaction_content(text),
            "audio_not_retained": self.bridge._recorder is None,
        }, event_id=f"caller:{item_id}")

    def assistant(self, delta: str, item_id: str, start_ms: int | None,
                  end_ms: int | None) -> None:
        self._note_turn("assistant", item_id, delta, start_ms, end_ms)

    def assistant_finished(self, item_id: str) -> None:
        turn = next((t for t in reversed(self._conversation)
                     if t["item_id"] == item_id and t["role"] == "assistant"), None)
        if turn is not None:
            self.journal.append("speech.output", {
                **safe_interaction_content({k: v for k, v in turn.items() if k != "role"}),
                "playback_state": "unknown",
            }, event_id=f"speech:{item_id}")

    # ── what the screen tells us ───────────────────────────────────────────
    async def board_decision(self, job_id: str, choice: str) -> None:
        bridge = self.bridge
        job = next((j for j in bridge._work.jobs.values() if j.id == job_id), None)
        if job is None or job.outcome != "approval" or not job.approval_id:
            self.decision_error(job_id, "unavailable", "This confirmation is no longer available.")
            return
        aid = job.approval_id
        try:
            before = self._task_ids()
            result = await bridge.root.pipeline.decide_approval(
                aid, actor_id=bridge.person_id, surface="console", approve=choice == "approved",
            )
        except PermissionError as exc:
            self.decision_error(job.id, "denied", str(exc))
            return
        except Exception as exc:
            logger.warning("Web live approval failed: {}", type(exc).__name__)
            self.decision_error(job.id, "failed", "Decision failed; check its status before retrying.")
            return

        job.outcome, job.state, job.approval_id = "", "delivered", ""
        queued = self._task_ids() - before
        if len(queued) == 1 and not job.task_id:
            job.task_id = queued.pop()
        text = result.text or "No execution result was returned. Check its status before retrying."
        if result.confirm:
            job.outcome, job.approval_id = "approval", result.confirm.approval_id
            text = result.text or result.confirm.body_md or "Another confirmation is required."
        elif result.question:
            text = result.question.question
        elif job.task_id:
            row = tasks.get(bridge.root.pool, job.task_id)
            if row and row["status"] in {"pending", "queued", "running", "in_progress"}:
                job.state = "queued"
                text = result.text or "The task is queued; no completion is verified yet."
            elif row and row["status"] == "failed":
                job.outcome = "failed"
        job.result = text
        self.journal.append("approval.decision", {
            "job_id": job.id, "revision": job.revision, "approval_id": aid,
            "choice": choice, "outcome": job.outcome, "state": job.state,
            "next_approval_id": job.approval_id, "result": text,
        })
        bridge._notify_work(job)
        bridge._notify_screen({"op": "decision", "job_id": job.id})
        try:
            await self._deliver(job, text)
        except Exception as exc:
            self.journal.append("approval.delivery_failed", {
                "job_id": job.id, "error_type": type(exc).__name__})

    def decision_error(self, job_id: str, code: str, message: str) -> None:
        self.journal.append(f"approval.{code}", {"job_id": job_id, "error": message})
        self.bridge._notify_screen({"op": "decision", "job_id": job_id,
                                    "error": message, "code": code, "retryable": True})

    async def cancel(self, job_id: str) -> None:
        job = next((j for j in self.bridge._work.jobs.values() if j.id == job_id), None)
        if job is None or not _active(job):
            return
        job.outcome, job.state = "cancelled", "delivered"
        task = self._tasks.get(job.delegation_id)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if job.task_id and self.bridge.root.pool is not None:
            row = tasks.get(self.bridge.root.pool, job.task_id)
            if (row is not None and row.get("person_id") == self.bridge.person_id
                    and row.get("status") in {"queued", "in_progress", "ready_for_review"}):
                tasks.finish(self.bridge.root.pool, job.task_id, status="cancelled")
        self.journal.append("task.cancelled", {
            "job_id": job.id, "revision": job.revision, "task_id": job.task_id})
        self.bridge._notify_work(job)
        await self.bridge._publish_status()
        await self._deliver(job, f'The caller cancelled "{title_of(job.request)}" on screen. '
                            "Stopped further work; an external action that already started "
                            "may have happened.")

    # ── tools the commander gets on this call ──────────────────────────────
    def extra_tools(self, job: live_work.Job) -> list[Any]:
        from agents import function_tool

        @function_tool
        async def end_call() -> str:
            """End this voice call now, because the caller wants to. Say goodbye first."""
            return await self.hangup(job.delegation_id)

        return [end_call]

    async def hangup(self, delegation_id: str) -> str:
        if self.bridge._goodbye_at is not None:
            return "Already hanging up; nothing more to do."
        self.bridge._goodbye_at = time.monotonic()
        self.journal.append("hangup.accepted", {"delegation_id": delegation_id})
        await self.bridge._append("commentary", GOODBYE, delegation_id=delegation_id)
        return "The call ends after the goodbye. Reply with nothing but a short goodbye."

    # ── the delegated turn ─────────────────────────────────────────────────
    async def _deliver(self, job: live_work.Job, output: str) -> None:
        """Hand the result to the speech model at once; when to say it - now, after the
        caller finishes, or folded into the next turn - is the model's own turn-taking."""
        if self.bridge._call_over or self.bridge._goodbye_at is not None:
            return
        moment = "failure" if job.outcome == "failed" else "result"
        await self._send(moment, job.delegation_id, request=title_of(job.request), output=output)

    def _task_ids(self) -> set[str]:
        """The caller's background task ids: a new one after a turn is this job's task."""
        pool = self.bridge.root.pool
        if pool is None or not self.bridge.person_id:
            return set()
        try:
            return {str(row["id"]) for row in tasks.list_for(
                pool, owner_person_id=self.bridge.person_id)}
        except Exception as exc:  # noqa: BLE001 - a ledger read never fails the turn
            logger.warning("Web client delegation: task list failed: {}", type(exc).__name__)
            return set()

    def _heard(self, offset_ms: int | None) -> tuple[list[dict], int]:
        """The conversation as the caller has experienced it up to the moment they asked:
        every caller turn, and the assistant turns that had started by `offset_ms`
        (the delegation's position on the session timeline). Oldest turns drop first
        to stay within CONVERSATION_CHARS."""
        turns = []
        for turn in self._conversation:
            if not turn["text"].strip():
                continue
            if (turn["role"] == "assistant" and offset_ms is not None
                    and turn["start_ms"] is not None and turn["start_ms"] > offset_ms):
                continue
            turns.append(turn)
        omitted = 0
        while len(turns) > 1 and sum(len(t["text"]) + 12 for t in turns) > CONVERSATION_CHARS:
            turns.pop(0)
            omitted += 1
        return turns, omitted

    def _request(self, job: live_work.Job, text: str, offset_ms: int | None) -> tuple[str, dict]:
        turns, omitted = self._heard(offset_ms)
        lines = [CONTEXT, "Conversation so far, oldest first - this is what the caller has heard; "
                 "short replies and corrections refer to it:"]
        if omitted:
            lines.append(f"({omitted} earlier turns omitted)")
        for turn in turns:
            spoken = " ".join(turn["text"].split())
            if (turn["role"] == "assistant" and offset_ms is not None
                    and turn["end_ms"] is not None and turn["end_ms"] > offset_ms):
                spoken += " (the caller spoke before this finished playing)"
            lines.append(f"{'Caller' if turn['role'] == 'caller' else 'Assistant'}: {spoken}")
        reusable = [j for j in self.bridge._work.jobs.values()
                    if j.id != job.id and j.state in ("delivered", "answered") and j.result]
        if reusable:
            lines.append("")
            lines.append("Results already obtained on this call - reuse them while they hold, "
                         "do not repeat a completed lookup:")
            for done in reusable:
                lines.append(f"- {done.request[:200]} -> {' '.join(done.result.split())[:REUSE_CHARS]}")
        lines.append("")
        lines.append("Work on this call:")
        lines.append(self.bridge._work.note(web=True))
        lines.append("")
        lines.append(f"## Task\n{text}\n")
        lines.append(RETURN)
        shape = {"offset_ms": offset_ms, "turns_included": len(turns), "turns_omitted": omitted,
                 "results_reused": len(reusable)}
        return safe_interaction_content("\n".join(lines)), shape

    async def _run(self, delegation_id: str, turn_id: str, initial_text: str,
                   offset_ms: int | None = None) -> None:
        bridge = self.bridge
        job: live_work.Job | None = None
        try:
            # The model delegated: the caller's turn is over as far as it is concerned,
            # whatever the transcriber still owes. Take the words seen so far.
            if bridge._caller_item == turn_id:
                await bridge._caller_turn_over()
            if bridge._goodbye_at is not None:
                return
            text = safe_interaction_content(self._turn_text.get(turn_id, initial_text)).strip()
            if not text:
                self.journal.append("request.clarification", {
                    "delegation_id": delegation_id, "reason": "no_caller_transcript"})
                await self._send("missed", delegation_id)
                return
            job = bridge._work.start(f"client-{delegation_id}", text)
            job.delegation_id, job.caller_turn_id = delegation_id, turn_id
            bridge._notify_work(job)
            await bridge._publish_status()
            request, shape = self._request(job, text, offset_ms)
            self.journal.append("request.snapshot", {
                "mode": "client", "delegation_id": delegation_id, "job_id": job.id,
                "caller_turn_id": turn_id, "task": text, "request": request, **shape,
                "jobs": [{"id": j.id, "state": j.state, "outcome": j.outcome,
                          "task_id": j.task_id, "request": j.request[:200]}
                         for j in bridge._work.jobs.values()],
            }, event_id=f"{delegation_id}:request")
            async with self._run_lock:
                before = self._task_ids()
                output = await bridge._ask(request, job=job, tools=self.extra_tools(job),
                                           progress=_Steps(self, job))
                queued = self._task_ids() - before
                if len(queued) == 1 and not job.task_id:
                    job.task_id = queued.pop()
            if job.outcome == "cancelled":
                return
            job.result = output
            if job.task_id:
                job.state = "queued"
                bridge._notify_work(job)
                self.journal.append("result.background", {
                    "job_id": job.id, "task_id": job.task_id,
                    "outcome": "queued_background", "result": output})
                await self._deliver(job, output)
                return
            if bridge._call_over or bridge._goodbye_at is not None:
                # Nothing can say it any more and the browser has no after-call surface:
                # the journal keeps the evidence, the job ends as stale.
                job.state, job.outcome = "delivered", "stale"
                bridge._notify_work(job)
                self.journal.append("result.dropped", {
                    "job_id": job.id, "result": output, "reason": "call_ended"})
                return
            job.state = "delivered"
            bridge._notify_work(job)
            await bridge._publish_status()
            self.journal.append("result.completed", {
                "job_id": job.id, "result": output,
                "outcome": "needs_hl_approval" if job.outcome == "approval" else "completed_result",
            })
            await self._deliver(job, output)
        except asyncio.CancelledError:
            if job is not None:
                job.outcome, job.state = "cancelled", "delivered"
            raise
        except Exception as exc:
            logger.warning("Web client delegation failed: {}", type(exc).__name__)
            if job is not None:
                job.outcome, job.state = "failed", "delivered"
            self.journal.append("result.failed", {
                "job_id": job.id if job else "", "delegation_id": delegation_id,
                "error_type": type(exc).__name__})
            if not bridge._call_over:
                await self._send("failure", delegation_id, request=title_of(job.request) if job else "")
        finally:
            if job is not None:
                bridge._notify_work(job)
            bridge._delegations.pop(delegation_id, None)
