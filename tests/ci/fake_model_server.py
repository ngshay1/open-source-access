"""A stand-in OpenAI-compatible model server for CI (no GPU or model download needed).

    python tests/ci/fake_model_server.py [PORT]      # default 11434, like Ollama

Serves /v1/models, /v1/embeddings (bag-of-words vectors) and streaming
/v1/chat/completions (a short reasoning trace, then an answer).
"""

import asyncio
import hashlib
import json
import re
import sys

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": m} for m in
                                       ("llama3.2:3b", "qwen3:8b", "nomic-embed-text")]}


@app.post("/v1/embeddings")
async def embeddings(req: Request):
    body = await req.json()

    def vec(text):
        v = [0.0] * 64
        for w in re.findall(r"[a-z]+", text.lower()):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1
        return v
    return {"data": [{"index": i, "embedding": vec(t)} for i, t in enumerate(body["input"])]}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    question = body["messages"][-1]["content"]

    async def stream():
        yield "data: " + json.dumps({"choices": [{"delta": {"reasoning": "Thinking. "}}]}) + "\n\n"
        for word in f"You asked: {question}. This is a CI test answer.".split(" "):
            yield "data: " + json.dumps({"choices": [{"delta": {"content": word + " "}}]}) + "\n\n"
            await asyncio.sleep(0.005)
        yield "data: [DONE]\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 11434)
