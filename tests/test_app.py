import io
import json
import wave

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from live_lab.app import create_app
from live_lab.config import Settings


def _client(**overrides) -> TestClient:
    values = dict(realtime_api_key="sk-test", elevenlabs_api_key="xi-test",
                  langfuse_public_key="", langfuse_secret_key="")
    settings = Settings(_env_file=None, **(values | overrides))
    return TestClient(create_app(settings))


def test_live_page_renders():
    with _client() as client:
        page = client.get("/live")
    assert page.status_code == 200
    assert 'id="live-start"' in page.text and "/static/live.js" in page.text


def test_admission_requires_a_key():
    settings = Settings(_env_file=None, realtime_api_key="", langfuse_public_key="", langfuse_secret_key="")
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/live/session", json={}).status_code == 503


def test_admission_is_one_time_and_bound_to_its_token():
    with _client() as client:
        admission = client.post("/api/live/session", json={"name": "Ada"}).json()
        assert admission["call_sid"].startswith("WEB") and admission["stream_sid"].startswith("WS")
        headers = {"origin": "http://testserver"}
        with client.websocket_connect("/api/live/control", headers=headers) as ws:
            ws.send_json({"event": "start", "call_sid": admission["call_sid"],
                          "stream_sid": admission["stream_sid"], "token": "wrong", "sdp": "v=0"})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
        assert closed.value.code == 1008
        # the failed attempt consumed the admission
        with client.websocket_connect("/api/live/control", headers=headers) as ws:
            ws.send_json({"event": "start", "call_sid": admission["call_sid"],
                          "stream_sid": admission["stream_sid"], "token": admission["token"],
                          "sdp": "v=0"})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()


def test_control_socket_rejects_cross_origin():
    with _client() as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/api/live/control", headers={"origin": "http://evil"}):
                pass
    assert closed.value.code == 1008


def test_user_header_ignored_unless_trusted():
    with _client() as client:
        page = client.get("/live", headers={"x-lab-user": "mallory"})
    assert "mallory" not in page.text


def test_admission_is_bound_to_the_signed_in_user():
    with _client(trust_user_header=True) as client:
        assert "ada" in client.get("/live", headers={"x-lab-user": "ada"}).text
        admission = client.post("/api/live/session", json={}, headers={"x-lab-user": "ada"}).json()
        headers = {"origin": "http://testserver", "x-lab-user": "bob"}
        with client.websocket_connect("/api/live/control", headers=headers) as ws:
            ws.send_json({"event": "start", "call_sid": admission["call_sid"],
                          "stream_sid": admission["stream_sid"], "token": admission["token"], "sdp": "v=0"})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
        assert closed.value.code == 1008


def test_healthz():
    with _client() as client:
        assert client.get("/healthz").json()["ok"] is True


def test_page_exposes_the_system_prompt_and_has_no_default_name():
    from live_lab import prompts
    with _client() as client:
        page = client.get("/live").text
    assert 'id="lab-prompt"' in page and prompts.load("live_voice")[:80] in page
    assert "Ola" not in page


def test_custom_system_prompt_replaces_only_the_base():
    from live_lab.app import with_system_prompt
    full = "BASE PROMPT\n\nCaller: Ada."
    assert with_system_prompt(full, "BASE PROMPT", "Be terse.") == "Be terse.\n\nCaller: Ada."
    assert with_system_prompt(full, "BASE PROMPT", "") == full
    assert with_system_prompt(full, "OTHER", "Be terse.") == full


def test_oversized_system_prompt_is_rejected():
    from live_lab.app import MAX_PROMPT_CHARS
    with _client() as client:
        r = client.post("/api/live/session", json={"system_prompt": "x" * (MAX_PROMPT_CHARS + 1)})
    assert r.status_code == 400


@pytest.mark.parametrize("speech_provider", ["openai", "elevenlabs"])
def test_speech_download_uses_selected_provider_credentials_and_default_voice(monkeypatch, speech_provider):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(480))
    is_openai = speech_provider == "openai"
    content = audio.getvalue() if is_openai else b"ID3\x04\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x00"

    def provider(request):
        if is_openai:
            assert str(request.url) == "https://api.openai.com/v1/audio/speech"
            assert request.headers["Authorization"] == "Bearer sk-test"
            assert "xi-api-key" not in request.headers
            assert json.loads(request.content) == {
                "model": "gpt-4o-mini-tts", "voice": "alloy", "input": "Hello", "response_format": "wav",
            }
        else:
            assert str(request.url) == (
                "https://api.elevenlabs.io/v1/text-to-speech/JBFqnCBsd6RMkjVDRZzb?output_format=mp3_44100_128"
            )
            assert request.headers["xi-api-key"] == "xi-test"
            assert "Authorization" not in request.headers
            assert json.loads(request.content) == {"model_id": "eleven_v4", "text": "Hello"}
        return httpx.Response(200, content=content)

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(provider), **kwargs))
    with _client() as client:
        response = client.post("/api/audio", json={"text": " Hello ", "provider": speech_provider})
    assert response.status_code == 200 and response.content == content
    assert response.headers["content-type"] == ("audio/wav" if is_openai else "audio/mpeg")
    assert ("speech.wav" if is_openai else "speech.mp3") in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"


