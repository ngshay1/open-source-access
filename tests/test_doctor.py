import json
import socket

import httpx
import pytest

from app import doctor
from app.config import Settings


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def settings(tmp_path, **kw):
    base = dict(llm_base_url="http://fake/v1", llm_api_key="", default_model="gpt-oss:120b",
                host="127.0.0.1", port=free_port(), data_dir=tmp_path / "data", auth_mode="none",
                session_hours=1, max_concurrent_generations=1, queue_timeout_seconds=5,
                system_prompt="t", embed_model="nomic-embed-text")
    base.update(kw)
    return Settings(**base)


def server(models=("gpt-oss:120b", "nomic-embed-text"), embed_ok=True):
    def handler(request):
        p = request.url.path
        if p.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        if p.endswith("/embeddings"):
            if not embed_ok:
                return httpx.Response(404)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 768}]})
        deltas = [{"reasoning": "thinking"}] + [{"content": f"w{i} "} for i in range(20)]
        body = "".join(f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n" for d in deltas)
        return httpx.Response(200, text=body + "data: [DONE]\n\n")
    return httpx.MockTransport(handler)


async def check(s, transport, **kw):
    return await doctor.run_checks(s, transport=transport, **kw)


def statuses(report):
    return {title: status for status, title, _ in report.lines}


@pytest.mark.anyio
async def test_healthy_setup(tmp_path):
    r = await check(settings(tmp_path), server())
    st = statuses(r)
    assert not r.failed, r.render()
    assert st["Chat model gpt-oss:120b is installed"] == "ok"
    assert st["Embedding model nomic-embed-text works (768 dimensions)"] == "ok"
    gen = next(d for s_, t, d in r.lines if t.startswith("Test generation"))
    assert "reasoning model" in gen and "tokens/s" in gen


@pytest.mark.anyio
async def test_missing_models(tmp_path):
    r = await check(settings(tmp_path), server(models=("llama3.2:3b",), embed_ok=False))
    st = statuses(r)
    assert r.failed
    assert st["Chat model gpt-oss:120b is not installed"] == "FAIL"
    assert st["Embedding model nomic-embed-text unavailable"] == "warn"
    assert "ollama pull gpt-oss:120b" in r.render()


@pytest.mark.anyio
async def test_unreachable_server(tmp_path):
    def down(request):
        raise httpx.ConnectError("refused")
    r = await check(settings(tmp_path), httpx.MockTransport(down))
    assert statuses(r)["Model server unreachable"] == "FAIL"


@pytest.mark.anyio
async def test_port_conflicts(tmp_path):
    # Another program (e.g. Lemonade Server) already listens on the app's port.
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        not_us = httpx.MockTransport(lambda req: httpx.Response(404, json={"detail": "Not Found"}))
        r = await check(settings(tmp_path, port=port), server(), generate=False, port_transport=not_us)
        assert statuses(r)[f"Port {port} is used by another program"] == "FAIL"
        # ...but if it's this app already running, that's fine.
        us = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True, "queued_requests": 0}))
        r = await check(settings(tmp_path, port=port), server(), generate=False, port_transport=us)
        assert statuses(r)[f"The app is already running on port {port}"] == "ok"
    # Model server configured on the app's own port
    s = settings(tmp_path, port=8000, llm_base_url="http://localhost:8000/api/v1")
    r = await check(s, server(), generate=False)
    assert statuses(r)["LLM_BASE_URL points at this app's own port"] == "FAIL"


@pytest.mark.anyio
async def test_network_without_auth_warns(tmp_path):
    r = await check(settings(tmp_path, host="0.0.0.0"), server(), generate=False)
    assert statuses(r)["Network access without login"] == "warn"


def test_amd_gpu_memory_from_sysfs(tmp_path):
    dev = tmp_path / "card1" / "device"
    dev.mkdir(parents=True)
    (dev / "mem_info_vram_total").write_text(str(512 * 1024**2))
    (dev / "mem_info_gtt_total").write_text(str(110 * 1024**3))
    (tmp_path / "card1-HDMI-A-1").mkdir()  # connector dirs are ignored
    vram, gtt = doctor.amd_gpu_memory(tmp_path)
    assert (vram, gtt) == (512 * 1024**2, 110 * 1024**3)
    assert doctor.amd_gpu_memory(tmp_path / "missing") is None


@pytest.mark.anyio
async def test_strix_halo_recommends_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "cpu_name", lambda: "AMD RYZEN AI MAX+ 395 w/ Radeon 8060S")
    monkeypatch.setattr(doctor, "total_ram", lambda: 128 * 1024**3)
    # GPU limited to half of memory: should warn and point to the memory guide
    monkeypatch.setattr(doctor, "amd_gpu_memory", lambda: (512 * 1024**2, 62 * 1024**3))
    r = await check(settings(tmp_path), server(), generate=False)
    st = statuses(r)
    assert st["Ryzen AI Max (Strix Halo) detected"] == "info"
    assert st["GPU can only use part of system memory"] == "warn"
    monkeypatch.setattr(doctor, "amd_gpu_memory", lambda: (512 * 1024**2, 110 * 1024**3))
    r = await check(settings(tmp_path), server(), generate=False)
    assert statuses(r)["GPU memory available to models"] == "ok"


@pytest.fixture
def anyio_backend():
    return "asyncio"

