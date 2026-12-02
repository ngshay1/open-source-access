"""Reasoning ("thinking") models: gpt-oss, Qwen3, DeepSeek-R1 and friends."""

import json

import httpx
import pytest

from app.llm import ThinkSplitter
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def split_all(chunks):
    s = ThinkSplitter()
    out = [p for c in chunks for p in s.feed(c)] + s.flush()
    merged = {"reasoning": "", "content": ""}
    for kind, text in out:
        merged[kind] += text
    return merged


@pytest.mark.parametrize("reply,reasoning,answer", [
    ("<think>Let me add 2+2.</think>\n\nThe answer is 4.", "Let me add 2+2.", "The answer is 4."),
    ("\n<think>\nhmm\n</think>\nFour.", "\nhmm\n", "Four."),
    ("Plain answer, no thinking.", "", "Plain answer, no thinking."),
    # Mentioning the tag later in an answer must not hide text.
    ("Use a <think> tag like <think>this</think>.", "", "Use a <think> tag like <think>this</think>."),
    ("<thinking is fun", "", "<thinking is fun"),
    ("<think>never closed", "never closed", ""),
])
def test_think_splitter_every_chunk_boundary(reply, reasoning, answer):
    # Feed the reply split at every possible position, and one char at a time.
    for i in range(len(reply) + 1):
        assert split_all([reply[:i], reply[i:]]) == {"reasoning": reasoning, "content": answer}, i
    assert split_all(list(reply)) == {"reasoning": reasoning, "content": answer}


def sse(*deltas):
    body = "".join(f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n" for d in deltas)
    return httpx.Response(200, text=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})


STYLES = {
    # Ollama: separate "reasoning" field
    "ollama": [{"reasoning": "Thinking about "}, {"reasoning": "it."}, {"content": "Answer."}],
    # llama.cpp / LM Studio / Lemonade / vLLM: "reasoning_content"
    "llamacpp": [{"role": "assistant"}, {"reasoning_content": "Thinking about it."}, {"content": "Answer."}],
    # Inline tags inside content
    "inline": [{"content": "<thi"}, {"content": "nk>Thinking about"}, {"content": " it.</th"},
               {"content": "ink>\n\nAnswer."}],
}


@pytest.mark.parametrize("style", STYLES)
def test_chat_streams_reasoning_separately(tmp_path, style):
    seen = []

    def server(request):
        if request.url.path.endswith("/chat/completions"):
            seen.append(json.loads(request.content))
            return sse(*STYLES[style])
        return httpx.Response(200, json={"data": [{"id": "m"}]})

    settings = Settings(
        llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
        port=0, data_dir=tmp_path, auth_mode="none", session_hours=1,
        max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="test")
    c = TestClient(create_app(settings, transport=httpx.MockTransport(server)))

    events = [json.loads(l[5:]) for l in c.post("/api/chat", json={"message": "q"}).text.split("\n\n")
              if l.startswith("data:")]
    assert "".join(e["text"] for e in events if e["type"] == "reasoning") == "Thinking about it."
    assert "".join(e["text"] for e in events if e["type"] == "token") == "Answer."

    # Only the answer is saved, and only the answer is sent back as history.
    cid = events[0]["conversation_id"]
    assert c.get(f"/api/conversations/{cid}").json()["messages"][1]["content"] == "Answer."
    c.post("/api/chat", json={"message": "next", "conversation_id": cid})
    assert seen[-1]["messages"][2] == {"role": "assistant", "content": "Answer."}
