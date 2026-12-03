"""Backups and restore (#8)."""

import asyncio
import json
import os
import stat
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app import backup, cli, doctor, tls
from app.config import Settings
from app.main import create_app


def owner_only(path):
    """Unix permission bits; Windows has a different permission model."""
    return os.name == "nt" or stat.S_IMODE(path.stat().st_mode) == 0o600


def settings(tmp_path, **kw):
    base = dict(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                port=1, data_dir=tmp_path / "data", auth_mode="local", session_hours=1,
                max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="t",
                embed_model="")
    base.update(kw)
    return Settings(**base)


def fake_llm(request):
    body = f"data: {json.dumps({'choices': [{'delta': {'content': 'hi'}}]})}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, text=body) if "chat" in request.url.path else httpx.Response(404)


@pytest.fixture
def populated(tmp_path):
    """A data folder with users, a chat, an uploaded document and HTTPS certificates."""
    s = settings(tmp_path)
    with TestClient(create_app(s, transport=httpx.MockTransport(fake_llm))) as c:
        c.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
        c.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
        c.post("/api/chat", json={"message": "remember this"})
        doc = c.post("/api/documents", files={"file": ("plan.txt", b"The Q3 budget is 48000.")}).json()["id"]
        for _ in range(50):
            if c.get("/api/documents").json()[0]["status"] != "processing":
                break
            time.sleep(0.05)
    tls.ensure_certificates(s.data_dir, [], addresses={"127.0.0.1"})
    (s.data_dir / "server.log").write_text("log lines")
    env = tmp_path / ".env"
    env.write_text("LLM_API_KEY=secret\nDEFAULT_MODEL=m\n")
    return s, env, doc


def test_backup_contents(populated, tmp_path):
    s, env, doc = populated
    path = backup.create_backup(s.data_dir, s.backup_dir, env)
    assert path.parent == s.data_dir / "backups" and path.name.startswith("osa-backup-")
    assert owner_only(path)                                   # holds the CA key and API keys
    names = set(zipfile.ZipFile(path).namelist())
    assert {"app.db", ".env", "manifest.json", "tls/ca.key", "tls/ca.crt", f"uploads/{doc}.txt"} <= names
    assert "server.log" not in names and not any(n.startswith("backups/") for n in names)
    m = backup.verify(path)
    assert m["counts"] == {"users": 2, "conversations": 1, "messages": 2, "documents": 1}


def test_backup_is_consistent_while_app_runs(populated):
    s, env, _ = populated
    app = create_app(s)  # holds the database open (WAL mode), like a running app
    app.state.db.create_conversation("x", "open while backing up", "m")
    path = backup.create_backup(s.data_dir, s.backup_dir, env)
    assert backup.verify(path)["counts"]["conversations"] == 2


def test_restore_round_trip(populated, tmp_path):
    s, env, doc = populated
    saved = backup.create_backup(s.data_dir, s.backup_dir, env)
    ca_before = (s.data_dir / "tls" / "ca.crt").read_bytes()

    # Things go wrong: a user is deleted, documents are lost, the CA is replaced, settings change.
    app = create_app(s)
    alice = app.state.db.get_user_by_name("alice")
    app.state.db.delete_user(alice["id"])
    app.state.db.close()  # release the file, as a stopped app would (required on Windows)
    for f in (s.data_dir / "uploads").iterdir():
        f.unlink()
    tls.create_ca(tls.files_for(s.data_dir), ["local"])
    env.write_text("LLM_API_KEY=changed\n")

    manifest = backup.restore_backup(saved, s.data_dir, env, with_env=False, safety_dir=s.backup_dir)
    assert manifest["counts"]["users"] == 2
    c = TestClient(create_app(s))
    assert c.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"}).status_code == 200
    assert (s.data_dir / "uploads" / f"{doc}.txt").read_bytes() == b"The Q3 budget is 48000."
    assert (s.data_dir / "tls" / "ca.crt").read_bytes() == ca_before   # staff devices stay trusted
    assert owner_only(s.data_dir / "tls" / "ca.key")
    assert env.read_text() == "LLM_API_KEY=changed\n"                  # .env only with with_env
    assert any("before-restore" in b.path.name for b in backup.list_backups(s.backup_dir))

    c.app.state.db.close()  # stop "the app" before restoring again (Windows can't replace open files)
    backup.restore_backup(saved, s.data_dir, env, with_env=True)
    assert env.read_text() == "LLM_API_KEY=secret\nDEFAULT_MODEL=m\n"
    assert list(tmp_path.glob(".env.bak-*"))                          # previous .env kept


