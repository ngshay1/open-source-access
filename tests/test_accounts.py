"""Password change/reset (#6) and login attempt limits (#7)."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cli
from app.config import Settings
from app.main import create_app
from app.ratelimit import LoginLimiter


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def app(tmp_path):
    s = Settings(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                 port=0, data_dir=tmp_path, auth_mode="local", session_hours=1,
                 max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="t")
    a = create_app(s, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []})))
    a.state.clock = Clock()
    a.state.limiter.clock = a.state.clock
    boss = TestClient(a)
    boss.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
    boss.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
    a.state.boss = boss
    return a


def login(a, username, password):
    c = TestClient(a)
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    return c, r


# ---------------------------------------------------------------- passwords

def test_change_own_password(app):
    alice, _ = login(app, "alice", "alicepass1")
    laptop, _ = login(app, "alice", "alicepass1")  # alice is also signed in elsewhere

    r = alice.post("/api/auth/password", json={"current_password": "wrong", "new_password": "newpass123"})
    assert r.status_code == 403  # not 401, which the UI treats as "signed out"

    r = alice.post("/api/auth/password", json={"current_password": "alicepass1", "new_password": "newpass123"})
    assert r.status_code == 200
    assert alice.get("/api/auth/me").status_code == 200    # still signed in here
    assert laptop.get("/api/auth/me").status_code == 401   # signed out everywhere else
    assert login(app, "alice", "alicepass1")[1].status_code == 401
    assert login(app, "alice", "newpass123")[1].status_code == 200

    r = alice.post("/api/auth/password", json={"current_password": "newpass123", "new_password": "short"})
    assert r.status_code == 422


def test_admin_sets_password(app):
    alice, _ = login(app, "alice", "alicepass1")
    alice_id = next(u["id"] for u in app.state.boss.get("/api/admin/users").json() if u["username"] == "alice")

    assert alice.post(f"/api/admin/users/{alice_id}/password", json={"password": "hackhack1"}).status_code == 403
    r = app.state.boss.post(f"/api/admin/users/{alice_id}/password", json={"password": "resetpass1"})
    assert r.status_code == 200
    assert alice.get("/api/auth/me").status_code == 401    # signed out
    assert login(app, "alice", "resetpass1")[1].status_code == 200
    assert app.state.boss.post("/api/admin/users/nope/password", json={"password": "whatever1"}).status_code == 404


def test_password_change_needs_logins(tmp_path):
    s = Settings(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                 port=0, data_dir=tmp_path, auth_mode="none", session_hours=1,
                 max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="t")
    c = TestClient(create_app(s))
    r = c.post("/api/auth/password", json={"current_password": "x", "new_password": "newpass123"})
    assert r.status_code == 400


def test_cli_reset_password(app, monkeypatch, tmp_path):
    alice, _ = login(app, "alice", "alicepass1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    answers = iter(["clipass123", "clipass123"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.main(["reset-password", "alice"]) == 0
    assert alice.get("/api/auth/me").status_code == 401
    assert login(app, "alice", "clipass123")[1].status_code == 200
    assert cli.main(["reset-password", "nobody"]) == 1


# ---------------------------------------------------------------- attempt limits

def test_login_lockout_and_recovery(app):
    for _ in range(5):
        assert login(app, "alice", "wrong")[1].status_code == 401
    _, r = login(app, "alice", "alicepass1")             # even the right password waits
    assert r.status_code == 429
    assert "Try again in about 15 minutes" in r.json()["detail"]
    assert int(r.headers["retry-after"]) > 800

    assert login(app, "boss", "bosspass1")[1].status_code == 200   # other accounts unaffected

    app.state.clock.now += 15 * 60 + 1                    # window passes
    assert login(app, "alice", "alicepass1")[1].status_code == 200


def test_success_resets_count(app):
    for _ in range(4):
        login(app, "alice", "wrong")
    assert login(app, "alice", "alicepass1")[1].status_code == 200
    for _ in range(4):
        assert login(app, "alice", "wrong")[1].status_code == 401   # fresh count


def test_guessing_many_accounts_from_one_address(app):
    for i in range(20):
        login(app, f"user{i}", "guess")
    assert login(app, "boss", "bosspass1")[1].status_code == 429    # this address is blocked


def test_unknown_user_looks_the_same(app):
    _, unknown = login(app, "nobody", "whatever")
    _, wrong = login(app, "alice", "whatever")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json()


def test_password_change_attempts_are_limited(app):
    alice, _ = login(app, "alice", "alicepass1")
    for _ in range(5):
        alice.post("/api/auth/password", json={"current_password": "bad", "new_password": "newpass123"})
    r = alice.post("/api/auth/password", json={"current_password": "alicepass1", "new_password": "newpass123"})
    assert r.status_code == 429


def test_setup_attempts_are_limited(app):
    for _ in range(5):
        assert app.state.boss.post("/api/auth/setup", json={"username": "x", "password": "password1"}).status_code == 409
    assert app.state.boss.post("/api/auth/setup", json={"username": "x", "password": "password1"}).status_code == 429


def test_limiter_memory_is_bounded():
    clock = Clock()
    lim = LoginLimiter(clock=clock, max_keys=100)
    for i in range(1000):
        lim.failed(f"user{i}", f"10.0.{i // 250}.{i % 250}")
        clock.now += 1
    assert len(lim._failures) <= 110
