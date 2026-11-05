"""LLM tracing via Langfuse.

Single responsibility: wire the OpenAI Agents SDK's spans into Langfuse so every
commander run is captured — for debugging now and as the GEPA dataset source
later. If Langfuse keys are absent, tracing is disabled (with a clear log), so the
loop still runs locally. If keys are present but setup fails, we raise — never
silently swallow a misconfigured tracer.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Literal, TypeVar

import httpx
from loguru import logger

from .config import Settings

_T = TypeVar("_T")

# Held so short-lived processes (e.g. `hl simulate`) can force-flush spans on exit.
_client = None


def export_langfuse_env(settings: Settings) -> None:
    """Set the LANGFUSE_* env vars from settings — the one place the SDK's key/host wiring
    lives, shared by init_tracing and the billing metering client so they can't drift."""
    os.environ["LANGFUSE_PUBLIC_KEY"] = settings.langfuse_public_key
    os.environ["LANGFUSE_SECRET_KEY"] = settings.langfuse_secret_key
    os.environ["LANGFUSE_HOST"] = settings.langfuse_host
    # The git SHA baked into the image (HL_BUILD_SHA) is Langfuse's `release`: the SDK
    # reads it once at client init into the OTel resource, so every trace records the
    # commit that produced it. Local dev has no SHA — leave release unset, not "dev".
    if settings.build_sha:
        os.environ["LANGFUSE_RELEASE"] = settings.build_sha


def init_tracing(settings: Settings) -> bool:
    """Enable Agents-SDK -> Langfuse tracing. Returns True if enabled."""
    global _client
    if not settings.langfuse_configured:
        logger.warning("Langfuse not configured (LIVE_LAB_LANGFUSE_*); LLM tracing disabled")
        return False

    export_langfuse_env(settings)
    # The environment axis separates tenants in one shared Langfuse project. It is the
    # authoritative source and the deploy (hl-ops render, per org) must inject it.
    # Langfuse reads it once at client init and bakes it into the OTel resource, which
    # stamps EVERY span. Missing → all spans silently collapse to "default" and tenants
    # merge — so surface it loudly rather than let that recur unnoticed.
    if not os.environ.get("LANGFUSE_TRACING_ENVIRONMENT"):
        logger.warning(
            "LANGFUSE_TRACING_ENVIRONMENT is unset — traces will land in Langfuse's "
            "'default' environment and tenants will NOT be separated. The deploy must "
            "inject it per org."
        )

    # Raise OTel's 128-attribute-per-span cap before the TracerProvider is built, or
    # long commander turns evict model/cost FIFO (see docker-compose.yml). setdefault
    # keeps compose's value in prod while covering non-container runs (simulate/CI/scripts).
    # Must be OTEL_ATTRIBUTE_COUNT_LIMIT — the SPAN_ variant is a no-op in otel-sdk 1.43.
    os.environ.setdefault("OTEL_ATTRIBUTE_COUNT_LIMIT", "100000")

    from langfuse import get_client
    from openinference.instrumentation.openai_agents import OpenAIAgentsInstrumentor

    OpenAIAgentsInstrumentor().instrument()

    client = get_client()
    if not client.auth_check():
        raise RuntimeError(
            "Langfuse auth_check failed — verify LIVE_LAB_LANGFUSE_PUBLIC_KEY / "
            "LIVE_LAB_LANGFUSE_SECRET_KEY / LIVE_LAB_LANGFUSE_HOST"
        )
    _client = client
    logger.info("Langfuse tracing enabled (host={})", settings.langfuse_host)
    return True


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def current_span_id() -> str | None:
    """The active OTel span id (16-hex, Langfuse's parent_span_id format), or None
    outside any span. Capture it inside a turn span to parent off-path work."""
    from opentelemetry import trace as otel_trace

    ctx = otel_trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None
    return format(ctx.span_id, "016x")


def flush_tracing() -> None:
    """Force-flush buffered spans. Call before a short-lived process exits, or
    traces batched by the OTel exporter may never be sent."""
    if _client is not None:
        _client.flush()
        logger.debug("Langfuse spans flushed")


