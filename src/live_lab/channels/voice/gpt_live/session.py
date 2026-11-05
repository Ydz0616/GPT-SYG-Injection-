"""The Live API session: created for the browser's WebRTC offer, then joined by the
server on its sideband (``/attach``), which carries transcripts, delegations and the
three ``session.*.append`` events."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets
from loguru import logger

from ....models import live as _live

CONNECT_TIMEOUT_S = 10.0
MAX_MESSAGE_BYTES = 2**22


def attach_url(sessions_url: str, session_id: str) -> str:
    parts = urlsplit(sessions_url)
    return urlunsplit(("wss", parts.netloc, f"{parts.path.rstrip('/')}/{session_id}/attach", "", ""))


def headers(settings: Any, person_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.realtime_api_key}",
            _live.SAFETY_HEADER: hashlib.sha256(person_id.encode()).hexdigest()}


async def create(settings: Any, person_id: str, session: dict, offer_sdp: str) -> dict[str, str]:
    """POST the session for the browser's offer. Returns the session id and the SDP
    answer the browser completes its peer connection with."""
    async with httpx.AsyncClient(timeout=CONNECT_TIMEOUT_S) as client:
        response = await client.post(settings.live_url, headers=headers(settings, person_id), json={
            "session": session,
            "transport": {"type": "webrtc", "sdp": offer_sdp},
        })
    if response.status_code >= 300:
        err = (_error(response.text).get("error") or {})
        logger.warning("Web live: Live API refused the session: {} {} {}", response.status_code,
                       err.get("code"), str(err.get("message") or "")[:200])
        raise ConnectionError("live session refused")
    body = response.json()
    return {"session_id": str(body["session"]["id"]), "answer_sdp": str(body["transport"]["sdp"])}


async def attach(settings: Any, person_id: str, session_id: str) -> Any:
    """The server's sideband connection to the session."""
    return await websockets.connect(
        attach_url(settings.live_url, session_id),
        additional_headers=headers(settings, person_id), max_size=MAX_MESSAGE_BYTES)


async def call_action(settings: Any, person_id: str, session_id: str, action: str,
                      body: dict | None = None) -> None:
    """Control an authenticated SIP session; empty success bodies are not JSON."""
    async with httpx.AsyncClient(timeout=CONNECT_TIMEOUT_S) as client:
        url = f"{settings.live_url.rstrip('/')}/{session_id}/{action}"
        if body is None:
            response = await client.post(url, headers=headers(settings, person_id))
        else:
            response = await client.post(url, headers=headers(settings, person_id), json=body)
    if response.status_code >= 300:
        logger.warning("Phone SIP: {} refused (HTTP {})", action, response.status_code)
        raise ConnectionError(f"live call {action} refused")


def _error(text: str) -> dict:
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}
