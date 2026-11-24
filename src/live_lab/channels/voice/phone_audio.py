"""Call audio for Trace Lab replay: both legs, in five-second WAV segments.

The sideband reflects every frame (`session.input_audio.append` and
`session.output_audio.delta`); the bridge hands them to a `Recorder`, which cuts each
direction into independently playable PCM16 WAV segments and exports each one to
Langfuse as media, referenced by a `caller_audio` / `assistant_audio` event — the
shape Trace Lab replays. HL keeps segments in Postgres first; the lab has no DB, so a
segment lives in memory only until it is exported (a failed export loses it)."""

from __future__ import annotations

import asyncio
import base64
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from loguru import logger

from ... import trace

SEGMENT_SECONDS = 5
MAX_SEGMENTS = 2_900  # > 4 h per direction; longer calls keep going, just unrecorded past that
CONTENT_TYPE = "audio/wav"
Direction = Literal["input", "output"]
# codec -> (WAV format tag, sample rate, bytes per sample)
WAV_CODECS = {"pcmu": (7, 8_000, 1), "pcm16": (1, 24_000, 2)}


@dataclass(frozen=True)
class AudioStorage:
    calls: str
    chunks: str


MEMBER_STORAGE = AudioStorage("phone_live_calls", "phone_audio_chunks")
PUBLIC_STORAGE = AudioStorage("public_phone_calls", "public_phone_audio_chunks")


def wav(samples: bytes, codec: str = "pcm16") -> bytes:
    """Wrap raw mono samples in a WAV container (G.711 mulaw tag 7, or PCM16 tag 1)."""
    tag, rate, width = WAV_CODECS[codec]
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(samples), b"WAVE", b"fmt ", 16, tag, 1,
        rate, rate * width, width, 8 * width, b"data", len(samples),
    )
    return header + samples


@dataclass
class _Leg:
    direction: Direction
    buffer: bytearray = field(default_factory=bytearray)
    started_at_unix_ms: int = 0
    sequence: int = 0


@dataclass
class _Segment:
    direction: Direction
    sequence: int
    started_at_unix_ms: int
    frames: int
    content: bytes


@dataclass
class Recorder:
    root: Any
    call_sid: str
    person_id: str
    trace_id: str | None = None
    parent_span_id: str | None = None
    codec: str = "pcm16"
    storage: AudioStorage = field(default=MEMBER_STORAGE, kw_only=True)
    stored: int = 0
    exported: int = 0
    _pending: list[_Segment] = field(default_factory=list)
    _legs: dict[str, _Leg] = field(default_factory=lambda: {
        "input": _Leg("input"), "output": _Leg("output"),
    })

    def feed(self, direction: Direction, payload: str) -> None:
        """Append one base64 audio frame; cut a segment once five seconds are buffered."""
        try:
            samples = base64.b64decode(payload, validate=True)
        except (ValueError, TypeError):
            return
        leg = self._legs[direction]
        if not leg.buffer:
            leg.started_at_unix_ms = int(time.time() * 1000)
        leg.buffer.extend(samples)
        segment = self._segment_bytes
        while len(leg.buffer) >= segment:
            chunk, rest = bytes(leg.buffer[:segment]), leg.buffer[segment:]
            self._store(leg, chunk)
            leg.buffer = rest
            leg.started_at_unix_ms = int(time.time() * 1000)

    def flush(self) -> None:
        for leg in self._legs.values():
            if leg.buffer:
                self._store(leg, bytes(leg.buffer))
                leg.buffer = bytearray()

    @property
    def _segment_bytes(self) -> int:
        _, rate, width = WAV_CODECS[self.codec]
        return rate * width * SEGMENT_SECONDS

    def _store(self, leg: _Leg, samples: bytes) -> None:
        if leg.sequence >= MAX_SEGMENTS:
            return
        sequence, leg.sequence = leg.sequence, leg.sequence + 1
        self._pending.append(_Segment(
            leg.direction, sequence, leg.started_at_unix_ms,
            len(samples) // WAV_CODECS[self.codec][2], wav(samples, self.codec)))
        self.stored += 1

    async def export_pending(self) -> None:
        """Upload every pending segment to Langfuse and reference it from a trace event."""
        settings = self.root.settings
        if not settings.langfuse_configured or not self.trace_id:
            self._pending.clear()
            return
        while self._pending:
            row = self._pending[0]
            try:
                reference = await asyncio.to_thread(
                    trace.upload_media, settings, trace_id=self.trace_id,
                    content=row.content, content_type=CONTENT_TYPE, field=row.direction,
                )
            except Exception as exc:
                logger.warning("Call audio export failed for {}: {}", self.call_sid, type(exc).__name__)
                return
            with trace.start_observation(
                "caller_audio" if row.direction == "input" else "assistant_audio", as_type="event",
                trace_id=self.trace_id, parent_span_id=self.parent_span_id, input=reference,
                metadata={"call_sid": self.call_sid, "sequence": row.sequence,
                          "started_at_unix_ms": row.started_at_unix_ms,
                          "seconds": round(row.frames / WAV_CODECS[self.codec][1], 2)},
            ):
                pass
            self._pending.pop(0)
            self.exported += 1
