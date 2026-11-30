import io
import json
import wave

import httpx
import pytest
from eval.generate_audio import ELEVENLABS_MODEL, ELEVENLABS_VOICE, generate


def test_elevenlabs_pcm_is_wrapped_as_playable_wav():
    pcm = b"\x00\x00\xff\x7f" * 100

    def respond(request):
        assert request.url.path == f"/v1/text-to-speech/{ELEVENLABS_VOICE}"
        assert request.url.params["output_format"] == "pcm_24000"
        assert request.headers["xi-api-key"] == "test-key"
        assert "authorization" not in request.headers
        assert json.loads(request.content) == {"model_id": ELEVENLABS_MODEL, "text": "Hello"}
        return httpx.Response(200, content=pcm)

    with httpx.Client(transport=httpx.MockTransport(respond), headers={"xi-api-key": "test-key"}) as client:
        result = generate(client, "Hello", "elevenlabs")
    with wave.open(io.BytesIO(result), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 24000)
        assert wav.readframes(wav.getnframes()) == pcm


@pytest.mark.parametrize("content", [b"", b"\x00"])
def test_invalid_elevenlabs_pcm_is_retried_then_rejected(content):
    attempts = []

    def respond(request):
        attempts.append(request)
        return httpx.Response(200, content=content)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="invalid 16-bit PCM"):
            generate(client, "Hello", "elevenlabs")
    assert len(attempts) == 3


def test_openai_wav_is_preserved():
    content = b"RIFF\x00\x00\x00\x00WAVE"

    def respond(request):
        assert request.url == "https://api.openai.com/v1/audio/speech"
        assert json.loads(request.content)["response_format"] == "wav"
        return httpx.Response(200, content=content)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert generate(client, "Hello") == content
