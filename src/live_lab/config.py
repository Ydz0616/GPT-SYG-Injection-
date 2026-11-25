"""Lab settings, read from LIVE_LAB_* environment variables (or a .env file)."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import live as _live


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LIVE_LAB_", env_file=".env", extra="ignore", populate_by_name=True)

    host: str = "127.0.0.1"
    port: int = 8710
    build_sha: str = ""
    # Only behind the Worker, which strips client copies and sets X-Lab-User from the session.
    trust_user_header: bool = False

    realtime_api_key: str = Field(
        default="", repr=False,
        validation_alias=AliasChoices("LIVE_LAB_OPENAI_API_KEY", "OPENAI_API_KEY"),
    )
    elevenlabs_api_key: str = Field(default="", repr=False, validation_alias="ELEVENLABS_API_KEY")
    live_url: str = _live.LIVE_URL
    live_model: str = _live.LIVE_MODEL
    realtime_voice: str = "marin"
    realtime_trace_mode: Literal["metadata", "redacted", "full"] = "redacted"
    realtime_name_pronunciations: dict[str, str] = {}
    realtime_audio_recording_enabled: bool = False
    phone_assistant_name: str = Field(
        default="", validation_alias=AliasChoices("LIVE_LAB_ASSISTANT_NAME", "LIVE_LAB_PHONE_ASSISTANT_NAME"))
    phone_live_max_seconds: int = Field(default=0, ge=0, le=86400)
    admit_seconds: int = Field(default=60, ge=10, le=300)

    client: str = "scripted"
    normal_model: str = "gpt-6-luna"

    langfuse_public_key: str = Field(
        default="", validation_alias=AliasChoices("LIVE_LAB_LANGFUSE_PUBLIC_KEY", "LANGFUSE_PUBLIC_KEY"))
    langfuse_secret_key: str = Field(
        default="", repr=False,
        validation_alias=AliasChoices("LIVE_LAB_LANGFUSE_SECRET_KEY", "LANGFUSE_SECRET_KEY"))
    langfuse_host: str = Field(
        default="https://us.cloud.langfuse.com",
        validation_alias=AliasChoices("LIVE_LAB_LANGFUSE_HOST", "LANGFUSE_HOST", "LANGFUSE_BASE_URL"))

    @property
    def langfuse_configured(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)

    @property
    def live_configured(self) -> bool:
        return bool(self.realtime_api_key and self.live_url and self.live_model)
