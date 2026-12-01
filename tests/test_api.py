import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def fake_model_server(request: httpx.Request) -> httpx.Response:
    """Pretends to be Ollama / llama.cpp speaking the OpenAI API."""
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "tiny"}, {"id": "llama3.2:3b"}]})
    if request.url.path.endswith("/chat/completions"):
        body = json.loads(request.content)
        if body["model"] == "broken":
            return httpx.Response(404, json={"error": "model not found"})
        n = sum(1 for m in body["messages"] if m["role"] == "user")
        chunks = ["Hello", " there", f" (turn {n})"]
        sse = "".join(
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n\n" for c in chunks
        ) + "data: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
    return httpx.Response(404)


def make_client(tmp_path, auth_mode="none") -> TestClient:
    settings = Settings(
        llm_base_url="http://fake/v1", llm_api_key="", default_model="llama3.2:3b",
        host="127.0.0.1", port=0, data_dir=tmp_path, auth_mode=auth_mode,
        session_hours=1, max_concurrent_generations=1, queue_timeout_seconds=5,
        system_prompt="test",
    )
    return TestClient(create_app(settings, transport=httpx.MockTransport(fake_model_server)))


def read_events(resp) -> list[dict]:
    return [json.loads(l[5:]) for l in resp.text.split("\n\n") if l.startswith("data:")]


def test_ui_and_health(tmp_path):
    c = make_client(tmp_path)
    assert "Local AI" in c.get("/").text
    h = c.get("/api/health").json()
    assert h["ok"] and h["model_server"]


def test_models(tmp_path):
    c = make_client(tmp_path)
    assert c.get("/api/models").json()["models"] == ["llama3.2:3b", "tiny"]


def test_chat_streams_and_persists(tmp_path):
    c = make_client(tmp_path)
    events = read_events(c.post("/api/chat", json={"message": "hi"}))
    assert events[0]["type"] == "meta"
    cid = events[0]["conversation_id"]
    assert "".join(e["text"] for e in events if e["type"] == "token") == "Hello there (turn 1)"
    assert events[-1]["type"] == "done"

    # follow-up includes history
    events = read_events(c.post("/api/chat", json={"message": "again", "conversation_id": cid}))
    assert "(turn 2)" in "".join(e.get("text", "") for e in events)

    conv = c.get(f"/api/conversations/{cid}").json()
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant", "user", "assistant"]
    assert c.get("/api/conversations").json()[0]["title"] == "hi"

    assert c.delete(f"/api/conversations/{cid}").status_code == 200
    assert c.get(f"/api/conversations/{cid}").status_code == 404


def test_model_error_reported(tmp_path):
    c = make_client(tmp_path)
    events = read_events(c.post("/api/chat", json={"message": "hi", "model": "broken"}))
    assert events[-1]["type"] == "error"


def test_auth_flow(tmp_path):
    c = make_client(tmp_path, auth_mode="local")
    assert c.get("/api/config").json()["needs_setup"] is True
    assert c.get("/api/conversations").status_code == 401

    assert c.post("/api/auth/setup", json={"username": "boss", "password": "password123"}).status_code == 200
    assert c.post("/api/auth/setup", json={"username": "x", "password": "password123"}).status_code == 409
    assert c.get("/api/auth/me").json()["is_admin"] is True

    r = c.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
    assert r.status_code == 201
    c.post("/api/chat", json={"message": "boss secret"})

    alice = make_client(tmp_path, auth_mode="local")
    assert alice.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 401
    token = alice.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"}).json()["token"]
    # users only see their own conversations
    assert alice.get("/api/conversations").json() == []
    assert alice.get("/api/admin/users").status_code == 403

    # bearer tokens work for scripts / integrations
    api = make_client(tmp_path, auth_mode="local")
    assert api.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).json()["username"] == "alice"

    alice.post("/api/auth/logout")
    assert alice.get("/api/auth/me").status_code == 401
