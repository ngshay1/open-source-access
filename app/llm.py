"""Client for any OpenAI-compatible local inference server.

Ollama, llama.cpp's llama-server, LM Studio, vLLM, OpenVINO Model Server and
Foundry Local all expose `/v1/models` and `/v1/chat/completions`, so the app is
not tied to one runtime. Pick whichever runs best on your AI PC's hardware.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator

import httpx


class ThinkSplitter:
    """Separates inline <think>...</think> reasoning (Qwen3, DeepSeek-R1 and
    others, when the server doesn't split it out itself) from the answer.
    Handles tags split across streamed chunks. Only a <think> at the start of
    the reply counts, so an answer that *mentions* the tag isn't mangled."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.inside = False
        self.answer_started = False
        self.had_think = False
        self.buf = ""

    def feed(self, text: str) -> list[tuple[str, str]]:
        self.buf += text
        out: list[tuple[str, str]] = []
        while self.buf:
            if not self.inside and self.answer_started:
                out.append(("content", self.buf))
                self.buf = ""
                break
            tag = self.CLOSE if self.inside else self.OPEN
            if not self.inside:
                stripped = self.buf.lstrip()
                if stripped and not (tag.startswith(stripped) or stripped.startswith(tag)):
                    self.answer_started = True  # the answer itself has begun
                    if self.had_think:
                        self.buf = stripped  # drop blank lines between thinking and answer
                    continue
                if stripped.startswith(tag):
                    self.buf = stripped[len(tag):]
                    self.inside = True
                    continue
                break  # only whitespace or a partial "<thi" so far: wait for more
            i = self.buf.find(tag)
            if i >= 0:
                if i:
                    out.append(("reasoning", self.buf[:i]))
                self.buf = self.buf[i + len(tag):]
                self.inside = False
                self.had_think = True
                continue
            keep = next((k for k in range(min(len(tag) - 1, len(self.buf)), 0, -1)
                         if tag.startswith(self.buf[-k:])), 0)
            emit, self.buf = self.buf[: len(self.buf) - keep], self.buf[len(self.buf) - keep:]
            if emit:
                out.append(("reasoning", emit))
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        rest, self.buf = self.buf, ""
        if not rest:
            return []
        return [("reasoning" if self.inside else "content", rest)]


class LLMError(RuntimeError):
    pass


class QueueFullError(LLMError):
    pass


class ServerUnreachable(LLMError):
    """The server didn't answer at all (connection refused, timeout...): it may be down."""


class LLMClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        max_concurrent: int = 1,
        queue_timeout: float = 120,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(10.0, read=600.0),
            transport=transport,
        )
        # A single PC has one GPU/NPU; running too many generations at once makes
        # all of them slow. Extra requests wait here instead.
        self._slots = asyncio.Semaphore(max_concurrent)
        self._queue_timeout = queue_timeout
        self.waiting = 0
        self.active = 0   # generations in progress
        self.capacity = max_concurrent

    async def close(self) -> None:
        await self._client.aclose()

    async def list_models(self) -> list[str]:
        try:
            r = await self._client.get("/models")
            r.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise LLMError(f"Model server error: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ServerUnreachable(f"Model server unreachable: {exc}") from exc
        return sorted(m["id"] for m in r.json().get("data", []))

    async def health(self) -> bool:
        try:
            await self.list_models()
            return True
        except LLMError:
            return False

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        """Embedding vectors for `texts` via the OpenAI-compatible /embeddings API."""
        try:
            r = await self._client.post("/embeddings", json={"model": model, "input": texts})
        except httpx.HTTPError as exc:
            raise ServerUnreachable(f"Model server unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise LLMError(
                f"Embedding model {model!r} failed ({r.status_code}). "
                f"Is it installed? Try: ollama pull {model}"
            )
        data = sorted(r.json().get("data", []), key=lambda d: d.get("index", 0))
        if len(data) != len(texts):
            raise LLMError("Embedding server returned the wrong number of vectors")
        return [d["embedding"] for d in data]

    async def stream_chat(
        self, model: str, messages: list[dict], timings: dict | None = None, **options
    ) -> AsyncIterator[tuple[str, str]]:
        """Yield ("content" | "reasoning", text) chunks as the model generates.

        "reasoning" is the thinking that reasoning models (gpt-oss, Qwen3,
        DeepSeek-R1...) do before answering. Servers send it as
        `delta.reasoning_content` (llama.cpp, LM Studio, Lemonade, vLLM),
        `delta.reasoning` (Ollama) or inline <think> tags.

        If `timings` is given it is filled in for usage statistics:
        queued_s (time waiting for a free slot), and usage (token counts, when
        the server reports them)."""
        splitter = ThinkSplitter()
        started = time.perf_counter()
        self.waiting += 1
        try:
            await asyncio.wait_for(self._slots.acquire(), self._queue_timeout)
        except asyncio.TimeoutError as exc:
            raise QueueFullError("Server busy, please try again shortly.") from exc
        finally:
            self.waiting -= 1
        if timings is not None:
            timings["queued_s"] = time.perf_counter() - started
        self.active += 1
        try:
            payload = {"model": model, "messages": messages, "stream": True, **options}
            async with self._client.stream("POST", "/chat/completions", json=payload) as r:
                if r.status_code >= 400:
                    body = (await r.aread()).decode(errors="replace")[:500]
                    raise LLMError(f"Model server error {r.status_code}: {body}")
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if timings is not None and isinstance(chunk.get("usage"), dict):
                        timings["usage"] = chunk["usage"]  # some servers report exact counts
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    thinking = delta.get("reasoning_content") or delta.get("reasoning")
                    if thinking:
                        yield ("reasoning", thinking)
                    if delta.get("content"):
                        for part in splitter.feed(delta["content"]):
                            yield part
                for part in splitter.flush():
                    yield part
        except httpx.HTTPError as exc:
            raise ServerUnreachable(f"Model server unreachable: {exc}") from exc
        finally:
            self.active -= 1
            self._slots.release()
