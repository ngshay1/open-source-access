"""Several model servers behind one interface (same methods as LLMClient).

    LLM_BASE_URLS=http://ai-ws300:11434/v1,http://192.168.1.253:11434/v1

- Each server has its own limit of MAX_CONCURRENT_GENERATIONS, so adding a
  machine adds capacity.
- Every CHECK_INTERVAL seconds each server is asked which models it has; a
  server that doesn't answer is marked down until it does again.
- A request goes to a healthy server that has the model, the least busy one
  first. If that server fails before the answer starts, the next one is tried.
  (Once an answer is streaming it can't move servers, so that shows an error.)

With a single LLM_BASE_URL this is simply a pool of one.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx

from .llm import LLMClient, LLMError, QueueFullError, ServerUnreachable

log = logging.getLogger(__name__)
CHECK_INTERVAL = 30   # seconds between health checks
STALE_AFTER = 10      # a health status older than this is refreshed on demand


@dataclass
class Server:
    url: str
    client: LLMClient
    healthy: bool | None = None          # None: not checked yet
    models: set[str] = field(default_factory=set)
    latency_ms: int | None = None
    last_check: float = 0.0
    last_error: str | None = None

    @property
    def load(self) -> float:
        return (self.client.active + self.client.waiting) / max(1, self.client.capacity)

    def public(self) -> dict:
        return {"url": self.url, "healthy": self.healthy, "models": sorted(self.models),
                "latency_ms": self.latency_ms, "active": self.client.active,
                "waiting": self.client.waiting, "capacity": self.client.capacity,
                "error": self.last_error}


class ModelPool:
    def __init__(self, urls: list[str], api_key: str = "", max_concurrent: int = 1,
                 queue_timeout: float = 120, transport: httpx.AsyncBaseTransport | None = None):
        if not urls:
            raise ValueError("At least one model server URL is needed")
        self.servers = [Server(u, LLMClient(u, api_key, max_concurrent, queue_timeout, transport=transport))
                        for u in urls]
        self._turn = itertools.count()  # round-robin among equally loaded servers
        self._task: asyncio.Task | None = None
        self._refreshing: asyncio.Lock | None = None

    # ---------------------------------------------------------------- health
    async def _check(self, s: Server) -> None:
        started = time.perf_counter()
        try:
            s.models = set(await s.client.list_models())
            s.healthy, s.last_error = True, None
            s.latency_ms = int((time.perf_counter() - started) * 1000)
        except LLMError as exc:
            if s.healthy is not False:
                log.warning("Model server %s is down: %s", s.url, exc)
            s.healthy, s.last_error = False, str(exc)
        s.last_check = time.time()

    async def refresh(self) -> None:
        if self._refreshing is None:
            self._refreshing = asyncio.Lock()
        async with self._refreshing:
            await asyncio.gather(*(self._check(s) for s in self.servers))

    async def _refresh_if_stale(self) -> None:
        if any(time.time() - s.last_check > STALE_AFTER for s in self.servers):
            await self.refresh()

    def start(self) -> None:
        """Background health checks (call from the app's startup)."""
        async def loop():
            while True:
                try:
                    await self.refresh()
                except Exception:  # never let the checker die
                    log.exception("Health check failed")
                await asyncio.sleep(CHECK_INTERVAL)
        self._task = asyncio.create_task(loop())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        await asyncio.gather(*(s.client.close() for s in self.servers))

    def status(self) -> list[dict]:
        return [s.public() for s in self.servers]

    # ---------------------------------------------------------------- LLMClient interface
    @property
    def waiting(self) -> int:
        return sum(s.client.waiting for s in self.servers)

    async def health(self) -> bool:
        await self._refresh_if_stale()
        return any(s.healthy for s in self.servers)

    async def list_models(self) -> list[str]:
        await self._refresh_if_stale()
        up = [s for s in self.servers if s.healthy]
        if not up:
            raise LLMError(self._all_down())
        return sorted(set().union(*(s.models for s in up)))

    def _all_down(self) -> str:
        parts = [f"{s.url} ({s.last_error or 'not checked'})" for s in self.servers]
        return "No model server reachable: " + "; ".join(parts)

    def _candidates(self, model: str) -> list[Server]:
        """Servers to try, best first: up and has the model > up > not checked yet.
        Down servers come last (a request may still succeed if it recovered)."""
        turn = next(self._turn)

        def rank(i_s):
            i, s = i_s
            tier = 0 if s.healthy and model in s.models else 1 if s.healthy else 2 if s.healthy is None else 3
            return (tier, s.load, (i - turn) % len(self.servers))
        return [s for _, s in sorted(enumerate(self.servers), key=rank)]

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        errors = []
        for s in self._candidates(model):
            try:
                return await s.client.embed(model, texts)
            except ServerUnreachable as exc:
                s.healthy, s.last_error = False, str(exc)
                errors.append(f"{s.url}: {exc}")
            except LLMError as exc:  # e.g. this server doesn't have the model: try the next
                errors.append(f"{s.url}: {exc}")
        raise LLMError(errors[0] if len(errors) == 1 else "No server could embed: " + " | ".join(errors))

    async def stream_chat(self, model: str, messages: list[dict], **options) -> AsyncIterator[tuple[str, str]]:
        errors = []
        candidates = self._candidates(model)
        for i, s in enumerate(candidates):
            started = False
            try:
                async for part in s.client.stream_chat(model, messages, **options):
                    started = True
                    yield part
                return
            except ServerUnreachable as exc:
                if started:
                    raise  # the answer was already streaming: can't move it to another server
                s.healthy, s.last_error = False, str(exc)
                errors.append(f"{s.url}: {exc}")
                log.warning("Model server %s failed, trying the next one: %s", s.url, exc)
            except (QueueFullError, LLMError) as exc:
                if started or i == len(candidates) - 1:
                    if not errors:
                        raise
                    errors.append(f"{s.url}: {exc}")
                    break
                errors.append(f"{s.url}: {exc}")
        raise LLMError(errors[0] if len(errors) == 1 else "No model server could answer: " + " | ".join(errors))
