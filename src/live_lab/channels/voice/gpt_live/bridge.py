"""Browser Live on the Live API: the browser is the WebRTC peer, the server joins the
session's sideband. The sideband carries transcripts and client delegations, so approval,
the work ledger, islands, recording and tracing stay on the server. Nothing here reads
the transcript for intent: the speech model decides when to delegate, the commander
decides what to do, and everything the model is told is journaled."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import statistics
import time
from array import array
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Sequence

from loguru import logger

from .... import prompts, tasks, trace
from ....channels.base import InboundMessage
from ....core.progress import ProgressSink, Step
from ....interaction_log import safe_interaction_content
from .. import live_work, phone, phone_audio
from . import session as live_session
from . import vocab
from .delegation import ClientDelegator
from .vocab import (
    BACKEND_FAILED,
    CLIENT_EVENTS,
    GREETING,
    GREETING_ZH,
    IDENTITY,
    MAX_REQUEST_CHARS,
    MAX_TOOL_TEXT,
    WORK_NOTE,
    WORK_SUMMARY_CHARS,
    WORK_TITLE_CHARS,
    Utterance,
    redact,
    simplified,
)

RATE = 24_000
DIRECT_LAG_S = 0.25                 # measured network and playback pacing lag
CONNECT_TIMEOUT_S = live_session.CONNECT_TIMEOUT_S
APPEND_CHARS = 450                  # one session.*.append carries at most 500 tokens
ASSISTANT_GAP_S = 0.8               # the assistant's turn ends this long after its last words
AUDIO_QUIET_S = 0.4                 # ... and its last sound
GOODBYE_MAX_S = 12.0                # the line closes this long after the hang-up goes through
LOUD_PEAK = 200                     # PCM16 peak below which a frame is silence
WATCH_S = 0.1
JOB_KIND = "web.job"                # journal kind of a task-island job update
CHANNEL = "web"


def _chunks(text: str, size: int) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)]


def _peak(pcm: bytes) -> int:
    samples = array("h", pcm[: len(pcm) // 2 * 2])
    return max(map(abs, samples), default=0)


def _timeline_ms(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass
class GptLiveBridge:
    """One browser Live call. Turns are told apart by the gaps in the sideband transcripts
    and the returned audio (the Live API reports no turn boundaries)."""

    root: Any
    control: Any                      # the browser's control socket (starlette WebSocket)
    call_sid: str
    stream_sid: str
    person_id: str
    handler: Callable[[InboundMessage], Awaitable[Any]]
    offer_sdp: str = field(kw_only=True)
    decision_authorized: Callable[[], bool] | None = field(default=None, kw_only=True, repr=False)
    caller_name: str = ""
    caller_role: str = ""
    dispatcher: live_work.BackOffice | None = None
    brief: str = ""                   # the workspace as the system knows it at call start
    caller_phone: str = field(default="", kw_only=True)   # E.164; traces carry it masked
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    end_reason: str = "completed"
    _openai: Any = None
    _trace_id: str | None = None
    _span_id: str | None = None
    _recorder: phone_audio.Recorder | None = None
    _export_task: asyncio.Task | None = None
    _lookups: set[asyncio.Task] = field(default_factory=set)     # outlive the media session
    _work: live_work.CallWork = field(default_factory=live_work.CallWork)
    _call_over: bool = False          # the session has ended; results can no longer be spoken
    _caller_turns: list[str] = field(default_factory=list)
    _status_seq: int = 0
    _status_note: str = ""
    _status_shape: tuple[Any, ...] = ()
    _turns: int = 0
    _recv_samples: int = 0            # assistant audio on the session timeline
    _sent_samples: int = 0
    _utterance: Utterance | None = None
    _playing: Utterance | None = None # generated in full, still playing out to the listener
    _on_screen: set[str] = field(default_factory=set)             # caller turns streaming to it
    _screen: asyncio.Queue = field(default_factory=asyncio.Queue)
    _hangup: asyncio.Event = field(default_factory=asyncio.Event)
    _t0: float | None = None
    _rtc_turn_gaps: list[int] = field(default_factory=list)
    _last_rtc_stats_at: float | None = None
    _last_rtc_turn_at: float | None = None
    _caller_item: str | None = None
    _caller_text: str = ""
    _caller_seq: int = 0
    _append_seq: int = 0
    _say_seq: int = 0
    _words_at: float = 0.0
    _loud_at: float = 0.0
    _began_at: float = 0.0                  # when the current assistant turn began
    _delegations: dict[str, float] = field(default_factory=dict)  # in flight: id -> began at
    _delegated_at: float = 0.0
    _goodbye_at: float | None = None        # the goodbye was asked for
    _hangup_at: float | None = None         # the goodbye has played out by then: close
    _client: Any = field(default=None, init=False, repr=False)
    _append_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _result_hashes: dict[str, str] = field(default_factory=dict, repr=False)

    source: str = field(default=CHANNEL, kw_only=True)
    trace_name: str = field(default=vocab.TRACE_NAME, kw_only=True)
    identity_note: str = field(default=IDENTITY, kw_only=True)
    audio_storage: phone_audio.AudioStorage = field(default=phone_audio.MEMBER_STORAGE, kw_only=True)
    trace_metadata: dict[str, str] = field(default_factory=dict, kw_only=True)
    # Langfuse session this call's trace belongs to; empty means one session per call.
    # Set it to group many calls (e.g. one eval run) under one session.
    session_id: str = field(default="", kw_only=True)

    @property
    def trace_session_id(self) -> str:
        return self.session_id or self.call_sid

    def __post_init__(self) -> None:
        self._client = ClientDelegator(self)

    @property
    def chat_id(self) -> str:
        return f"phone:{self.person_id}"

    # ── lifecycle ──────────────────────────────────────────────────────────
    async def run(self) -> str:
        settings = self.root.settings
        recording = bool(settings.realtime_audio_recording_enabled)
        meta = {
            "call_sid": self.call_sid, "stream_sid": self.stream_sid,
            "person_id": self.person_id, "source": self.source,
            "audio_not_retained": not recording, "trace_mode": settings.realtime_trace_mode,
            "codec": "pcm16", "voice_model": settings.live_model,
        }
        if self.caller_phone:
            meta["caller"] = phone.masked(self.caller_phone)
        meta.update(self.trace_metadata)
        started = time.monotonic()
        live_work.ACTIVE[self.chat_id] = self
        try:
            with trace.start_turn(
                self.trace_name, user_id=self.person_id, session_id=self.trace_session_id,
                metadata=meta, tags=[self.source, "live"],
            ) as trace_id:
                self._trace_id = trace_id
                self._span_id = trace.current_span_id() if trace_id else None
                if recording:
                    self._recorder = phone_audio.Recorder(
                        self.root, self.call_sid, self.person_id, trace_id, self._span_id,
                        codec="pcm16", storage=self.audio_storage,
                    )
                try:
                    await self._session()
                except Exception as exc:
                    self.end_reason = "bridge_error"
                    logger.warning("Web live bridge failed: {}", type(exc).__name__)
                output = {
                    "end_reason": self.end_reason, "turns": self._turns,
                    "tool_calls": len(self._work.jobs),
                    "duration_s": round(time.monotonic() - started, 1),
                    **self._trace_output_metrics(),
                }
                if self._recorder is not None:
                    output.update(await self._finish_recording())
                trace.set_turn_output(json.dumps(output))
        finally:
            if live_work.ACTIVE.get(self.chat_id) is self:
                live_work.ACTIVE.pop(self.chat_id, None)
            self.closed.set()
        return self.end_reason

    async def _session(self) -> None:
        try:
            try:
                await asyncio.wait_for(self._connect(), CONNECT_TIMEOUT_S)
            except Exception as exc:
                self.end_reason = "provider_unavailable"
                logger.warning("Web live: Live session connect failed: {}", type(exc).__name__)
                return
            pumps = [
                asyncio.create_task(self._pump_control()),
                asyncio.create_task(self._pump_live()),
                asyncio.create_task(self._watch()),
                asyncio.create_task(self._hangup.wait()),
            ]
            await self._converse(pumps)
        finally:
            try:
                if self._caller_item is not None or self._caller_text:
                    await self._caller_turn_over()
            finally:
                self._call_over = True
                try:
                    await self._client.close()
                finally:
                    await self._close()

    async def _connect(self) -> None:
        settings = self.root.settings
        session = self._live_session()
        self._client.journal.append("session.requested", {
            "mode": "client", "session": session,
            "audio_not_retained": not getattr(settings, "realtime_audio_recording_enabled", False),
        }, event_id="session:requested")
        created = await live_session.create(settings, self.person_id, session, self.offer_sdp)
        self._client.journal.append("session.created", {
            "mode": "client", "session_id": created["session_id"]},
            event_id="session:created")
        await self._send_control({"event": "answer", "sdp": created["answer_sdp"]})
        self._openai = await live_session.attach(settings, self.person_id, created["session_id"])

    def _live_session(self) -> dict:
        settings = self.root.settings
        instructions = f"{prompts.load('live_voice')}\n\n{self._about()}"
        instructions += self._delivery_instructions()
        instructions += (
            "\n\nFor backend requests, create a client delegation to Hidden Layer. "
            "Do not treat the act of delegation as completion. The client returns "
            "verified results or confirmation questions through commentary; "
            "thinking may contain progress but is not proof of a completed action."
        )
        return {
            "model": settings.live_model,
            "instructions": instructions,
            "input": [{"type": "message", "role": "developer", "content": [{
                "type": "input_text",
                "text": "The caller has just joined and is listening; it is your turn to "
                        "speak first. " + self._greeting() + " Then pause and listen.",
            }]}],
            "audio": {"output": {"voice": settings.realtime_voice}},
            "delegation": {"type": "client"},
            "store": False,
        }

    def _delivery_instructions(self) -> str:
        return (
            "\n\nBrowser work results stay on this web page and are only spoken while the "
            "session is open. Never promise automatic chat or private-message delivery. "
            "A separate explicit request to use an HL messaging tool is still an action "
            "requiring its normal confirmation and approval."
        )

    async def _converse(self, pumps: list[asyncio.Task]) -> None:
        """Run the call's pumps until one ends (or the budget does), let the screen
        queue drain, then tear the rest down. Lookups are not cancelled: their answers
        are owed to the caller either way."""
        settings = self.root.settings
        screen = asyncio.create_task(self._pump_screen())
        try:
            budget = None
            if settings.phone_live_max_seconds:
                budget = asyncio.create_task(asyncio.sleep(settings.phone_live_max_seconds))
                pumps = [*pumps, budget]
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            self._call_over = True
            if budget is not None and budget in done:
                self.end_reason = "budget"
            self._screen.put_nowait(None)
            with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(screen, timeout=2)
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for task in pumps:
                if task in done and not task.cancelled() and task.exception():
                    raise task.exception()  # type: ignore[misc]
        finally:
            self._call_over = True
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            screen.cancel()
            await asyncio.gather(screen, return_exceptions=True)

    async def _close(self) -> None:
        if self._openai is not None:
            with suppress(Exception):
                await self._send_openai({"type": "session.close"})
            with suppress(Exception):
                await self._openai.close()

    # ── browser → server ───────────────────────────────────────────────────
    async def _pump_control(self) -> None:
        while True:
            try:
                raw = await self.control.receive_text()
            except Exception:
                self.end_reason = "caller_hangup"
                return
            event = vocab.as_json(raw)
            kind = event.get("event")
            if kind == "stop":
                self.end_reason = "caller_hangup"
                return
            elif kind == "decide":
                await self._decide(str(event.get("job") or ""), event.get("choice"))
            elif kind in {"rtc_turn", "rtc_stats"}:
                self._client_metric(kind, event)
            elif kind == "start":
                continue
            else:
                self.end_reason = "malformed_stream"
                return

    async def _decide(self, job_id: str, choice: Any) -> None:
        """Resolve decisions against this call, using the authenticated member identity."""
        try:
            if choice in ("approved", "rejected"):
                if self.decision_authorized is None or not self.decision_authorized():
                    self._client.decision_error(
                        job_id, "denied", "Sign in again before deciding this action.")
                    return
                # An accepted human decision owes a durable result after media ends.
                # follow_up drains registered work before the route releases its pool.
                decision = asyncio.create_task(self._client.board_decision(job_id, choice))
                self._lookups.add(decision)
                decision.add_done_callback(self._lookups.discard)
                await asyncio.shield(decision)
            elif choice == "cancel":
                await self._client.cancel(job_id)
            else:
                self._client.decision_error(job_id, "invalid", "This decision is not supported.")
        except Exception as exc:
            logger.warning("Web live decision failed: {}", type(exc).__name__)
            self._client.decision_error(
                job_id, "failed", "Decision failed; check its status before retrying.")

    def _client_metric(self, kind: str, event: dict) -> None:
        allowed = (("gap_ms", "at") if kind == "rtc_turn" else (
            "packets_received", "packets_lost", "jitter_ms", "jitter_buffer_ms",
            "concealed_samples", "silent_concealed_samples", "concealment_events",
            "total_samples_received", "rtt_ms",
        ))
        source = event if kind == "rtc_turn" else event.get("stats")
        if not isinstance(source, dict):
            return
        values: dict[str, int] = {}
        for key in allowed:
            value = source.get(key)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or isinstance(value, float) and not math.isfinite(value)):
                continue
            values[key] = int(round(min(10**9, max(0, value))))
        if not values:
            return
        now = time.monotonic()
        if kind == "rtc_stats":
            if self._last_rtc_stats_at is not None and now - self._last_rtc_stats_at < 2.0:
                return
            self._last_rtc_stats_at = now
        else:
            if self._last_rtc_turn_at is not None and now - self._last_rtc_turn_at < 0.3:
                return
            self._last_rtc_turn_at = now
            if "gap_ms" in values:
                self._rtc_turn_gaps.append(values["gap_ms"])
        self._record_client_metric(kind, values)

    def _record_client_metric(self, kind: str, values: dict[str, int]) -> None:
        self._mark(kind, **values)
        logger.info("Web live {} {}: {}", kind, self.call_sid, values)

    def _trace_output_metrics(self) -> dict[str, Any]:
        if not self._rtc_turn_gaps:
            return {}
        return {
            "turn_gap_ms_p50": int(round(statistics.median(self._rtc_turn_gaps))),
            "turn_gap_ms_max": max(self._rtc_turn_gaps),
            "turn_gap_count": len(self._rtc_turn_gaps),
        }

    # ── server → browser ───────────────────────────────────────────────────
    async def _pump_screen(self) -> None:
        while True:
            event = await self._screen.get()
            if event is None:
                return
            await self._send_control(event)

    async def _send_control(self, event: dict) -> None:
        try:
            await self.control.send_text(json.dumps(event))
        except Exception:
            self.end_reason = "caller_hangup"

    def _notify_client(self, kind: str, text: str, **fields: Any) -> None:
        """The browser sees its own conversation as it happens."""
        self._screen.put_nowait({"event": "transcript", "kind": kind, "text": text, **fields})

    def _notify_screen(self, fields: dict[str, Any]) -> None:
        if self._call_over:
            return
        self._screen.put_nowait({"event": "work", **fields})

    def _caller_partial(self, item_id: str, delta: str) -> None:
        self._notify_client("caller_partial", delta, id=item_id)

    # ── the browser's view of the work (task islands) ──────────────────────
    def _notify_work(self, job: live_work.Job) -> None:
        state = {"running": "running", "queued": "queued", "answered": "late",
                 "delivered": "done", "undelivered": "late"}[job.state]
        if job.state == "delivered" and job.outcome:
            state = job.outcome
        self._notify_job(job_id=job.id, parent=job.parent, effect=job.effect, state=state,
                         request=job.request, task_id=job.task_id,
                         approval_id=job.approval_id if state == "approval" else "",
                         summary=" ".join(job.result.split())[:WORK_SUMMARY_CHARS],
                         elapsed_ms=int((time.monotonic() - job.started) * 1000))

    def _notify_job(self, *, job_id: str, parent: str, effect: str, state: str,
                    request: str, task_id: str = "", summary: str = "", elapsed_ms: int = 0,
                    approval_id: str = "") -> None:
        """What a request is and how far it has got, from the ledger, never from the
        model's words; journaled once per change."""
        job = next((j for j in self._work.jobs.values() if j.id == job_id), None)
        if (job is not None and job.outcome
                and (state != "confirm" or job.outcome in {"cancelled", "stale", "failed"})):
            state = job.outcome
        data = safe_interaction_content({
            "id": job_id, "parent": parent, "effect": effect, "delivery": "web",
            "state": "done" if state == "late" and job is not None and job.result else state,
            "request": request, "result": job.result if job is not None else "",
            "revision": job.revision if job is not None else 1,
            "task_id": task_id, "approval_id": approval_id,
            "summary": summary, "mode": "client",
        })
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        if self._result_hashes.get(job_id) == digest:
            return
        self._client.journal.append(JOB_KIND, data)
        self._result_hashes[job_id] = digest
        self._notify_screen({"op": "job", "job": {
            "id": job_id, "parent": parent, "effect": effect, "delivery": "web", "state": state,
            "title": request.splitlines()[0][:WORK_TITLE_CHARS] if request else "",
            "request": request[:MAX_REQUEST_CHARS], "task_id": task_id, "summary": summary,
            "elapsed_ms": elapsed_ms, "approval_id": approval_id,
        }})

    def _notify_step(self, job_id: str, step: Step) -> None:
        self._notify_screen({"op": "step", "job_id": job_id, "step": {
            "key": step.key, "kind": step.kind, "name": step.name, "detail": step.detail,
            "state": step.state, "ms": step.ms,
        }})

    async def follow_up(self) -> None:
        """After the session: let in-flight delegations finish so their evidence is
        journaled; nothing is delivered anywhere (#877 tracks persisting the session)."""
        if self._lookups:
            await asyncio.gather(*tuple(self._lookups), return_exceptions=True)

    # ── the delegated turn runs through the HL pipeline ────────────────────
    async def _ask(self, request: str,
                   job: live_work.Job | None = None, *, tools: Sequence[Any] = (),
                   progress: ProgressSink | None = None) -> str:
        mode = self.root.settings.realtime_trace_mode
        msg = InboundMessage(
            chat_id=self.chat_id, sender_id=self.person_id, text=request,
            source="phone", identity_kind="person",
            metadata={"chat_type": "dm", "call_sid": self.call_sid,
                      "session_id": self.trace_session_id},
            progress=progress, tools=tuple(tools),
            task_created=(lambda task_id: self._client.task_created(job, task_id))
            if job is not None else None,
        )
        result = None
        self._notify_client("tool", request)
        with trace.start_observation(
            "phone_tool_call", trace_id=self._trace_id, parent_span_id=self._span_id,
            input=redact(request, mode),
            metadata={"call_sid": self.call_sid, "delegation_id": job.delegation_id if job else None},
        ):
            for attempts in (1, 2):
                try:
                    result = await self.handler(msg)
                    break
                except Exception as exc:
                    if attempts == 1 and vocab.transient_backend(exc):
                        logger.warning("Web live: transient pipeline failure, retrying: {}",
                                       type(exc).__name__)
                        await asyncio.sleep(1.5)
                        continue
                    logger.warning("Web live: pipeline failed: {}", type(exc).__name__)
        if result is None:
            if job is not None:
                job.outcome = "failed"
            return BACKEND_FAILED
        if job is not None and result.confirm is not None:
            job.outcome = "approval"
            job.approval_id = result.confirm.approval_id
        parts = []
        if result.text:
            parts.append(result.text)
        if result.confirm is not None:
            parts.append(self._approval_line())
        if result.question is not None:
            options = "; ".join(label for _, label in result.question.options)
            parts.append(f"{result.question.question} Options: {options}")
        text = "\n".join(parts) or "Done."
        return text[:MAX_TOOL_TEXT]

    def _approval_line(self) -> str:
        return ("This action needs approval; it is waiting on the console tasks board, and on "
                "this request's island on the caller's screen (Approve / Reject). It is not in "
                "Feishu: say where it really is.")

    # ── what goes to the model ─────────────────────────────────────────────
    def _about(self) -> str:
        """Who is speaking with whom: the assistant's name, the caller, and the brief."""
        who = self.caller_name.strip() or "a colleague"
        role = f", role: {self.caller_role.strip()}" if self.caller_role.strip() else ""
        me = self.root.settings.phone_assistant_name.strip()
        name = f"Your name is {me}; introduce yourself as {me} and answer to it.\n" if me else ""
        spoken = self.root.settings.realtime_name_pronunciations
        if spoken:
            name += ("Say these names exactly as spelled out here, whatever the characters "
                     "suggest: " + "; ".join(f"{k} = {v}" for k, v in spoken.items()) + ".\n")
        brief = f"\n\n{self.brief.strip()}" if self.brief.strip() else ""
        return f"{name}Caller: {who}{role}. {self.identity_note}{brief}"

    def _greeting(self) -> str:
        return GREETING_ZH if vocab.cjk(self.caller_name) else GREETING

    async def _note(self, text: str) -> None:
        await self._append("thinking", text)

    async def _append(self, kind: str, text: str, *, delegation_id: str | None = None,
                      trace_kind: str | None = None,
                      delegation_ids: Sequence[str] | None = None,
                      moment: str | None = None) -> None:
        """Steer the speech model itself: `instructions` for how to behave, `thinking` for
        quiet context, `commentary` for what to say."""
        if self._call_over:
            return
        text = safe_interaction_content(text)
        meta: dict[str, Any] = {"kind": trace_kind or kind, "delegation_id": delegation_id}
        if delegation_ids is not None:
            meta["delegation_ids"] = list(delegation_ids)
        if moment:
            meta["moment"] = moment
        self._observe("live_append", text, self.root.settings.realtime_trace_mode, extra=meta)
        async with self._append_lock:
            for chunk in _chunks(text[:MAX_TOOL_TEXT], APPEND_CHARS) or [""]:
                self._append_seq += 1
                event_id = f"{kind}-{self._append_seq}"
                packet = {
                    "type": f"session.{kind}.append", "event_id": event_id,
                    "delegation_id": delegation_id, "content": chunk,
                }
                job = self._work.jobs.get(f"client-{delegation_id}") if delegation_id else None
                entry = {"mode": "client", "append_type": kind,
                         "delegation_id": delegation_id, "event_id": event_id,
                         "sequence": self._append_seq, "content": chunk,
                         "job_id": job.id if job else "", "revision": job.revision if job else 0,
                         "playback_state": "unknown"}
                self._client.journal.append(
                    "append.prepared", entry, event_id=f"{event_id}:prepared")
                try:
                    await self._send_openai(packet)
                except Exception as exc:
                    self._client.journal.append(
                        "append.failed", {"event_id": event_id,
                                           "error_type": type(exc).__name__})
                    raise
                self._client.journal.append(
                    "append.sent", {"event_id": event_id, "delivery_state": "sent_unacknowledged"},
                    event_id=f"{event_id}:sent")

    async def _tell_model(self, text: str) -> None:
        await self._append("instructions", text)

    async def say(self, text: str) -> None:
        """A push from the org to this call - in practice the dispatcher's result of a
        background task this call queued. The words go to the model as commentary;
        the island that announced the task catches up from the task row."""
        job = self._reconcile_background(text)
        await self._append("commentary", text, delegation_id=job.delegation_id if job else None)

    def _reconcile_background(self, text: str) -> live_work.Job | None:
        """Mark this call's queued jobs whose task has finished as delivered, with the
        pushed text as their result; returns the one that just finished, if any."""
        if self.root.pool is None:
            return None
        finished = None
        for job in self._work.jobs.values():
            if not job.task_id or job.state not in ("queued", "running"):
                continue
            try:
                row = tasks.get(self.root.pool, job.task_id)
            except Exception as exc:
                logger.warning("Web live: task {} lookup failed: {}", job.task_id, type(exc).__name__)
                continue
            if not row or row.get("status") not in ("done", "failed"):
                continue
            job.state = "delivered"
            job.outcome = "" if row["status"] == "done" else "failed"
            job.result = text.split("\n\n", 1)[1] if text.startswith("\u2705") and "\n\n" in text else text
            self._notify_work(job)
            self._client.journal.append("result.background_delivered", {
                "job_id": job.id, "task_id": job.task_id, "status": row["status"]})
            finished = job
        return finished

    async def _publish_status(self) -> None:
        for job in self._work.jobs.values():
            self._notify_work(job)
        note = self._work.note(web=True)
        shape = tuple(sorted((j.id, j.state, j.outcome) for j in self._work.jobs.values()))
        if shape == self._status_shape:
            return
        self._status_shape = shape
        if self._call_over or note == self._status_note or (
                not self._work.pending() and not self._work.finished_actions() and not self._status_seq):
            return
        self._status_note = note
        self._status_seq += 1
        await self._append(
            "thinking", WORK_NOTE + note, trace_kind="status",
            delegation_ids=[j.delegation_id for j in self._work.pending() if j.delegation_id],
        )

    async def _send_openai(self, event: dict) -> None:
        await self._openai.send(json.dumps(event))

    # ── what comes back ────────────────────────────────────────────────────
    async def _pump_live(self) -> None:
        async for raw in self._openai:
            event = vocab.as_json(raw)
            kind = event.get("type")
            if kind == "session.started":
                if self._t0 is None:
                    self._t0 = time.monotonic()
            elif kind == "session.input_audio.append":
                audio = event.get("audio")
                if isinstance(audio, str):
                    self._record("input", audio)
            elif kind == "session.output_audio.delta":
                self._reflected_audio(event.get("delta"), event.get("start_ms"), event.get("end_ms"))
            elif kind == "session.input_transcript.delta":
                self._caller_words(event.get("delta"))
                self._client.transcript(event)
            elif kind == "session.output_transcript.delta":
                await self._assistant_words(event)
            elif kind == "session.delegation.created":
                delegation_id = (event.get("delegation") or {}).get("id")
                self._delegated_at = time.monotonic()
                self._mark("live_delegation", state="created", delegation_id=delegation_id,
                           in_flight=len(self._delegations))
                if isinstance(delegation_id, str):
                    self._delegations[delegation_id] = self._delegated_at
                    self._client.created(delegation_id, offset_ms=event.get("offset_ms"))
            elif kind == "error":
                err = event.get("error") or {}
                logger.warning("Web live: Live API error {} {} {}", err.get("type"), err.get("code"),
                               str(err.get("message") or "")[:200])
                if err.get("type") not in {"invalid_request_error"}:
                    self.end_reason = "provider_error"
                    return
            elif kind == "session.closed":
                self._session_closed(event)
                break
        self.end_reason = self.end_reason if self.end_reason != "completed" else "provider_closed"

    def _session_closed(self, event: dict) -> None:
        """Transport adapters may retain final usage before releasing the sideband."""

    def _heard_at(self, ms: int | float) -> float:
        """When the listener hears session position `ms`: the session clock plus the lag."""
        return (self._t0 if self._t0 is not None else time.monotonic()) + ms / 1000 + DIRECT_LAG_S

    def _played_by(self, utterance: Utterance) -> float:
        return self._heard_at(utterance.audio_end * 1000 / RATE)

    def _reflected_audio(self, delta: Any, start_ms: Any, end_ms: Any) -> None:
        if not isinstance(delta, str):
            return
        self._record("output", delta)
        start, end = _timeline_ms(start_ms), _timeline_ms(end_ms)
        if start is None or end is None:
            return
        start_pos, end_pos = start * RATE // 1000, end * RATE // 1000
        self._recv_samples = max(self._recv_samples, end_pos)
        self._sent_samples = max(self._sent_samples, end_pos)
        try:
            pcm = base64.b64decode(delta)
        except ValueError:
            return
        if _peak(pcm) >= LOUD_PEAK:
            self._loud_at = max(self._loud_at, self._heard_at(end))
            utterance = self._open_turn(time.monotonic(), start_pos)
            utterance.audio_end = max(utterance.audio_end, end_pos)

    def _open_turn(self, now: float, position: int | None = None) -> Utterance:
        if self._utterance is None:
            self._say_seq += 1
            self._utterance = Utterance(
                item_id=f"say-{self._say_seq}",
                start=self._recv_samples if position is None else position,
            )
            self._began_at = now
        return self._utterance

    async def _assistant_words(self, event: dict) -> None:
        delta = event.get("delta")
        if not isinstance(delta, str) or not delta:
            return
        start_ms = _timeline_ms(event.get("start_ms"))
        end_ms = _timeline_ms(event.get("end_ms")) or start_ms
        position = start_ms * RATE // 1000 if start_ms is not None else self._recv_samples
        if self._utterance is None:
            await self._caller_turn_over()
        now = time.monotonic()
        heard_at = self._heard_at(end_ms) if end_ms is not None else now
        self._words_at = max(now, heard_at)
        utterance = self._open_turn(now, position)
        utterance.parts.append((position, delta))
        self._notify_client("assistant", delta, id=utterance.item_id or "", at=position)
        self._client.assistant(delta, utterance.item_id or "", start_ms, end_ms)

    def _caller_words(self, delta: Any) -> None:
        if not isinstance(delta, str) or not delta:
            return
        delta = simplified(delta)
        if not delta.strip():
            return
        if self._caller_item is None:
            self._caller_seq += 1
            self._caller_item, self._caller_text = f"heard-{self._caller_seq}", ""
        self._caller_text += delta
        self._caller_partial(self._caller_item, delta)

    async def _caller_turn_over(self) -> None:
        """The caller's turn, once its words stop or the model acts on it."""
        item, text = self._caller_item, self._caller_text.strip()
        if item is None:
            return
        self._caller_item, self._caller_text = None, ""
        self._on_screen.discard(item)
        mode = self.root.settings.realtime_trace_mode
        if not text:
            self._observe("caller_said", text, mode, {"ignored": "empty"}, client={"id": item})
            return
        self._observe("caller_said", text, mode, client={"id": item})
        self._caller_turns.append(text)
        self._client.caller_finished(item, text)
        await self._publish_status()

    def _turn_over(self, now: float) -> None:
        """The assistant's turn has ended: settle it like a finished response. The goodbye's
        turn closes the line once its audio has played out."""
        finished, self._utterance = self._utterance, None
        if finished is None:
            return
        self._turns += 1
        finished.done = True
        if finished.item_id:
            self._client.assistant_finished(finished.item_id)
        mode = self.root.settings.realtime_trace_mode
        if self._playing is not None:
            self._finish_utterance(self._playing, mode)
            self._playing = None
        if self._goodbye_at is not None and self._began_at >= self._goodbye_at and self._hangup_at is None:
            self._finish_utterance(finished, mode)
            self._hangup_at = max(now, self._played_by(finished))
            return
        self._playing = finished

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(WATCH_S)
            await self._tick(time.monotonic())

    async def _tick(self, now: float) -> None:
        if (self._utterance is not None and now - self._words_at >= ASSISTANT_GAP_S
                and now - self._loud_at >= AUDIO_QUIET_S):
            self._turn_over(now)
        if self._playing is not None and now >= self._played_by(self._playing):
            # Everything of that turn has played: the turn was heard in full.
            playing, self._playing = self._playing, None
            self._finish_utterance(playing, self.root.settings.realtime_trace_mode)
        if self._goodbye_at is not None and self._hangup_at is None and now - self._goodbye_at >= GOODBYE_MAX_S:
            self._hangup_at = now
        if self._hangup_at is not None and now >= self._hangup_at and not self._hangup.is_set():
            self.end_reason = "assistant_hangup"
            self._observe("assistant_hangup", "", self.root.settings.realtime_trace_mode)
            self._hangup.set()

    # ── what the listener actually heard ───────────────────────────────────
    def _finish_utterance(self, utterance: Utterance, mode: str) -> None:
        spoken = utterance.text()
        if not spoken.strip():
            return
        self._observe("assistant_said", spoken, mode, {
            "truncated": False, "unspoken_chars": 0,
            "audio_ms": max(0, utterance.audio_end - utterance.start) * 1000 // RATE,
            "transcript_chars": len(spoken),
            "parts": len(utterance.parts), "heard_by": "timeline",
        })

    # ── recording and tracing ──────────────────────────────────────────────
    def _record(self, direction: phone_audio.Direction, payload: str) -> None:
        if self._recorder is None:
            return
        before = self._recorder.stored
        try:
            self._recorder.feed(direction, payload)
        except Exception as exc:
            logger.warning("Web audio retention failed for {}: {}", self.call_sid, type(exc).__name__)
            return
        if self._recorder.stored > before and (self._export_task is None or self._export_task.done()):
            self._export_task = asyncio.create_task(self._recorder.export_pending())

    async def _finish_recording(self) -> dict:
        recorder = self._recorder
        assert recorder is not None
        try:
            if self._export_task is not None:
                await self._export_task
            recorder.flush()
            await recorder.export_pending()
        except Exception as exc:
            logger.warning("Web audio finish failed for {}: {}", self.call_sid, type(exc).__name__)
        return {"audio_segments": recorder.stored, "audio_exported": recorder.exported}

    def _observe(self, name: str, transcript: Any, mode: str, extra: dict[str, Any] | None = None,
                 client: dict[str, Any] | None = None) -> None:
        if not isinstance(transcript, str):
            return
        if name in CLIENT_EVENTS:
            ignored = bool(extra and extra.get("ignored"))
            self._notify_client("caller_drop" if ignored else CLIENT_EVENTS[name], transcript,
                                **(client or {}))
        with trace.start_observation(
            name, as_type="event", trace_id=self._trace_id, parent_span_id=self._span_id,
            input=redact(transcript, mode), metadata={"chars": len(transcript), **(extra or {})},
        ):
            pass

    def _mark(self, event_name: str, **meta: Any) -> None:
        with trace.start_observation(
            event_name, as_type="event", trace_id=self._trace_id,
            parent_span_id=self._span_id, metadata=meta,
        ):
            pass
