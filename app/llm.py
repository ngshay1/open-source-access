"""Client for any OpenAI-compatible local inference server.

Ollama, llama.cpp's llama-server, LM Studio, vLLM, OpenVINO Model Server and
Foundry Local all expose `/v1/models` and `/v1/chat/completions`, so the app is
not tied to one runtime. Pick whichever runs best on your AI PC's hardware.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx


class LLMError(RuntimeError):
    pass


class QueueFullError(LLMError):
    pass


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

    async def close(self) -> None:
        await self._client.aclose()

    async def list_models(self) -> list[str]:
        try:
            r = await self._client.get("/models")
            r.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"Model server unreachable: {exc}") from exc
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
            raise LLMError(f"Model server unreachable: {exc}") from exc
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
        self, model: str, messages: list[dict], **options
    ) -> AsyncIterator[str]:
        """Yield text chunks as the model generates them."""
        self.waiting += 1
        try:
            await asyncio.wait_for(self._slots.acquire(), self._queue_timeout)
        except asyncio.TimeoutError as exc:
            raise QueueFullError("Server busy, please try again shortly.") from exc
        finally:
            self.waiting -= 1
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
                    choices = chunk.get("choices") or []
                    if choices:
                        text = (choices[0].get("delta") or {}).get("content")
                        if text:
                            yield text
        except httpx.HTTPError as exc:
            raise LLMError(f"Model server unreachable: {exc}") from exc
        finally:
            self._slots.release()
