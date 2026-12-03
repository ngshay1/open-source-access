"""Team workspaces (#11): shared documents, instructions, membership."""

import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import create_app
from tests.test_documents import FakeServer, wait_ready


def settings(tmp_path):
    return Settings(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                    port=0, data_dir=tmp_path, auth_mode="local", session_hours=1,
                    max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="Base prompt.",
                    embed_model="fake-embed", rag_top_k=5, chunk_size=300, chunk_overlap=50, max_upload_mb=1)


@pytest.fixture
def office(tmp_path):
    """boss (admin), sally (Sales member), adam (Accounting member); sharing one event loop."""
    server = FakeServer()
    boss = TestClient(create_app(settings(tmp_path), transport=httpx.MockTransport(server)))
    boss.__enter__()
    boss.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
    ids = {}
    for name in ("sally", "adam"):
        ids[name] = boss.post("/api/admin/users", json={"username": name, "password": f"{name}pass1"}).json()["id"]

    def as_user(name):
        c = TestClient(boss.app)
        c.portal = boss.portal  # same event loop, so background indexing completes
        token = c.post("/api/auth/login", json={"username": name, "password": f"{name}pass1"}).json()["token"]
        c.cookies.clear()
        c.headers["Authorization"] = f"Bearer {token}"
        return c

    sales = boss.post("/api/admin/workspaces", json={"name": "Sales", "instructions": "Prices are in EUR.",
                                                     "member_ids": [ids["sally"]]}).json()
    accounting = boss.post("/api/admin/workspaces", json={"name": "Accounting",
                                                          "member_ids": [ids["adam"]]}).json()
    yield {"boss": boss, "sally": as_user("sally"), "adam": as_user("adam"), "ids": ids,
           "sales": sales, "accounting": accounting, "server": server}
    boss.__exit__(None, None, None)


def upload(c, name, text, share):
    r = c.post("/api/documents", files={"file": (name, text.encode())}, data={"share": share})
    assert r.status_code == 201, r.text
    return wait_ready(c, r.json()["id"])


def chat(c, message, **kw):
    r = c.post("/api/chat", json={"message": message, "use_documents": True, **kw})
    assert r.status_code == 200, r.text
    events = [json.loads(line[5:]) for line in r.text.split("\n\n") if line.startswith("data:")]
    return events[0]["conversation_id"], next(e for e in events if e["type"] == "sources")["sources"]


def test_management_is_admin_only(office):
    o = office
    assert [w["name"] for w in o["boss"].get("/api/admin/workspaces").json()] == ["Accounting", "Sales"]
    assert o["sally"].get("/api/admin/workspaces").status_code == 403
    assert o["sally"].post("/api/admin/workspaces", json={"name": "Mine"}).status_code == 403
    assert o["boss"].post("/api/admin/workspaces", json={"name": "sales"}).status_code == 409  # duplicate
    # each person sees only their own workspaces
    assert [w["name"] for w in o["sally"].get("/api/workspaces").json()] == ["Sales"]
    assert [w["name"] for w in o["adam"].get("/api/workspaces").json()] == ["Accounting"]


def test_sharing_rules(office):
    o = office
    assert o["sally"].post("/api/documents", files={"file": ("x.txt", b"x")},
                           data={"share": o["accounting"]["id"]}).status_code == 403   # not her workspace
    assert o["sally"].post("/api/documents", files={"file": ("x.txt", b"x")},
                           data={"share": "everyone"}).status_code == 403              # admins only
    assert o["sally"].post("/api/documents", files={"file": ("x.txt", b"x")},
                           data={"share": "nope"}).status_code == 404
    doc = upload(o["boss"], "policy.txt", "Admins can share with any workspace.", o["sales"]["id"])
    assert doc["workspace"]["name"] == "Sales"


def test_workspace_documents_are_private_to_members(office):
    o = office
    price = upload(o["sally"], "pricelist.txt", "The Pro plan costs 49 per seat per month.", o["sales"]["id"])
    names = lambda c: {d["filename"] for d in c.get("/api/documents").json()}  # noqa: E731
    assert "pricelist.txt" in names(o["sally"])
    assert "pricelist.txt" not in names(o["adam"])
    assert o["adam"].get(f"/api/documents/{price['id']}/file").status_code == 404
    assert "pricelist.txt" not in names(o["boss"])     # admins manage workspaces, not read them


