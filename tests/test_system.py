"""Admin System panel: /api/admin/system and /api/admin/system/check."""

import dataclasses
import json

import httpx
from fastapi.testclient import TestClient

from app import wizard
from app.config import Settings
from app.main import create_app


def fake_server(request):
    p = request.url.path
    if p.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "qwen3:30b"}, {"id": "nomic-embed-text"}]})
    if p.endswith("/embeddings"):
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5] * 8}]})
    body = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': f'w{i} '}}]})}\n\n" for i in range(5))
    return httpx.Response(200, text=body + "data: [DONE]\n\n")


def free_port():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def client(tmp_path, monkeypatch, **overrides):
    large = wizard.load_profiles()["large"].app
    s = Settings(
        llm_base_url="http://localhost:11434/v1", llm_api_key="", default_model=large["DEFAULT_MODEL"],
        host="0.0.0.0", port=free_port(), data_dir=tmp_path, auth_mode="local", session_hours=1,
        max_concurrent_generations=int(large["MAX_CONCURRENT_GENERATIONS"]),
        queue_timeout_seconds=float(large["QUEUE_TIMEOUT_SECONDS"]), system_prompt="t",
        embed_model=large["EMBED_MODEL"], rag_top_k=int(large["RAG_TOP_K"]),
        chunk_size=int(large["CHUNK_SIZE"]), chunk_overlap=int(large["CHUNK_OVERLAP"]),
        max_upload_mb=int(large["MAX_UPLOAD_MB"]), context_tokens=int(large["CONTEXT_TOKENS"]),
        hardware_profile="")
    s = dataclasses.replace(s, **overrides)
    monkeypatch.setattr(wizard, "detect_hardware", lambda: wizard.Hardware(
        "AMD RYZEN AI MAX+ 395 w/ Radeon 8060S", 128 * wizard.GB, None, True))
    c = TestClient(create_app(s, transport=httpx.MockTransport(fake_server)))
    c.post("/api/auth/setup", json={"username": "boss", "password": "password123"})
    return c


def test_system_info(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    info = c.get("/api/admin/system").json()
    assert info["profile"]["name"] == "large"          # recognised from the settings
    assert info["recommended"]["name"] == "ai-workstation-300"
    assert info["runtime"] == {"key": "ollama", "label": "Ollama", "url": "http://localhost:11434/v1"}
    assert info["access"]["key"] == "network"
    assert info["hardware"]["ram_gb"] == 128 and info["hardware"]["unified_memory"] is True
    assert "python -m app.cli setup" in info["how_to_change"]


def test_custom_settings_are_reported(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch, rag_top_k=11)
    info = c.get("/api/admin/system").json()
    assert info["profile"] is None and info["profile_customized"] is True


def test_checks_and_speed_test(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    res = c.post("/api/admin/system/check", json={}).json()
    titles = [x["title"] for x in res["checks"]]
    assert not res["failed"], res
    assert "Chat model qwen3:30b is installed" in titles
    assert not any(t.startswith("Test generation") for t in titles)
    res = c.post("/api/admin/system/check", json={"speed_test": True}).json()
    assert any(x["title"].startswith("Test generation") and "tokens/s" in x["detail"] for x in res["checks"])


def test_admin_only(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    c.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
    other = TestClient(c.app)
    assert other.get("/api/admin/system").status_code == 401
    other.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"})
    assert other.get("/api/admin/system").status_code == 403
    assert other.post("/api/admin/system/check", json={}).status_code == 403