def upload_media(
    settings: Settings, *, trace_id: str, content: bytes,
    content_type: str, field: Literal["input", "output"],
) -> str:
    """Register media with Langfuse, upload it, acknowledge, and return its reference token."""
    checksum = base64.b64encode(hashlib.sha256(content).digest()).decode("ascii")
    base = f"{settings.langfuse_host.rstrip('/')}/api/public/media"
    auth = (settings.langfuse_public_key, settings.langfuse_secret_key)
    response = httpx.post(
        base, auth=auth, timeout=10,
        json={"traceId": trace_id, "contentType": content_type, "field": field,
              "contentLength": len(content), "sha256Hash": checksum},
    )
    response.raise_for_status()
    payload = response.json()
    media_id = payload.get("mediaId")
    if not isinstance(media_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", media_id):
        raise ValueError("Langfuse returned an invalid media ID")
    upload_url = payload.get("uploadUrl")
    if upload_url is not None:
        if not isinstance(upload_url, str) or not upload_url.startswith(("https://", "http://")):
            raise ValueError("Langfuse returned an invalid media upload URL")
        headers = {"Content-Type": content_type}
        host = httpx.URL(upload_url).host
        if host != "storage.googleapis.com" and not host.endswith(".storage.googleapis.com"):
            headers.update({"x-amz-checksum-sha256": checksum, "x-ms-blob-type": "BlockBlob"})
        uploaded = httpx.put(upload_url, content=content, timeout=15, headers=headers)
        acknowledged = httpx.patch(
            f"{base}/{media_id}", auth=auth, timeout=10,
            json={"uploadedAt": datetime.now(timezone.utc).isoformat(),
                  "uploadHttpStatus": uploaded.status_code,
                  "uploadHttpError": None if uploaded.is_success else f"HTTP {uploaded.status_code}"},
        )
        acknowledged.raise_for_status()
        uploaded.raise_for_status()
    return f"@@@langfuseMedia:type={content_type}|id={media_id}|source=bytes@@@"


@contextmanager
def start_observation(
    name: str,
    *,
    as_type: Any = "span",
    trace_id: str | None = None,
    parent_span_id: str | None = None,
    input: Any = None,
    metadata: dict | None = None,
    model: str | None = None,
    model_parameters: dict | None = None,
) -> Iterator[Any | None]:
    """Open an observation, optionally on an existing trace.

    trace_id + parent_span_id (the turn root, captured via current_span_id while it
    was active) attach off-path work as an OTel REMOTE parent context — never via
    langfuse's trace_context=, which stamps AS_ROOT on the span and lets a late
    mem0.write RENAME the whole trace (live 2026-07-18). The observation inherits
    the tenant environment from the OTel resource.
    """
    if _client is None:
        yield None
        return
    if trace_id and parent_span_id:
        from opentelemetry import context as otel_context
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            TraceFlags,
            set_span_in_context,
        )

        parent = SpanContext(
            trace_id=int(trace_id, 16), span_id=int(parent_span_id, 16),
            is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
        token = otel_context.attach(set_span_in_context(NonRecordingSpan(parent)))
        try:
            with _client.start_as_current_observation(
                name=name, as_type=as_type, input=input, metadata=metadata,
                model=model, model_parameters=model_parameters,
            ) as observation:
                yield observation
        finally:
            otel_context.detach(token)
        return
    trace_context = {"trace_id": trace_id} if trace_id else None
    with _client.start_as_current_observation(
        name=name,
        as_type=as_type,
        trace_context=trace_context,
        input=input,
        metadata=metadata,
        model=model,
        model_parameters=model_parameters,
    ) as observation:
        yield observation


def _trace_attr_cm(user_id, session_id, metadata, tags):
    """Tag the trace with identity (propagated to child spans → Langfuse Users/Sessions).

    Guarded against Langfuse API churn (4.7→4.12 dropped update_current_trace for
    propagate_attributes): on any mismatch, log and no-op rather than crash the turn."""
    if not (user_id or session_id or metadata or tags):
        return nullcontext()
    try:
        import langfuse

        propagate = getattr(langfuse, "propagate_attributes", None)
        if propagate is None:
            logger.warning("langfuse.propagate_attributes missing; trace left untagged")
            return nullcontext()
        return propagate(
            user_id=user_id, session_id=session_id, metadata=metadata, tags=tags
        )
    except Exception as exc:
        logger.warning("langfuse trace-tagging unavailable ({}); continuing untagged", exc)
        return nullcontext()


@contextmanager
def start_turn(
    name: str,
    input_text: str | None = None,
    *,
    user_id: str | None = None,
    session_id: str | None = None,
    metadata: dict | None = None,
    tags: list[str] | None = None,
) -> Iterator[str | None]:
    """Open a Langfuse span so the agent's auto-instrumented spans nest under it,
    and yield the trace id (or None when tracing is disabled). The trace id is the
    handle we later attach a confirmation score to. input_text lands on the turn span
    itself; Langfuse derives the trace-level input/output from the root observation,
    so the human's message shows in both the trace list and the span detail.

    user_id / session_id / metadata / tags are propagated at the trace level so every nested
    generation inherits them — what populates Langfuse's Users and Sessions views."""
    if _client is None:
        yield None
        return
    # Must wrap the observation so the span + its child spans inherit the identity.
    with _trace_attr_cm(user_id, session_id, metadata, tags):
        with _client.start_as_current_observation(name=name, as_type="span", input=input_text):
            yield _client.get_current_trace_id()


def set_turn_output(output_text: str) -> None:
    """Record the turn span's output (call inside the start_turn block)."""
    if _client is None:
        return
    _client.update_current_span(output=output_text)


def record_score(
    trace_id: str | None,
    positive: bool,
    *,
    name: str = "user_confirmation",
    comment: str | None = None,
) -> bool:
    """Attach a boolean confirmation score to a trace. Returns True if recorded.

    This is the GEPA training signal — a human confirming (or rejecting) the
    commander's action on a given run.
    """
    if _client is None:
        logger.warning("record_score called but tracing is disabled")
        return False
    if not trace_id:
        return False
    _client.create_score(
        name=name,
        value=1.0 if positive else 0.0,
        data_type="BOOLEAN",
        trace_id=trace_id,
        comment=comment,
    )
    _client.flush()
    return True


def pool_state(pool: Any) -> dict[str, int]:
    """The app pool's occupancy and its cumulative checkout queueing, for timing spans."""
    get_stats = getattr(pool, "get_stats", None)
    if get_stats is None:
        return {}
    stats = get_stats()
    return {key: int(stats.get(key, 0)) for key in (
        "pool_size", "pool_available", "requests_waiting", "requests_queued",
        "requests_wait_ms",
    )}


def _pool_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {
        "pool_size": after.get("pool_size", 0),
        "pool_available_at_start": before.get("pool_available", 0),
        "requests_waiting_at_start": before.get("requests_waiting", 0),
        "requests_waiting_at_end": after.get("requests_waiting", 0),
        "checkouts_queued": after.get("requests_queued", 0) - before.get("requests_queued", 0),
        "checkout_wait_ms": after.get("requests_wait_ms", 0) - before.get("requests_wait_ms", 0),
    }


@contextmanager
def timed(name: str, pool: Any = None, **metadata: Any) -> Iterator[dict[str, Any]]:
    """A child span of the current observation for one step of turn preparation.

    The yielded dict lands in the span's metadata when the step ends; with `pool`, the
    span also records the process-wide checkout queueing that happened meanwhile
    (psycopg_pool counters), which separates a slow query from a wait for a connection."""
    before = pool_state(pool)
    started = time.monotonic()
    extra: dict[str, Any] = dict(metadata)
    with start_observation(name, metadata=extra) as observation:
        try:
            yield extra
        finally:
            extra["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            if before:
                extra.update(_pool_delta(before, pool_state(pool)))
            if observation is not None:
                observation.update(metadata=extra)


async def in_thread(
    timing: dict[str, Any], fn: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    """asyncio.to_thread, recording into `timing` how long the call queued for a worker
    (executor_wait_ms), ran (thread_ms), and waited for the event loop to resume the
    caller afterwards (resume_lag_ms: time the loop spent busy elsewhere)."""
    submitted = time.monotonic()
    marks: dict[str, float] = {}

    def run() -> _T:
        marks["start"] = time.monotonic()
        try:
            return fn(*args, **kwargs)
        finally:
            marks["end"] = time.monotonic()

    try:
        return await asyncio.to_thread(run)
    finally:
        resumed = time.monotonic()
        if "start" in marks:
            timing["executor_wait_ms"] = round((marks["start"] - submitted) * 1000)
        if "end" in marks:
            timing["thread_ms"] = round((marks["end"] - marks["start"]) * 1000)
            timing["resume_lag_ms"] = round((resumed - marks["end"]) * 1000)
