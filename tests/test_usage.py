"""Usage statistics and the admin dashboard (#12)."""

import json
import sqlite3
import time
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import usage
from app.config import Settings
from app.main import create_app

SECRET = "the merger with Acme closes in March"


def server(report_usage=False, fail=False):
    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        if fail:
            return httpx.Response(500, text="boom")
        chunks = [{"choices": [{"delta": {"reasoning": "hmm "}}]}] + \
                 [{"choices": [{"delta": {"content": f"word{i} "}}]} for i in range(30)]
        if report_usage:
            chunks.append({"choices": [], "usage": {"prompt_tokens": 111, "completion_tokens": 222}})
        body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=body)
    return httpx.MockTransport(handler)


def settings(tmp_path, **kw):
    base = dict(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                port=0, data_dir=tmp_path, auth_mode="local", session_hours=1,
                max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="t", embed_model="")
    base.update(kw)
    return Settings(**base)


def setup_app(tmp_path, transport=None, **kw):
    c = TestClient(create_app(settings(tmp_path, **kw), transport=transport or server()))
    c.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
    c.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
    alice = TestClient(c.app)
    alice.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"})
    return c, alice


def rows(tmp_path):
    with sqlite3.connect(tmp_path / "app.db") as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM usage_events ORDER BY id")]


def test_each_answer_is_recorded_without_content(tmp_path):
    boss, alice = setup_app(tmp_path)
    alice.post("/api/chat", json={"message": SECRET})
    alice.post("/api/chat", json={"message": "second question", "use_documents": True})
    boss.post("/api/chat", json={"message": "hello"})
    r = rows(tmp_path)
    assert [x["username"] for x in r] == ["alice", "alice", "boss"]
    assert all(x["status"] == "ok" and x["model"] == "m" for x in r)
    assert [x["used_documents"] for x in r] == [0, 1, 0]
    assert r[0]["completion_tokens"] > 30 and r[0]["prompt_tokens"] > 0 and r[0]["tokens_exact"] == 0
    assert r[0]["first_token_ms"] is not None and r[0]["duration_ms"] >= r[0]["first_token_ms"]
    usage_dump = json.dumps(r)
    assert "Acme" not in usage_dump                       # no content in usage rows
    csv_text = boss.get("/api/admin/usage.csv").text
    assert "Acme" not in csv_text and "alice" in csv_text


def test_exact_tokens_when_server_reports_them(tmp_path):
    boss, _ = setup_app(tmp_path, transport=server(report_usage=True))
    boss.post("/api/chat", json={"message": "q"})
    r = rows(tmp_path)[0]
    assert (r["prompt_tokens"], r["completion_tokens"], r["tokens_exact"]) == (111, 222, 1)


def test_failures_and_tracking_off(tmp_path):
    boss, _ = setup_app(tmp_path, transport=server(fail=True))
    boss.post("/api/chat", json={"message": "q"})
    assert rows(tmp_path)[0]["status"] == "error"

    other = tmp_path / "off"
    other.mkdir()
    boss2, _ = setup_app(other, usage_tracking=False)
    boss2.post("/api/chat", json={"message": "q"})
    assert rows(other) == []
    assert boss2.get("/api/admin/usage").json()["tracking"] is False


def test_dashboard_api(tmp_path):
    boss, alice = setup_app(tmp_path)
    for _ in range(3):
        alice.post("/api/chat", json={"message": "q"})
    boss.post("/api/chat", json={"message": "q"})
    assert alice.get("/api/admin/usage").status_code == 403
    assert alice.get("/api/admin/usage.csv").status_code == 403
    u = boss.get("/api/admin/usage?days=7").json()
    assert u["days"] == 7 and len(u["daily"]) == 7
    assert u["totals"]["requests"] == 4 and u["totals"]["people"] == 2
    assert u["daily"][-1]["requests"] == 4
    assert sum(u["hours"]) == 4
    assert [p["username"] for p in u["users"]] == ["alice", "boss"]
    assert u["advice"][0]["status"] == "good"
    csv_lines = boss.get("/api/admin/usage.csv?days=7").text.strip().splitlines()
    assert csv_lines[0].startswith("time,username,model,status") and len(csv_lines) == 5
    assert boss.get("/api/admin/usage?days=99999").json()["days"] == 365   # clamped to USAGE_DAYS


def test_old_rows_are_pruned(tmp_path):
    app = create_app(settings(tmp_path, usage_days=30))
    app.state.db.add_usage(created_at=time.time() - 40 * 86400, user_id="u", username="u", model="m",
                           status="ok", duration_ms=1)
    app.state.db.add_usage(created_at=time.time() - 5 * 86400, user_id="u", username="u", model="m",
                           status="ok", duration_ms=1)
    with TestClient(create_app(settings(tmp_path, usage_days=30))):  # startup prunes
        pass
    assert len(rows(tmp_path)) == 1


# ---------------------------------------------------------------- summaries and advice

NOW = datetime(2026, 12, 3, 15, 0).timestamp()


def event(days_ago=0, hour=10, user="u1", status="ok", wait_s=1.0, tokens=200, gen_s=5.0, docs=0):
    when = datetime.fromtimestamp(NOW).replace(hour=hour) - timedelta(days=days_ago)
    first = int(wait_s * 1000)
    return {"created_at": when.timestamp(), "user_id": user, "username": user.upper(), "model": "m",
            "status": status, "used_documents": docs, "prompt_tokens": 100, "completion_tokens": tokens,
            "tokens_exact": 0, "queue_wait_ms": 0, "first_token_ms": first if status != "error" else None,
            "duration_ms": first + int(gen_s * 1000)}


def test_summary_numbers():
    events = [event(0, 9), event(0, 9, "u2", docs=1), event(1, 14), event(6, 14, wait_s=3), event(20, 8)]
    s = usage.summarize(events, 7, now=NOW)
    assert s["totals"]["requests"] == 4                   # the 20-days-ago one is outside 7 days
    assert s["totals"]["people"] == 2 and s["totals"]["with_documents"] == 1
    assert [d["requests"] for d in s["daily"]] == [1, 0, 0, 0, 0, 1, 2]
    assert s["hours"][9] == 2 and s["hours"][14] == 2
    assert s["users"][0]["username"] == "U1" and s["users"][0]["requests"] == 3
    assert s["totals"]["speed_median_tps"] == 40.0        # 200 tokens / 5 s
    assert s["totals"]["wait_median_s"] == 1.0
    assert s["daily"][1]["wait_p95_s"] is None            # a day with no questions


@pytest.mark.parametrize("events,status,phrase", [
    ([event(d, wait_s=25) for d in range(5)], "warning", "waited over 10 s"),
    # one very busy day with many slow questions; the other days are fine. Too few slow days
    # for the per-day rule, but over 1 in 20 questions overall waited long.
    ([event(d, wait_s=1) for d in range(1, 10) for _ in range(10)]
     + [event(0, wait_s=1)] * 20 + [event(0, wait_s=30)] * 10, "warning", "About 1 in 20 questions"),
    ([event(d, gen_s=60) for d in range(5)], "warning", "tokens/s"),
    ([event(0)] * 5 + [event(0, status="error")] * 2, "serious", "failed"),
    ([event(d) for d in range(5)], "good", "Capacity looks fine"),
    ([], "good", "No questions"),
])
def test_advice(events, status, phrase):
    advice = usage.summarize(events, 14, now=NOW)["advice"]
    assert any(a["status"] == status and phrase in a["text"] for a in advice), advice