def test_search_and_instructions_follow_the_workspace(office):
    o = office
    # Someone else's document shared with Sales (your own uploads are always yours, everywhere).
    upload(o["boss"], "pricelist.txt", "The Pro plan costs 49 per seat per month.", o["sales"]["id"])
    upload(o["sally"], "mynotes.txt", "My own note: call the Pro plan customer.", "private")

    _, in_ws = chat(o["sally"], "Pro plan price per seat", workspace_id=o["sales"]["id"])
    assert {s["filename"] for s in in_ws} == {"pricelist.txt", "mynotes.txt"}
    system = o["server"].chat_requests[-1]["messages"][0]["content"]
    assert system.startswith("Base prompt.") and "Prices are in EUR." in system

    _, personal = chat(o["sally"], "Pro plan price per seat")
    assert {s["filename"] for s in personal} == {"mynotes.txt"}      # workspace docs stay in the workspace
    assert "EUR" not in o["server"].chat_requests[-1]["messages"][0]["content"]

    r = o["adam"].post("/api/chat", json={"message": "hi", "workspace_id": o["sales"]["id"]})
    assert r.status_code == 403


def test_removing_a_member_revokes_access(office):
    o = office
    upload(o["boss"], "pricelist.txt", "The Pro plan costs 49 per seat per month.", o["sales"]["id"])
    own = upload(o["sally"], "mine.txt", "Sally's own Pro plan notes.", o["sales"]["id"])
    cid, _ = chat(o["sally"], "Pro plan price", workspace_id=o["sales"]["id"])
    o["boss"].patch(f"/api/admin/workspaces/{o['sales']['id']}", json={"member_ids": []})
    assert o["sally"].get("/api/workspaces").json() == []
    visible = {d["filename"] for d in o["sally"].get("/api/documents").json()}
    assert "pricelist.txt" not in visible and "mine.txt" in visible     # she keeps her own upload
    _, sources = chat(o["sally"], "Pro plan price", conversation_id=cid)   # her old workspace chat
    assert {s["filename"] for s in sources} == {"mine.txt"}
    assert "EUR" not in o["server"].chat_requests[-1]["messages"][0]["content"]
    assert own["workspace"]["name"] == "Sales"


def test_deleting_a_workspace_keeps_documents(office):
    o = office
    doc = upload(o["sally"], "pricelist.txt", "The Pro plan costs 49.", o["sales"]["id"])
    assert o["boss"].delete(f"/api/admin/workspaces/{o['sales']['id']}").status_code == 200
    mine = {d["id"]: d for d in o["sally"].get("/api/documents").json()}
    assert doc["id"] in mine and mine[doc["id"]]["workspace"] is None   # now private to its owner
    assert o["boss"].delete(f"/api/admin/workspaces/{o['sales']['id']}").status_code == 404


def test_rename_and_instructions(office):
    o = office
    w = o["boss"].patch(f"/api/admin/workspaces/{o['sales']['id']}",
                        json={"name": "Sales EU", "instructions": "Be brief."}).json()
    assert w["name"] == "Sales EU" and w["instructions"] == "Be brief."
    assert o["boss"].patch(f"/api/admin/workspaces/{o['sales']['id']}",
                           json={"name": "Accounting"}).status_code == 409


def test_older_databases_are_upgraded(tmp_path):
    db_file = tmp_path / "app.db"
    with sqlite3.connect(db_file) as c:  # tables as created by versions before workspaces
        c.executescript("""
            CREATE TABLE documents (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, filename TEXT NOT NULL,
              ext TEXT NOT NULL, size INTEGER NOT NULL, shared INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
              note TEXT, chunk_count INTEGER NOT NULL DEFAULT 0, embed_model TEXT, created_at REAL NOT NULL);
            CREATE TABLE conversations (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
              model TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            INSERT INTO documents VALUES ('d1', 'u1', 'old.txt', '.txt', 3, 0, 'ready', NULL, 1, NULL, 0);
        """)
    c.close()
    db = Database(db_file)
    assert db.get_document("d1")["workspace_id"] is None
    assert db.list_documents("u1")[0]["filename"] == "old.txt"
    db._conn.close()