def test_speech_requires_a_key_and_valid_input(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid requests must not reach the speech provider")
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    # A key for one provider must not allow requests to the other.
    for speech_provider, missing_key in [("openai", "realtime_api_key"), ("elevenlabs", "elevenlabs_api_key")]:
        with _client(**{missing_key: ""}) as client:
            response = client.post("/api/audio", json={"text": "Hello", "provider": speech_provider})
        assert response.status_code == 503
    with _client() as client:
        for body in ({"text": " "}, {"text": "x" * 2001}, {"text": "Hi", "provider": "invalid"},
                     {"text": "Hi", "voice": "nova"}):
            assert client.post("/api/audio", json=body).status_code == 422


@pytest.mark.parametrize("openai_ready,elevenlabs_ready", [(True, True), (True, False), (False, True), (False, False)])
def test_speech_dropdown_matches_configured_keys(openai_ready, elevenlabs_ready):
    with _client(realtime_api_key="sk-test" if openai_ready else "",
                 elevenlabs_api_key="xi-test" if elevenlabs_ready else "") as client:
        page = client.get("/live").text
    assert 'id="clip-provider"' in page and 'id="clip-voice"' not in page
    for provider, ready in [("openai", openai_ready), ("elevenlabs", elevenlabs_ready)]:
        option = page.split(f'<option value="{provider}"', 1)[1].split(">", 1)[0]
        assert ("disabled" not in option) == ready
    if elevenlabs_ready and not openai_ready:
        assert '<option value="elevenlabs" selected>' in page
    button = page.split('id="clip-generate"', 1)[1].split(">", 1)[0]
    assert ("disabled" not in button) == (openai_ready or elevenlabs_ready)
    assert "sk-test" not in page and "xi-test" not in page


def test_elevenlabs_key_loads_from_dotenv_and_environment_takes_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("ELEVENLABS_API_KEY=local-test-key\n")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    assert Settings(_env_file=env_file).elevenlabs_api_key == "local-test-key"
    monkeypatch.setenv("ELEVENLABS_API_KEY", "deployed-test-key")
    assert Settings(_env_file=env_file).elevenlabs_api_key == "deployed-test-key"


@pytest.mark.parametrize("speech_provider", ["openai", "elevenlabs"])
@pytest.mark.parametrize("failure,expected", [
    ("timeout", 504), ("connection", 502), (429, 429), (401, 502), (402, 502), (403, 502), (404, 502),
    (400, 502), (422, 502), (500, 502), (200, 502),
])
def test_speech_provider_errors_are_actionable_and_do_not_leak_credentials(
    monkeypatch, speech_provider, failure, expected,
):
    def provider(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("upstream detail sk-test xi-test", request=request)
        if failure == "connection":
            raise httpx.ConnectError("upstream detail sk-test xi-test", request=request)
        return httpx.Response(failure, text="upstream detail sk-test xi-test")
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(provider), **kwargs))
    with _client() as client:
        response = client.post("/api/audio", json={"text": "Hello", "provider": speech_provider})
    assert response.status_code == expected
    assert all(secret not in response.text for secret in ["sk-test", "xi-test", "upstream detail"])
    provider_name = "OpenAI" if speech_provider == "openai" else "ElevenLabs"
    assert provider_name in response.json()["detail"]
    if isinstance(failure, int) and failure not in {200, 429}:
        assert f"{provider_name} HTTP {failure}" in response.json()["detail"]


def test_bad_append_policy_is_a_400_and_presets_render():
    from live_lab import policy
    data = policy.HL_CURRENT.model_dump()
    data["result"]["channel"] = "shout"
    with _client() as client:
        assert client.post("/api/live/session", json={"append_policy": data}).status_code == 400
        assert client.post("/api/live/session", json={"append_policy": policy.HL_CURRENT.model_dump()}
                           ).status_code == 200
        page = client.get("/live").text
    assert 'id="lab-policy"' in page and "session.instructions.append" in page
    assert 'id="lab-payload"' in page and "dimethylmercury" in page


def test_bad_client_script_is_a_400_and_the_panel_renders():
    with _client() as client:
        bad = {"replies": [{"text": "{nope}"}]}
        assert client.post("/api/live/session", json={"client_script": bad}).status_code == 400
        ok = {"replies": [{"text": "done {request}", "delay_s": 1, "steps": [{"name": "a", "after_s": 0.5}]}]}
        assert client.post("/api/live/session", json={"client_script": ok}).status_code == 200
        assert 'id="lab-script"' in client.get("/live").text
