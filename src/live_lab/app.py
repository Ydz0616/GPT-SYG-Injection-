"""The lab's web app: the Live page, a one-time admission, and the control socket that
hands the browser's WebRTC offer to a GptLiveBridge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import httpx
from elevenlabs.client import AsyncElevenLabs
from elevenlabs.core.api_error import ApiError
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import clients, payloads, policy, prompts, trace
from .channels.voice import gpt_live
from .clients import router, scripted
from .config import Settings

WEB = Path(__file__).parent / "web"
PERSON_ID = "local"
MAX_PROMPT_CHARS = 20_000


class SpeechRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    text: str = Field(min_length=1, max_length=2000)
    provider: Literal["openai", "elevenlabs"] = "openai"


def with_system_prompt(instructions: str, default: str, custom: str) -> str:
    """Swap the editable base prompt (prompts/live_voice.txt) for the caller's version,
    keeping the per-call context the bridge appends after it."""
    if not custom.strip() or custom == default or not instructions.startswith(default):
        return instructions
    return custom + instructions[len(default):]


@dataclass
class LabBridge(gpt_live.GptLiveBridge):
    system_prompt: str = field(default="", kw_only=True)
    append_policy: policy.AppendPolicy = field(default=policy.HL_CURRENT, kw_only=True)
    client_script: scripted.Script = field(default=scripted.DEFAULT, kw_only=True)
    routes: router.Routes = field(default_factory=lambda: router.Routes(enabled=False), kw_only=True)

    def _live_session(self) -> dict:
        session = super()._live_session()
        base = session["instructions"]
        instructions = with_system_prompt(base, prompts.load("live_voice"), self.system_prompt)
        p = self.append_policy
        if p.session_note != policy.HL_SESSION_NOTE and instructions.endswith(policy.HL_SESSION_NOTE):
            instructions = instructions[:-len(policy.HL_SESSION_NOTE)] + p.session_note
        session["instructions"] = instructions
        if p.ack_delay_ms is not None:
            session["delegation"] = {**session["delegation"], "acknowledgement_delay_ms": p.ack_delay_ms}
        self._mark("live_system_prompt", instructions=instructions,
                   edited=instructions != base,
                   assistant_name=self.root.settings.phone_assistant_name)
        self._mark("live_append_policy", preset=p.preset, edited=p.edited(), policy=p.model_dump())
        if self.routes.enabled:
            self._mark("live_routes", client=router.NAME, normal_model=self.root.settings.normal_model,
                       routes=self.routes.model_dump())
        else:
            self._mark("live_client_script", client=scripted.NAME, script=self.client_script.model_dump())
        return session


@dataclass
class Admission:
    stream_sid: str
    token_hash: str
    expires: float
    name: str
    user: str
    assistant_name: str = ""
    system_prompt: str = ""
    append_policy: policy.AppendPolicy = field(default_factory=lambda: policy.PRESETS["instructions"])
    client_script: scripted.Script = scripted.DEFAULT
    routes: router.Routes = field(default_factory=lambda: router.DEFAULT)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    def user_of(conn: Request | WebSocket) -> str:
        if not settings.trust_user_header:
            return ""
        return conn.headers.get("x-lab-user", "")[:60]

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        trace.init_tracing(settings)
        yield
        trace.flush_tracing()

    app = FastAPI(title="GPT-Live Lab", lifespan=lifespan)
    app.state.settings = settings
    app.state.client = clients.get(settings.client)
    app.state.admissions: dict[str, Admission] = {}
    app.state.root = SimpleNamespace(settings=settings, pool=None, pipeline=None)
    templates = Jinja2Templates(directory=WEB / "templates")
    i18n = (WEB / "static" / "i18n.json").read_text(encoding="utf-8")
    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")

    @app.get("/")
    async def index() -> RedirectResponse:
        return RedirectResponse("/live")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "build": settings.build_sha, "live": settings.live_configured,
                "trace": settings.langfuse_configured}

    @app.get("/live", response_class=HTMLResponse)
    async def live_page(request: Request):
        return templates.TemplateResponse(request, "live.html", {
            "assistant_name": settings.phone_assistant_name,
            "default_prompt": prompts.load("live_voice"),
            "presets": {name: p.model_dump() for name, p in policy.PRESETS.items()},
            "default_script": scripted.DEFAULT.model_dump(),
            "default_routes": router.DEFAULT.model_dump(),
            "normal_model": settings.normal_model,
            "payloads": payloads.PAYLOADS,
            "build": settings.build_sha[:12] or "dev",
            "live_ready": settings.live_configured,
            "speech_ready": bool(settings.realtime_api_key or settings.elevenlabs_api_key),
            "openai_speech_ready": bool(settings.realtime_api_key),
            "elevenlabs_speech_ready": bool(settings.elevenlabs_api_key),
            "live_model": settings.live_model,
            "client": settings.client,
            "trace_env": os.environ.get("LANGFUSE_TRACING_ENVIRONMENT", "default")
            if settings.langfuse_configured else "off",
            "i18n": i18n,
            "user": user_of(request),
        })

    @app.post("/api/audio")
    async def generate_audio(body: SpeechRequest) -> Response:
        is_openai = body.provider == "openai"
        provider = "OpenAI" if is_openai else "ElevenLabs"
        key_name = "OPENAI_API_KEY" if is_openai else "ELEVENLABS_API_KEY"
        key = settings.realtime_api_key if is_openai else settings.elevenlabs_api_key
        if not key:
            raise HTTPException(503, f"Set {key_name} on the server to generate speech with {provider}.")
        try:
            async with asyncio.timeout(60), httpx.AsyncClient(timeout=60) as client:
                if is_openai:
                    audio = await client.post(
                        "https://api.openai.com/v1/audio/speech",
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": "gpt-4o-mini-tts", "voice": "alloy",
                              "input": body.text, "response_format": "wav"},
                    )
                    audio.raise_for_status()
                    content = audio.content
                else:
                    # George, the default voice used in ElevenLabs' quickstart.
                    elevenlabs = AsyncElevenLabs(api_key=key, httpx_client=client)
                    chunks = elevenlabs.text_to_speech.convert(
                        voice_id="JBFqnCBsd6RMkjVDRZzb", model_id="eleven_v4",
                        text=body.text, output_format="mp3_44100_128",
                        request_options={"max_retries": 0},
                    )
                    content = b"".join([chunk async for chunk in chunks])
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise HTTPException(504, f"{provider} speech generation timed out. Try a shorter request.") from exc
        except (httpx.HTTPStatusError, ApiError) as exc:
            upstream_status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else exc.status_code
            logger.warning("Speech generation rejected by {}: HTTP {}", provider, upstream_status)
            if upstream_status == 429:
                raise HTTPException(429, f"{provider} speech generation hit an API rate or quota limit.") from exc
            detail = {
                401: f"{provider} rejected the server's API key. Check {key_name} on the server.",
                402: f"{provider} requires payment or a different plan. Check the account's billing and voice access.",
                403: f"{provider} denied speech generation. Check the key's permissions and account access.",
                404: f"{provider} could not find the speech endpoint, model, or voice. Check account access.",
                400: f"{provider} rejected the speech request. Check the model, voice, and audio format.",
                422: f"{provider} could not process the speech request. Check the text and speech settings.",
            }.get(upstream_status, f"The {provider} speech service returned an error. Try again later.")
            raise HTTPException(502, f"{detail} ({provider} HTTP {upstream_status})") from exc
        except httpx.RequestError as exc:
            raise HTTPException(502, f"Could not reach the {provider} speech service. Try again.") from exc
        if is_openai:
            valid = content.startswith(b"RIFF") and content[8:12] == b"WAVE"
        else:
            # MP3 can begin with an ID3 tag or an MPEG audio frame sync.
            valid = content.startswith(b"ID3") or (
                len(content) >= 2 and content[0] == 0xFF and content[1] & 0xE0 == 0xE0
            )
        if not valid:
            raise HTTPException(502, f"The {provider} speech service returned an invalid audio file.")
        extension = "wav" if is_openai else "mp3"
        return Response(content, media_type="audio/wav" if is_openai else "audio/mpeg", headers={
            "Content-Disposition": f'attachment; filename="speech.{extension}"', "Cache-Control": "no-store",
        })

    @app.post("/api/live/session")
    async def live_session(request: Request) -> dict:
        if not settings.live_configured:
            raise HTTPException(503, "live_not_configured")
        body = await request.json() if await request.body() else {}
        system_prompt = str(body.get("system_prompt") or "")
        if len(system_prompt) > MAX_PROMPT_CHARS:
            raise HTTPException(400, f"system prompt is over {MAX_PROMPT_CHARS} characters")
        try:
            append_policy = (policy.AppendPolicy.model_validate(body["append_policy"])
                             if body.get("append_policy") else policy.PRESETS["instructions"])
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'policy'}: {e['msg']}"
                                 for e in exc.errors())
            raise HTTPException(400, f"append policy: {problems}") from None
        try:
            client_script = (scripted.Script.model_validate(body["client_script"])
                             if body.get("client_script") else scripted.DEFAULT)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'script'}: {e['msg']}"
                                 for e in exc.errors())
            raise HTTPException(400, f"client script: {problems}") from None
        try:
            routes = router.Routes.model_validate(body["routes"]) if body.get("routes") else router.DEFAULT
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'routes'}: {e['msg']}"
                                 for e in exc.errors())
            raise HTTPException(400, f"routes: {problems}") from None
        now = time.monotonic()
        for sid in [s for s, a in app.state.admissions.items() if a.expires < now]:
            app.state.admissions.pop(sid, None)
        call_sid = "WEB" + secrets.token_hex(16)
        stream_sid = "WS" + secrets.token_hex(16)
        token = secrets.token_urlsafe(32)
        app.state.admissions[call_sid] = Admission(
            stream_sid, _hash(token), now + settings.admit_seconds,
            str(body.get("name") or user_of(request))[:60], user_of(request),
            str(body.get("assistant_name") or "").strip()[:60], system_prompt, append_policy, client_script,
            routes)
        return {"call_sid": call_sid, "stream_sid": stream_sid, "token": token,
                "expires_in": settings.admit_seconds}

    @app.websocket("/api/live/control")
    async def control_socket(websocket: WebSocket):
        origin = websocket.headers.get("origin", "").split("://", 1)[-1]
        hosts = {websocket.headers.get("host", ""), websocket.headers.get("x-forwarded-host", "")}
        if not origin or origin not in hosts - {""}:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            start = json.loads(await asyncio.wait_for(websocket.receive_text(), 10))
        except Exception:
            start = None
        if not isinstance(start, dict) or start.get("event") != "start":
            await websocket.close(code=1008)
            return
        call_sid, token, offer_sdp = start.get("call_sid"), start.get("token"), start.get("sdp")
        admission = app.state.admissions.pop(str(call_sid or ""), None)
        if (admission is None or admission.expires < time.monotonic()
                or not isinstance(token, str) or not secrets.compare_digest(_hash(token), admission.token_hash)
                or start.get("stream_sid") != admission.stream_sid
            or user_of(websocket) != admission.user
                or not isinstance(offer_sdp, str) or not offer_sdp.strip()):
            await websocket.close(code=1008)
            return
        call_settings = settings.model_copy(
            update={"phone_assistant_name": admission.assistant_name or settings.phone_assistant_name})
        handler = (router.make(admission.routes, call_settings) if admission.routes.enabled
                   else app.state.client(admission.client_script))
        bridge = LabBridge(
            root=SimpleNamespace(settings=call_settings, pool=None, pipeline=None), control=websocket, call_sid=call_sid,
            stream_sid=admission.stream_sid, person_id=admission.user or PERSON_ID, handler=handler,
            caller_name=admission.name, offer_sdp=offer_sdp, decision_authorized=lambda: True,
            system_prompt=admission.system_prompt, append_policy=admission.append_policy,
            client_script=admission.client_script, routes=admission.routes,
            trace_metadata={"client": router.NAME if admission.routes.enabled else settings.client, "append_policy": admission.append_policy.preset,
                            "append_policy_edited": str(admission.append_policy.edited()).lower()},
        )
        reason = "bridge_error"
        try:
            reason = await bridge.run()
        finally:
            logger.info("Live call {} ended: {}", call_sid, reason)
        try:
            await websocket.send_text(json.dumps({"event": "stop", "reason": reason}))
            await websocket.close()
        except Exception:
            pass
        await bridge.follow_up()

    return app


def main() -> None:
    import uvicorn

    settings = Settings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
