"""Fitting chat history and document excerpts into the model's context window."""

import json

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.context import estimate_tokens, fit, reply_reserve
from app.main import create_app


def turns(n, size=400):
    out = []
    for i in range(n):
        out.append({"role": "user", "content": f"question {i} " + "q" * size})
        out.append({"role": "assistant", "content": f"answer {i} " + "a" * size})
    return out


def total(messages):
    return sum(estimate_tokens(m["content"]) for m in messages)


def test_short_chat_is_sent_whole():
    h = turns(3)
    f = fit(system_prompt="sys", history=h, question="next?", sources=[], build_sources_prompt=None,
            context_tokens=8192)
    assert f.history_dropped == 0
    assert f.messages == [{"role": "system", "content": "sys"}, *h, {"role": "user", "content": "next?"}]


def test_long_chat_keeps_newest_turns_within_budget():
    h = turns(100)
    f = fit(system_prompt="sys", history=h, question="latest question", sources=[],
            build_sources_prompt=None, context_tokens=4096)
    assert 0 < f.history_dropped < len(h)
    assert total(f.messages) <= 4096 - reply_reserve(4096)
    sent = f.messages[1:-1]
    assert sent == h[len(h) - len(sent):]             # a contiguous, most-recent slice
    assert sent[0]["role"] == "user"                   # never starts with an orphan answer
    assert f.messages[0]["content"] == "sys"           # system prompt always kept
    assert f.messages[-1] == {"role": "user", "content": "latest question"}


def test_bigger_context_keeps_more():
    h = turns(100)
    small = fit(system_prompt="s", history=h, question="q", sources=[], build_sources_prompt=None,
                context_tokens=4096)
    large = fit(system_prompt="s", history=h, question="q", sources=[], build_sources_prompt=None,
                context_tokens=32768)
    assert large.history_dropped < small.history_dropped


def test_document_excerpts_win_over_old_history():
    sources = [{"n": i, "text": "x" * 2000} for i in range(1, 9)]  # ~570 tokens each

    def prompt(kept):
        return "\n".join(s["text"] for s in kept) or "none found"

    f = fit(system_prompt="s", history=turns(50), question="q", sources=sources,
            build_sources_prompt=prompt, context_tokens=4096)
    assert f.sources_dropped > 0 and [s["n"] for s in f.sources] == list(range(1, len(f.sources) + 1))
    assert f.history_dropped == 100 or total(f.messages) <= 4096 - reply_reserve(4096)
    assert f.messages[-2]["role"] == "system" and f.messages[-1]["content"] == "q"


def test_huge_question_still_sent():
    f = fit(system_prompt="s", history=turns(5), question="z" * 50_000, sources=[],
            build_sources_prompt=None, context_tokens=4096)
    assert f.messages[-1]["content"] == "z" * 50_000 and f.history_dropped == 10


def test_reply_reserve_bounds():
    assert reply_reserve(1024) == 512 and reply_reserve(16384) == 4096 and reply_reserve(131072) == 8192


def test_chat_endpoint_trims_and_tells_the_ui(tmp_path):
    sent = []

    def server(request):
        if request.url.path.endswith("/chat/completions"):
            sent.append(json.loads(request.content))
            body = f"data: {json.dumps({'choices': [{'delta': {'content': 'ok ' * 200}}]})}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=body)
        return httpx.Response(200, json={"data": [{"id": "m"}]})

    s = Settings(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                 port=0, data_dir=tmp_path, auth_mode="none", session_hours=1,
                 max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="sys",
                 context_tokens=1024)
    c = TestClient(create_app(s, transport=httpx.MockTransport(server)))
    cid, drops = None, []
    for i in range(12):
        r = c.post("/api/chat", json={"message": f"message {i} " + "w" * 300, "conversation_id": cid})
        meta = json.loads(r.text.split("\n\n")[0][5:])
        cid = meta["conversation_id"]
        drops.append(meta["history_dropped"])
    assert drops[0] == 0 and drops[-1] > 0
    assert total(sent[-1]["messages"]) <= 1024 - reply_reserve(1024)
    # Saved history is untouched: all 24 messages are still in the conversation.
    assert len(c.get(f"/api/conversations/{cid}").json()["messages"]) == 24
