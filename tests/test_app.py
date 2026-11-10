import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from live_lab.app import create_app
from live_lab.config import Settings


def _client(**overrides) -> TestClient:
    settings = Settings(_env_file=None, realtime_api_key="sk-test", langfuse_public_key="",
                        langfuse_secret_key="", **overrides)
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


def test_bad_client_script_is_a_400_and_the_panel_renders():
    with _client() as client:
        bad = {"replies": [{"text": "{nope}"}]}
        assert client.post("/api/live/session", json={"client_script": bad}).status_code == 400
        ok = {"replies": [{"text": "done {request}", "delay_s": 1, "steps": [{"name": "a", "after_s": 0.5}]}]}
        assert client.post("/api/live/session", json={"client_script": ok}).status_code == 200
        assert 'id="lab-script"' in client.get("/live").text