def test_damaged_or_tampered_backups_are_refused(populated, tmp_path):
    s, env, _ = populated
    good = backup.create_backup(s.data_dir, s.backup_dir, env)

    bad = tmp_path / "osa-backup-tampered.zip"
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(bad, "w") as dst:
        for item in src.infolist():
            data = src.read(item)
            dst.writestr(item, b"evil" if item.filename == ".env" else data)
    with pytest.raises(backup.BackupError, match="Checksum mismatch"):
        backup.verify(bad)

    sneaky = tmp_path / "osa-backup-sneaky.zip"
    with zipfile.ZipFile(sneaky, "w") as z:
        z.writestr("../../etc/passwd", "x")
        z.writestr("manifest.json", json.dumps({"format": 1, "files": {
            "../../etc/passwd": {"sha256": "0", "size": 1}}}))
    with pytest.raises(backup.BackupError, match="Unsafe path"):
        backup.verify(sneaky)

    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"not a zip")
    with pytest.raises(backup.BackupError, match="not a valid backup"):
        backup.verify(junk)


def test_retention(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    dest = tmp_path / "b"
    for i in range(10):
        p = backup.create_backup(data, dest)
        os.utime(p, (1000 + i, 1000 + i))
    for i in range(5):
        p = backup.create_backup(data, dest, label="before-update")
        os.utime(p, (2000 + i, 2000 + i))
    backup.prune(dest, 4)
    names = [b.path.name for b in backup.list_backups(dest)]
    assert sum("before-" not in n for n in names) == 4 and sum("before-" in n for n in names) == 3


def test_cli(populated, tmp_path, monkeypatch, capsys):
    s, env, _ = populated
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(s.data_dir))
    assert cli.main(["backup", "--keep", "2"]) == 0
    assert "2 users, 1 chats, 1 documents" in capsys.readouterr().out
    assert cli.main(["backups"]) == 0
    listed = capsys.readouterr().out
    assert "osa-backup-" in listed
    file = backup.list_backups(s.backup_dir)[0].path

    monkeypatch.setattr(cli, "app_is_running", lambda st: True)
    assert cli.main(["restore", str(file), "--yes"]) == 1
    assert "Stop the app before restoring" in capsys.readouterr().err
    monkeypatch.setattr(cli, "app_is_running", lambda st: False)
    assert cli.main(["restore", str(file)]) == 1               # no terminal and no --yes: refuse
    assert cli.main(["restore", str(file), "--yes"]) == 0
    assert "Restored" in capsys.readouterr().out
    assert cli.main(["restore", str(tmp_path / "nope.zip"), "--yes"]) == 1


def test_doctor_backup_checks(tmp_path):
    s = settings(tmp_path)
    s.data_dir.mkdir(parents=True)
    down = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x")))

    def titles():
        return [t for _, t, _ in asyncio.run(doctor.run_checks(s, transport=down, generate=False)).lines]

    assert "No backups yet" in titles()
    p = backup.create_backup(s.data_dir, s.backup_dir)
    assert any(t.startswith("Last backup 2") for t in titles())
    os.utime(p, (time.time() - 5 * 86400,) * 2)
    assert any(t.startswith("Last backup is 5 days old") for t in titles())


def test_system_panel_shows_backups(populated):
    s, env, _ = populated
    backup.create_backup(s.data_dir, s.backup_dir, env)
    c = TestClient(create_app(s))
    c.post("/api/auth/login", json={"username": "boss", "password": "bosspass1"})
    info = c.get("/api/admin/system").json()["backups"]
    assert info["count"] == 1 and info["last"] and info["keep"] == 7
