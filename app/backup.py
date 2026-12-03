"""Backups of everything the app stores, and restoring them.

    python -m app.cli backup                 # -> BACKUP_DIR/osa-backup-YYYYmmdd-HHMMSS.zip
    python -m app.cli restore FILE.zip       # app must be stopped; current state is backed up first

A backup is one .zip containing:
  app.db       users, sessions, chats, document index (copied with SQLite's online
               backup, so it's consistent even while the app is running)
  uploads/     the original uploaded documents
  tls/         the HTTPS certificate authority, so staff devices stay trusted
  .env         settings (restored only with --with-env)
  manifest.json  what's inside, with SHA-256 checksums, checked before restoring

Backups hold the CA key and any API keys in .env, so they are written readable
by their owner only. Keep a copy somewhere other than this computer (set
BACKUP_DIR to a NAS or USB disk) to survive a dead drive.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

PREFIX = "osa-backup-"
FORMAT = 1
# Never copied: other backups, logs, temporary files.
SKIP_DIRS = {"backups"}
SKIP_FILES = {"server.log", ".doctor-write-test", "app.db", "app.db-wal", "app.db-shm"}


class BackupError(Exception):
    pass


@dataclass
class BackupInfo:
    path: Path
    created: float
    size: int


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _counts(db_path: Path) -> dict[str, int]:
    out = {}
    with closing(sqlite3.connect(db_path)) as c:  # closed, not just committed (Windows)
        for table in ("users", "conversations", "messages", "documents"):
            try:
                out[table] = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                out[table] = 0
    return out


def _private_file(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        pass


def create_backup(data_dir: Path, dest_dir: Path, env_file: Path | None = None,
                  keep: int | None = None, label: str = "") -> Path:
    """Write a backup zip into dest_dir and return its path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"{PREFIX}{stamp}{('-' + label) if label else ''}.zip"
    target = dest_dir / name
    n = 1
    while target.exists():  # two backups in the same second
        target = dest_dir / name.replace(".zip", f"-{n}.zip")
        n += 1
    partial = target.with_suffix(".zip.part")

    with tempfile.TemporaryDirectory(prefix="osa-backup-") as tmp:
        files: list[tuple[str, Path]] = []
        db = data_dir / "app.db"
        if db.is_file():
            snapshot = Path(tmp) / "app.db"
            src = sqlite3.connect(db)
            dst = sqlite3.connect(snapshot)
            try:
                src.backup(dst)  # consistent copy, even while the app writes
            finally:
                dst.close()
                src.close()
            files.append(("app.db", snapshot))
        if data_dir.is_dir():
            for path in sorted(data_dir.rglob("*")):
                rel = path.relative_to(data_dir)
                if not path.is_file() or rel.parts[0] in SKIP_DIRS or path.name in SKIP_FILES \
                        or path.name.endswith(".part"):
                    continue
                files.append((rel.as_posix(), path))
        if env_file and env_file.is_file():
            files.append((".env", env_file))

        manifest = {
            "format": FORMAT,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "counts": _counts(files[0][1]) if files and files[0][0] == "app.db" else {},
            "files": {arc: {"sha256": _sha256(p), "size": p.stat().st_size} for arc, p in files},
        }
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as z:
                for arc, path in files:
                    z.write(path, arc)
                z.writestr("manifest.json", json.dumps(manifest, indent=2))
            _private_file(partial)
            os.replace(partial, target)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise

    if keep:
        prune(dest_dir, keep)
    return target


def list_backups(dest_dir: Path) -> list[BackupInfo]:
    if not dest_dir.is_dir():
        return []
    found = [BackupInfo(p, p.stat().st_mtime, p.stat().st_size)
             for p in dest_dir.glob(f"{PREFIX}*.zip") if p.is_file()]
    return sorted(found, key=lambda b: b.created, reverse=True)


def prune(dest_dir: Path, keep: int) -> list[Path]:
    """Delete the oldest scheduled/manual backups beyond `keep`. Safety backups
    made before a restore or update ("-before-...") are kept separately, newest 3."""
    removed = []
    regular = [b for b in list_backups(dest_dir) if "-before-" not in b.path.name]
    safety = [b for b in list_backups(dest_dir) if "-before-" in b.path.name]
    for b in regular[max(keep, 1):] + safety[3:]:
        b.path.unlink(missing_ok=True)
        removed.append(b.path)
    return removed


def read_manifest(backup: Path) -> dict:
    try:
        with zipfile.ZipFile(backup) as z:
            return json.loads(z.read("manifest.json"))
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError, OSError) as exc:
        raise BackupError(f"{backup} is not a valid backup: {exc}") from exc


def verify(backup: Path) -> dict:
    """Check every file against the manifest. Returns the manifest."""
    manifest = read_manifest(backup)
    if manifest.get("format") != FORMAT:
        raise BackupError(f"Unsupported backup format {manifest.get('format')!r}")
    with zipfile.ZipFile(backup) as z:
        names = set(z.namelist()) - {"manifest.json"}
        if names != set(manifest["files"]):
            raise BackupError("Backup contents don't match its manifest (incomplete or altered file)")
        for arc, meta in manifest["files"].items():
            if arc.startswith("/") or ".." in Path(arc).parts:
                raise BackupError(f"Unsafe path in backup: {arc}")
            h = hashlib.sha256()
            with z.open(arc) as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != meta["sha256"]:
                raise BackupError(f"Checksum mismatch for {arc}: the backup is damaged")
    return manifest


def restore_backup(backup: Path, data_dir: Path, env_file: Path | None = None,
                   with_env: bool = False, safety_dir: Path | None = None) -> dict:
    """Replace the app's data with the backup's. The app must not be running.
    A safety backup of the current state is written first. Returns the manifest."""
    manifest = verify(backup)
    if safety_dir is not None and (data_dir / "app.db").is_file():
        create_backup(data_dir, safety_dir, env_file, label="before-restore")

    with tempfile.TemporaryDirectory(prefix="osa-restore-", dir=data_dir.parent) as tmp:
        staging = Path(tmp)
        with zipfile.ZipFile(backup) as z:
            for arc in manifest["files"]:
                if arc == ".env":
                    continue
                out = staging / arc
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(arc) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            env_bytes = z.read(".env") if with_env and ".env" in manifest["files"] else None

        # Swap in: the database, uploads/ and tls/ are replaced as a whole.
        data_dir.mkdir(parents=True, exist_ok=True)
        for name in ("app.db-wal", "app.db-shm"):
            (data_dir / name).unlink(missing_ok=True)
        for sub in ("uploads", "tls"):
            if (data_dir / sub).exists():
                shutil.rmtree(data_dir / sub)
        for item in staging.iterdir():
            os.replace(item, data_dir / item.name)
        for key in (data_dir / "tls").glob("*.key"):
            _private_file(key)

    if env_bytes is not None and env_file is not None:
        if env_file.exists():
            shutil.copy(env_file, env_file.with_name(f"{env_file.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
        env_file.write_bytes(env_bytes)
        _private_file(env_file)
    return manifest
