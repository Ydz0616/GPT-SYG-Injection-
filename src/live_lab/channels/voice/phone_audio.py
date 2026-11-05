"""Audio recording is not part of the lab yet; the bridge only needs these names.
Leave LIVE_LAB_REALTIME_AUDIO_RECORDING_ENABLED off."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Direction = Literal["input", "output"]


@dataclass(frozen=True)
class AudioStorage:
    calls: str
    chunks: str


MEMBER_STORAGE = AudioStorage("phone_live_calls", "phone_audio_chunks")
PUBLIC_STORAGE = AudioStorage("public_phone_calls", "public_phone_audio_chunks")


class Recorder:
    def __init__(self, *args, **kwargs) -> None:
        raise NotImplementedError("audio recording is not supported in the lab yet")
