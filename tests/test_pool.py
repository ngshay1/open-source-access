"""Several model servers (#13): routing, load balancing, failover, recovery."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import doctor
from app.config import Settings
from app.llm import LLMError
from app.main import create_app
from app.pool import ModelPool

A, B = "http://server-a/v1", "http://server-b/v1"


class Cluster:
    """Two fake model servers. `down` = refuse connections; `hold` = keep a chat open."""

    def __init__(self, models_a=("m",), models_b=("m",)):
        self.models = {"server-a": set(models_a), "server-b": set(models_b)}
        self.down: set[str] = set()
        self.served: list[str] = []
        self.hold = None          # asyncio.Event: chats wait on it while set
        self.break_midway = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in sorted(self.models[host])]})
        body = json.loads(request.content)
        if body["model"] not in self.models[host]:
            return httpx.Response(404, json={"error": f"model {body['model']} not found"})
        if path.endswith("/embeddings"):
            self.served.append(host)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})
        self.served.append(host)
        hold, broken = self.hold, self.break_midway

        async def stream():
            yield f"data: {json.dumps({'choices': [{'delta': {'content': f'from {host} '}}]})}\n\n".encode()
            if hold:
                await hold.wait()
            if broken:
                raise httpx.ReadError("connection lost", request=request)
            yield b"data: [DONE]\n\n"
        return httpx.Response(200, content=stream())


def pool(cluster, capacity=1):
    return ModelPool([A, B], max_concurrent=capacity, queue_timeout=5,
                     transport=httpx.MockTransport(cluster))


async def answer(p, model="m"):
    return "".join([t async for _, t in p.stream_chat(model, [{"role": "user", "content": "hi"}])]).strip()


def run(coro):
    return asyncio.run(coro)


def test_models_and_routing():
    c = Cluster(models_a=("small",), models_b=("big", "embed"))

    async def go():
        p = pool(c)
        assert await p.list_models() == ["big", "embed", "small"]   # union of all servers
        assert await answer(p, "big") == "from server-b"            # only B has it
        assert await answer(p, "small") == "from server-a"
        await p.close()
    run(go())


def test_failover_and_recovery():
    c = Cluster()

    async def go():
        p = pool(c)
        await p.refresh()
        c.down.add("server-a")
        replies = {await answer(p) for _ in range(4)}
        assert replies == {"from server-b"}                         # A down: everything to B
        a = next(s for s in p.servers if s.url == A)
        assert a.healthy is False and "connection refused" in a.last_error
        c.down.clear()
        await p.refresh()                                           # health check sees A back
        assert a.healthy and {await answer(p) for _ in range(4)} == {"from server-a", "from server-b"}
        await p.close()
    run(go())


def test_all_down():
    c = Cluster()
    c.down.update({"server-a", "server-b"})

    async def go():
        p = pool(c)
        with pytest.raises(LLMError) as err:
            await answer(p)
        assert "server-a" in str(err.value) and "server-b" in str(err.value)
        with pytest.raises(LLMError, match="No model server reachable"):
            await p.list_models()
        assert await p.health() is False
        await p.close()
    run(go())


def test_no_retry_once_the_answer_started():
    c = Cluster()
    c.break_midway = True

    async def go():
        p = pool(c)
        await p.refresh()
        got = []
        with pytest.raises(LLMError):
            async for _, t in p.stream_chat("m", [{"role": "user", "content": "hi"}]):
                got.append(t)
        assert len(got) == 1 and len(c.served) == 1                 # not replayed on the other server
        await p.close()
    run(go())


def test_busy_server_sends_new_requests_elsewhere():
    c = Cluster()

    async def go():
        p = pool(c, capacity=1)
        await p.refresh()
        c.hold = asyncio.Event()
        first = asyncio.create_task(answer(p))
        await asyncio.sleep(0.05)                                   # first request holds one server
        second = asyncio.create_task(answer(p))
        await asyncio.sleep(0.05)
        c.hold.set()
        replies = {await first, await second}
        assert replies == {"from server-a", "from server-b"}        # both machines used
        await p.close()
    run(go())


def test_embeddings_failover_and_missing_model():
    c = Cluster(models_a=("m",), models_b=("m", "embed"))

    async def go():
        p = pool(c)
        await p.refresh()
        await p.embed("embed", ["x"])                               # only B has it: A's 404 isn't "down"
        assert c.served == ["server-b"]
        assert all(s.healthy for s in p.servers)
        c.down.add("server-b")
        with pytest.raises(LLMError):
            await p.embed("embed", ["x"])
        assert next(s for s in p.servers if s.url == B).healthy is False
        await p.close()
    run(go())


# ---------------------------------------------------------------- in the app

def settings(tmp_path, **kw):
    base = dict(llm_base_url=A, llm_api_key="", default_model="m", host="127.0.0.1", port=1,
                data_dir=tmp_path, auth_mode="none", session_hours=1, max_concurrent_generations=1,
                queue_timeout_seconds=5, system_prompt="t", embed_model="", llm_base_urls_setting=(A, B))
    base.update(kw)
    return Settings(**base)


def test_app_with_two_servers(tmp_path):
    c = Cluster(models_a=("m",), models_b=("m", "other"))
    c.down.add("server-a")
    client = TestClient(create_app(settings(tmp_path), transport=httpx.MockTransport(c)))
    assert client.get("/api/models").json()["models"] == ["m", "other"]
    r = client.post("/api/chat", json={"message": "hi"})
    assert "from server-b" in r.text
    servers = client.get("/api/admin/system").json()["servers"]
    assert [(x["url"], x["healthy"]) for x in servers] == [(A, False), (B, True)]


def test_doctor_with_two_servers(tmp_path):
    c = Cluster(models_a=("m",), models_b=("other",))
    report = asyncio.run(doctor.run_checks(settings(tmp_path), transport=httpx.MockTransport(c), generate=False))
    titles = {t: st for st, t, _ in report.lines}
    assert any(t.startswith(f"Model server {A} reachable") for t in titles)
    assert titles["Chat model m is installed on only some servers"] == "warn"
    c.down.add("server-b")
    report = asyncio.run(doctor.run_checks(settings(tmp_path), transport=httpx.MockTransport(c), generate=False))
    titles = {t: st for st, t, _ in report.lines}
    assert titles[f"Model server {B} is down"] == "warn" and not report.failed


def test_settings_parsing(monkeypatch, tmp_path):
    from app.config import load_settings
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URLS", f" {A}/ , {B} ,")
    s = load_settings(env_file=None)
    assert s.llm_base_urls == [A, B] and s.llm_base_url == A
    monkeypatch.delenv("LLM_BASE_URLS")
    monkeypatch.setenv("LLM_BASE_URL", B)
    assert load_settings(env_file=None).llm_base_urls == [B]
