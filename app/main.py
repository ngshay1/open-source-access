"""HTTP API + web UI for querying local open-source models."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, doctor, tls, usage, wizard
from .config import Settings, load_settings
from .db import LOCAL_USER_ID, Database
from .documents import SUPPORTED_EXTENSIONS
from .llm import LLMError
from .pool import ModelPool
from .context import estimate_tokens, fit
from .rag import DocumentIndex, build_context_prompt
from .ratelimit import LoginLimiter

STATIC_DIR = Path(__file__).parent / "static"
COOKIE = "osa_session"
LOCALHOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class NewUserBody(LoginBody):
    password: str = Field(min_length=8, max_length=256)
    is_admin: bool = False


class PasswordChangeBody(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class PasswordSetBody(BaseModel):
    password: str = Field(min_length=8, max_length=256)


class ChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=100_000)
    conversation_id: str | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    # Document Q&A: search the user's (and shared) documents for this question.
    use_documents: bool = False
    # Start a new chat in this workspace (its documents and instructions apply).
    workspace_id: str | None = None
    # Optionally restrict the search to these documents.
    document_ids: list[str] | None = None


class WorkspaceBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    instructions: str | None = Field(default=None, max_length=8000)
    member_ids: list[str] | None = None


class ReindexBody(BaseModel):
    only_outdated: bool = True


class CheckBody(BaseModel):
    speed_test: bool = False  # also time a short generation (briefly uses the model)


INLINE_TYPES = {".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8",
                ".md": "text/plain; charset=utf-8", ".markdown": "text/plain; charset=utf-8",
                ".csv": "text/plain; charset=utf-8",
                ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def create_app(
    settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or load_settings()
    db = Database(settings.db_path)
    llm = ModelPool(
        settings.llm_base_urls,
        settings.llm_api_key,
        settings.max_concurrent_generations,
        settings.queue_timeout_seconds,
        transport=transport,
    )
    index = DocumentIndex(db, llm, settings)
    limiter = LoginLimiter()
    # Checked against when a username doesn't exist, so a wrong username takes as
    # long as a wrong password (timing doesn't reveal which usernames exist).
    dummy_hash = auth.hash_password(auth.new_token())
    hardware: list[wizard.Hardware] = []  # detected once, on first use (may call nvidia-smi)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        index.resume_pending()
        db.prune_usage(time.time() - settings.usage_days * 86400)
        llm.start()  # background health checks of the model servers
        yield
        await llm.close()
        db.close()  # release the database file (Windows can't replace open files, e.g. on restore)

    app = FastAPI(title="Open Source Access", lifespan=lifespan)
    app.state.settings, app.state.db, app.state.llm, app.state.index = settings, db, llm, index
    app.state.limiter = limiter

    # ---------- auth helpers ----------
    def current_user(request: Request) -> dict:
        if not settings.auth_enabled:
            return {"id": LOCAL_USER_ID, "username": "local", "is_admin": True}
        token = request.cookies.get(COOKIE)
        header = request.headers.get("authorization", "")
        if not token and header.lower().startswith("bearer "):
            token = header[7:].strip()
        user = db.get_session_user(token) if token else None
        if not user:
            raise HTTPException(401, "Not logged in")
        return {"id": user["id"], "username": user["username"], "is_admin": bool(user["is_admin"])}

    def admin_user(user: dict = Depends(current_user)) -> dict:
        if not user["is_admin"]:
            raise HTTPException(403, "Admin only")
        return user

    def client_address(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def check_limit(username: str, request: Request) -> None:
        wait = limiter.retry_after(username, client_address(request))
        if wait is not None:
            minutes = max(1, round(wait / 60))
            raise HTTPException(
                429, f"Too many failed attempts. Try again in about {minutes} minute"
                     f"{'s' if minutes != 1 else ''}.",
                headers={"Retry-After": str(int(wait) + 1)},
            )

    def start_session(response: Response, user_id: str) -> str:
        token = auth.new_token()
        db.create_session(token, user_id, time.time() + settings.session_hours * 3600)
        response.set_cookie(
            COOKIE, token, httponly=True, samesite="strict", secure=settings.https,
            max_age=settings.session_hours * 3600,
        )
        return token

    # ---------- public ----------
    @app.get("/api/config")
    async def get_config():
        return {
            "auth_mode": settings.auth_mode,
            "default_model": settings.default_model,
            "needs_setup": settings.auth_enabled and db.count_users() == 0,
            "https": settings.https,
            "max_upload_mb": settings.max_upload_mb,
            "document_types": sorted(SUPPORTED_EXTENSIONS),
        }

    @app.get("/ca.crt")
    async def ca_certificate():
        """Public: staff install this once so browsers trust the app's HTTPS."""
        ca = tls.files_for(settings.data_dir).ca_cert
        if not settings.https or not ca.is_file():
            raise HTTPException(404, "HTTPS is not enabled")
        return FileResponse(ca, media_type="application/x-x509-ca-cert",
                            filename="open-source-access-ca.crt")

    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "model_server": await llm.health(),
            "queued_requests": llm.waiting,
        }

    # ---------- auth ----------
    @app.post("/api/auth/setup")
    async def setup(body: LoginBody, request: Request, response: Response):
        """Create the first admin. Only allowed from the PC itself, and only once."""
        if not settings.auth_enabled:
            raise HTTPException(400, "Auth is disabled (AUTH_MODE=none)")
        check_limit("(setup)", request)
        if db.count_users() > 0:
            limiter.failed("(setup)", client_address(request))
            raise HTTPException(409, "Already set up")
        if request.client and request.client.host not in LOCALHOSTS:
            limiter.failed("(setup)", client_address(request))
            raise HTTPException(
                403,
                "First-time setup must be done on the host PC, or run: "
                "python -m app.cli create-user <name> --admin",
            )
        if len(body.password) < 8:
            raise HTTPException(422, "Password must be at least 8 characters")
        uid = db.create_user(body.username, auth.hash_password(body.password), True)
        start_session(response, uid)
        return {"username": body.username, "is_admin": True}

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response):
        if not settings.auth_enabled:
            raise HTTPException(400, "Auth is disabled (AUTH_MODE=none)")
        check_limit(body.username, request)
        user = db.get_user_by_name(body.username)
        ok = auth.verify_password(body.password, user["password_hash"] if user else dummy_hash)
        if not (user and ok):
            limiter.failed(body.username, client_address(request))
            raise HTTPException(401, "Invalid username or password")
        limiter.succeeded(body.username, client_address(request))
        token = start_session(response, user["id"])
        return {"username": user["username"], "is_admin": bool(user["is_admin"]), "token": token}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response):
        token = request.cookies.get(COOKIE)
        if token:
            db.delete_session(token)
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(user: dict = Depends(current_user)):
        return user

    @app.post("/api/auth/password")
    async def change_password(body: PasswordChangeBody, request: Request, response: Response,
                              user: dict = Depends(current_user)):
        """Change your own password. Signs you out everywhere else."""
        if not settings.auth_enabled:
            raise HTTPException(400, "Auth is disabled (AUTH_MODE=none)")
        check_limit(user["username"], request)
        row = db.get_user(user["id"])
        if not auth.verify_password(body.current_password, row["password_hash"]):
            limiter.failed(user["username"], client_address(request))
            # 403, not 401: the web app treats 401 as "signed out"
            raise HTTPException(403, "Current password is wrong")
        db.update_password(user["id"], auth.hash_password(body.new_password))
        db.delete_user_sessions(user["id"])
        token = start_session(response, user["id"])  # stay signed in here
        return {"ok": True, "token": token}

    # ---------- admin: system status (read-only) ----------
    def tuning_values() -> dict[str, str]:
        return {
            "DEFAULT_MODEL": settings.default_model, "EMBED_MODEL": settings.embed_model,
            "MAX_CONCURRENT_GENERATIONS": str(settings.max_concurrent_generations),
            "QUEUE_TIMEOUT_SECONDS": f"{settings.queue_timeout_seconds:g}",
            "RAG_TOP_K": str(settings.rag_top_k), "CHUNK_SIZE": str(settings.chunk_size),
            "CHUNK_OVERLAP": str(settings.chunk_overlap), "MAX_UPLOAD_MB": str(settings.max_upload_mb),
            "CONTEXT_TOKENS": str(settings.context_tokens),
            "HARDWARE_PROFILE": settings.hardware_profile,
        }

    def document_status() -> dict:
        from . import ocr

        docs = db.all_documents()
        cfg = ocr.config_from_settings(settings.ocr_mode, settings.ocr_languages,
                                       settings.ocr_tesseract, settings.ocr_max_pages)
        return {"total": len(docs), "outdated": sum(1 for d in docs if index.needs_reindex(d)),
                "ocr": ocr.version(cfg) if cfg else None,
                "ocr_languages": settings.ocr_languages if cfg else None}

    def backup_status() -> dict:
        from . import backup

        found = backup.list_backups(settings.backup_dir)
        return {"dir": str(settings.backup_dir), "count": len(found),
                "last": found[0].created if found else None, "keep": settings.backup_keep}

    @app.get("/api/admin/usage")
    async def usage_summary(days: int = 30, _: dict = Depends(admin_user)):
        days = min(max(days, 1), settings.usage_days)
        rows = db.usage_since(time.time() - (days + 1) * 86400)
        return usage.summarize(rows, days) | {"tracking": settings.usage_tracking}

    @app.get("/api/admin/usage.csv")
    async def usage_csv(days: int = 30, _: dict = Depends(admin_user)):
        rows = db.usage_since(time.time() - min(max(days, 1), settings.usage_days) * 86400)
        return Response(usage.to_csv(rows), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="usage-{days}d.csv"'})

    @app.get("/api/admin/system")
    async def system_info(_: dict = Depends(admin_user)):
        if not hardware:
            hardware.append(await asyncio.to_thread(wizard.detect_hardware))
        hw = hardware[0]
        profiles = wizard.load_profiles()
        current = wizard.profile_in_use(tuning_values(), profiles)
        recommended = wizard.recommend_profile(hw, profiles)
        runtime = wizard.runtime_of(settings.llm_base_url)
        access = "this-pc" if settings.host in wizard.LOCAL_HOSTS else "network"
        gpu = await asyncio.to_thread(doctor.amd_gpu_memory)

        def describe(name):
            p = profiles.get(name)
            return {"name": name, "title": p.title, "summary": p.summary} if p else None

        return {
            "profile": describe(current),
            "profile_customized": current is None,
            "recommended": describe(recommended),
            "servers": llm.status(),
            "runtime": {"key": runtime,
                        "label": wizard.RUNTIMES.get(runtime, ("Custom server",))[0],
                        "url": settings.llm_base_url},
            "access": {"key": access, "label": wizard.ACCESS[access][0],
                       "host": settings.host, "port": settings.port},
            "models": {"chat": settings.default_model, "embedding": settings.embed_model or None},
            "https": ({"enabled": True, **(tls.describe(settings.data_dir) or {})}
                      if settings.https else {"enabled": False}),
            "performance": {"max_concurrent_generations": settings.max_concurrent_generations,
                            "queued_requests": llm.waiting, "rag_top_k": settings.rag_top_k,
                            "context_tokens": settings.context_tokens,
                            "max_upload_mb": settings.max_upload_mb},
            "hardware": {"description": hw.describe(), "cpu": hw.cpu,
                         "ram_gb": round(hw.ram / wizard.GB) if hw.ram else None,
                         "unified_memory": hw.unified,
                         "nvidia_vram_gb": round(hw.nvidia_vram / wizard.GB) if hw.nvidia_vram else None,
                         "amd_gpu_gb": round(sum(gpu) / wizard.GB) if gpu else None},
            "backups": backup_status(),
            "documents": document_status(),
            "how_to_change": "Re-run the installer (it asks again), or run: python -m app.cli setup "
                             "- then restart the app.",
        }

    @app.post("/api/admin/system/check")
    async def system_check(body: CheckBody, _: dict = Depends(admin_user)):
        report = await doctor.run_checks(settings, transport=transport, generate=body.speed_test)
        return {
            "checks": [{"status": st, "title": t, "detail": d} for st, t, d in report.lines],
            "failed": report.failed,
        }

    # ---------- admin ----------
    @app.get("/api/admin/users")
    async def list_users(_: dict = Depends(admin_user)):
        return db.list_users()

    @app.post("/api/admin/users", status_code=201)
    async def add_user(body: NewUserBody, _: dict = Depends(admin_user)):
        if db.get_user_by_name(body.username):
            raise HTTPException(409, "Username taken")
        uid = db.create_user(body.username, auth.hash_password(body.password), body.is_admin)
        return {"id": uid, "username": body.username, "is_admin": body.is_admin}

    @app.post("/api/admin/users/{user_id}/password")
    async def set_user_password(user_id: str, body: PasswordSetBody, _: dict = Depends(admin_user)):
        """Admin sets a new password for a user, e.g. a forgotten one. Signs them out everywhere."""
        if not db.get_user(user_id):
            raise HTTPException(404, "No such user")
        db.update_password(user_id, auth.hash_password(body.password))
        db.delete_user_sessions(user_id)
        return {"ok": True}

    @app.delete("/api/admin/users/{user_id}")
    async def remove_user(user_id: str, admin: dict = Depends(admin_user)):
        if user_id == admin["id"]:
            raise HTTPException(400, "You can't delete yourself")
        if not db.get_user(user_id):
            raise HTTPException(404, "No such user")
        for doc in db.owned_documents(user_id):
            index.delete(doc)
        db.delete_user(user_id)
        return {"ok": True}

    # ---------- workspaces ----------
    def workspace_out(w: dict, with_members: bool) -> dict:
        out = {"id": w["id"], "name": w["name"], "instructions": w["instructions"]}
        if with_members:
            names = {u["id"]: u["username"] for u in db.list_users()}
            out["members"] = [{"id": m, "username": names.get(m, "?")} for m in w["member_ids"]]
        return out

    @app.get("/api/workspaces")
    async def my_workspaces(user: dict = Depends(current_user)):
        return [workspace_out(w, False) for w in db.list_workspaces(user["id"])]

    @app.get("/api/admin/workspaces")
    async def all_workspaces(_: dict = Depends(admin_user)):
        return [workspace_out(w, True) for w in db.list_workspaces()]

    @app.post("/api/admin/workspaces", status_code=201)
    async def create_workspace(body: WorkspaceBody, _: dict = Depends(admin_user)):
        if not body.name or not body.name.strip():
            raise HTTPException(422, "A workspace needs a name")
        if any(w["name"].lower() == body.name.strip().lower() for w in db.list_workspaces()):
            raise HTTPException(409, "A workspace with that name exists")
        wid = db.create_workspace(body.name.strip(), body.instructions or "")
        if body.member_ids:
            db.set_workspace_members(wid, body.member_ids)
        return workspace_out(next(w for w in db.list_workspaces() if w["id"] == wid), True)

    @app.patch("/api/admin/workspaces/{wid}")
    async def update_workspace(wid: str, body: WorkspaceBody, _: dict = Depends(admin_user)):
        if not db.get_workspace(wid):
            raise HTTPException(404, "No such workspace")
        if body.name is not None:
            name = body.name.strip()
            if any(w["name"].lower() == name.lower() and w["id"] != wid for w in db.list_workspaces()):
                raise HTTPException(409, "A workspace with that name exists")
            db.update_workspace(wid, name=name)
        if body.instructions is not None:
            db.update_workspace(wid, instructions=body.instructions)
        if body.member_ids is not None:
            db.set_workspace_members(wid, body.member_ids)
        return workspace_out(next(w for w in db.list_workspaces() if w["id"] == wid), True)

    @app.delete("/api/admin/workspaces/{wid}")
    async def delete_workspace(wid: str, _: dict = Depends(admin_user)):
        if not db.get_workspace(wid):
            raise HTTPException(404, "No such workspace")
        db.delete_workspace(wid)  # its documents become private to their owners
        return {"ok": True}

    # ---------- models & conversations ----------
    @app.get("/api/models")
    async def models(_: dict = Depends(current_user)):
        try:
            return {"models": await llm.list_models(), "default": settings.default_model}
        except LLMError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get("/api/conversations")
    async def conversations(user: dict = Depends(current_user)):
        return db.list_conversations(user["id"])

    @app.get("/api/conversations/{cid}")
    async def conversation(cid: str, user: dict = Depends(current_user)):
        conv = db.get_conversation(user["id"], cid)
        if not conv:
            raise HTTPException(404, "Conversation not found")
        return conv

    @app.delete("/api/conversations/{cid}")
    async def delete_conversation(cid: str, user: dict = Depends(current_user)):
        if not db.delete_conversation(user["id"], cid):
            raise HTTPException(404, "Conversation not found")
        return {"ok": True}

    # ---------- documents ----------
    def visible_document(doc_id: str, user: dict) -> dict:
        doc = db.get_document(doc_id)
        if not doc or not db.can_see_document(user["id"], doc_id):
            raise HTTPException(404, "Document not found")
        return doc

    def public_doc(doc: dict, user: dict) -> dict:
        out = {k: doc[k] for k in ("id", "filename", "size", "status", "note",
                                   "chunk_count", "created_at")}
        out["shared"] = bool(doc["shared"])
        out["mine"] = doc["user_id"] == user["id"]
        out["semantic"] = doc["embed_model"] is not None
        out["outdated"] = index.needs_reindex(doc)
        ws = db.get_workspace(doc["workspace_id"]) if doc.get("workspace_id") else None
        out["workspace"] = {"id": ws["id"], "name": ws["name"]} if ws else None
        return out

    @app.get("/api/documents")
    async def list_documents(user: dict = Depends(current_user)):
        return [public_doc(d, user) for d in db.list_documents(user["id"])]

    @app.post("/api/documents", status_code=201)
    async def upload_document(
        file: UploadFile = File(...),
        shared: bool = Form(False),
        share: str = Form(""),  # "private" | "everyone" | a workspace id ("shared" is the old form)
        user: dict = Depends(current_user),
    ):
        filename = Path(file.filename or "upload").name[:200] or "upload"
        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise HTTPException(
                415, f"Unsupported file type. Allowed: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            )
        everyone = shared or share == "everyone"
        workspace_id = None
        if share not in ("", "private", "everyone"):
            if not db.get_workspace(share):
                raise HTTPException(404, "No such workspace")
            if not (user["is_admin"] or db.is_member(share, user["id"])):
                raise HTTPException(403, "You can only share with workspaces you belong to")
            workspace_id = share
        if everyone and settings.auth_enabled and not user["is_admin"]:
            raise HTTPException(403, "Only admins can share documents with everyone")
        limit = settings.max_upload_mb * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, f"File is larger than {settings.max_upload_mb} MB")
        if not data:
            raise HTTPException(422, "File is empty")
        doc_id = db.create_document(
            user["id"], filename, ext, len(data), everyone and settings.auth_enabled, workspace_id
        )
        doc = db.get_document(doc_id)
        index.file_path(doc).write_bytes(data)
        index.schedule(doc_id)
        return public_doc(doc, user)

    @app.post("/api/documents/{doc_id}/reindex", status_code=202)
    async def reindex_document(doc_id: str, user: dict = Depends(current_user)):
        """Read the stored file again, e.g. after installing an embedding model or OCR."""
        doc = visible_document(doc_id, user)
        if doc["user_id"] != user["id"] and not user["is_admin"]:
            raise HTTPException(403, "Only the owner or an admin can re-index this document")
        if doc["status"] == "processing":
            raise HTTPException(409, "Already being indexed")
        index.reindex(doc_id)
        return public_doc(db.get_document(doc_id), user)

    @app.post("/api/documents/reindex", status_code=202)
    async def reindex_documents(body: ReindexBody, user: dict = Depends(current_user)):
        """Re-index your documents (admins: everyone's). By default only those that would improve."""
        docs = db.all_documents() if user["is_admin"] else db.owned_documents(user["id"])
        todo = [d for d in docs if d["status"] != "processing"
                and (not body.only_outdated or index.needs_reindex(d))]
        for d in todo:
            index.reindex(d["id"])
        return {"count": len(todo)}

    @app.delete("/api/documents/{doc_id}")
    async def delete_document(doc_id: str, user: dict = Depends(current_user)):
        doc = visible_document(doc_id, user)
        if doc["user_id"] != user["id"] and not user["is_admin"]:
            raise HTTPException(403, "Only the owner or an admin can delete this document")
        index.delete(doc)
        return {"ok": True}

    @app.get("/api/documents/{doc_id}/file")
    async def document_file(doc_id: str, user: dict = Depends(current_user)):
        doc = visible_document(doc_id, user)
        path = index.file_path(doc)
        if not path.is_file():
            raise HTTPException(404, "File missing")
        inline = doc["ext"] in INLINE_TYPES
        return FileResponse(
            path,
            media_type=INLINE_TYPES.get(doc["ext"], "application/octet-stream"),
            filename=doc["filename"],
            content_disposition_type="inline" if inline else "attachment",
            # Text is served as text/plain + nosniff so it can never run as HTML.
            # (A CSP sandbox would also stop Chrome's built-in PDF viewer.)
            headers={"X-Content-Type-Options": "nosniff"}
            | ({} if doc["ext"] == ".pdf" else {"Content-Security-Policy": "sandbox"}),
        )

    # ---------- chat (streams Server-Sent Events) ----------
    def record_usage(user, model, status, used_documents, messages, parts, thinking, timings,
                     started, first_output) -> None:
        """One usage row per answer (no content). Token counts are exact when the server
        reports them, otherwise estimated from the text."""
        reported = timings.get("usage") or {}
        exact = isinstance(reported.get("completion_tokens"), int)
        prompt = reported["prompt_tokens"] if exact and isinstance(reported.get("prompt_tokens"), int) \
            else sum(estimate_tokens(m["content"]) for m in messages)
        def est(texts: list[str]) -> int:
            return estimate_tokens("".join(texts)) if texts else 0

        completion = reported["completion_tokens"] if exact else est(parts) + est(thinking)
        ms = lambda t: int((t - started) * 1000)  # noqa: E731
        try:
            db.add_usage(created_at=time.time(), user_id=user["id"], username=user["username"],
                         model=model, status=status, used_documents=int(bool(used_documents)),
                         prompt_tokens=prompt, completion_tokens=max(0, completion),
                         tokens_exact=int(exact), queue_wait_ms=int(timings.get("queued_s", 0) * 1000),
                         first_token_ms=ms(first_output) if first_output else None,
                         duration_ms=ms(time.perf_counter()))
        except Exception:  # statistics must never break chatting
            logging.getLogger(__name__).exception("Couldn't record usage")

    @app.post("/api/chat")
    async def chat(body: ChatBody, user: dict = Depends(current_user)):
        if body.conversation_id:
            conv = db.get_conversation(user["id"], body.conversation_id)
            if not conv:
                raise HTTPException(404, "Conversation not found")
            cid, model = conv["id"], body.model or conv["model"]
            history = [{"role": m["role"], "content": m["content"]} for m in conv["messages"]]
            workspace_id = conv.get("workspace_id")
        else:
            model = body.model or settings.default_model
            title = body.message.strip().splitlines()[0][:60]
            workspace_id = body.workspace_id
            if workspace_id and not db.is_member(workspace_id, user["id"]):
                raise HTTPException(403, "You're not a member of that workspace")
            cid, history = db.create_conversation(user["id"], title, model, workspace_id), []
        # A workspace adds its documents and instructions, while the person is still a member.
        workspace = db.get_workspace(workspace_id) if workspace_id and db.is_member(workspace_id, user["id"]) \
            else None
        system_prompt = settings.system_prompt
        if workspace and workspace["instructions"].strip():
            system_prompt += f"\n\nInstructions for the {workspace['name']} workspace:\n{workspace['instructions'].strip()}"

        db.add_message(cid, "user", body.message)

        sources: list[dict] = []
        if body.use_documents:
            # Include the previous question so follow-ups ("and for 2024?") still
            # find the right passages.
            prev = [m["content"] for m in history if m["role"] == "user"][-1:]
            sources = await index.search(
                user["id"], "\n".join([*prev, body.message]), doc_ids=body.document_ids,
                workspace_id=workspace["id"] if workspace else None,
            )

        def sources_prompt(kept: list[dict]) -> str:
            if kept:
                return build_context_prompt(kept)
            return ("The user asked you to answer from their documents, but no relevant "
                    "excerpts were found. Say so, then answer from general knowledge if you can, "
                    "making clear it isn't from their documents.")

        # Fit everything into the model's context window (drops old turns first).
        fitted = fit(
            system_prompt=system_prompt, history=history, question=body.message,
            sources=sources, build_sources_prompt=sources_prompt if body.use_documents else None,
            context_tokens=settings.context_tokens,
        )
        messages = fitted.messages
        public_sources = [
            {k: s[k] for k in ("n", "document_id", "filename", "page")} | {"snippet": s["text"][:300]}
            for s in fitted.sources
        ]
        options = {"temperature": body.temperature} if body.temperature is not None else {}

        def sse(obj: dict) -> str:
            return f"data: {json.dumps(obj)}\n\n"

        async def events():
            yield sse({"type": "meta", "conversation_id": cid, "model": model,
                       "history_dropped": fitted.history_dropped})
            if body.use_documents:
                yield sse({"type": "sources", "sources": public_sources})
            parts: list[str] = []
            thinking: list[str] = []
            timings: dict = {}
            started = time.perf_counter()
            first_output = None
            status = "stopped"  # until it finishes or fails (a closed connection = Stop)
            try:
                async for kind, text in llm.stream_chat(model, messages, timings=timings, **options):
                    if first_output is None:
                        first_output = time.perf_counter()
                    if kind == "reasoning":
                        # Shown live, but not saved or sent back to the model later.
                        thinking.append(text)
                        yield sse({"type": "reasoning", "text": text})
                        continue
                    parts.append(text)
                    yield sse({"type": "token", "text": text})
                status = "ok"
                yield sse({"type": "done"})
            except LLMError as exc:
                status = "error"
                yield sse({"type": "error", "message": str(exc)})
            finally:
                # Save whatever was generated, even if the user stopped early.
                if parts:
                    db.add_message(cid, "assistant", "".join(parts), public_sources or None)
                if settings.usage_tracking:
                    record_usage(user, model, status, body.use_documents, messages, parts, thinking,
                                 timings, started, first_output)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---------- web UI ----------
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    async def home():
        return FileResponse(STATIC_DIR / "index.html")

    return app


def _redirect_output(path: Path) -> None:
    """Send stdout/stderr (and so uvicorn's logs) to a file. Needed when running
    in the background on Windows (pythonw.exe has no console at all)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(path, "a", buffering=1, encoding="utf-8")  # line-buffered
    sys.stdout = sys.stderr = stream


def run() -> None:
    import uvicorn

    s = load_settings()
    log_file = os.environ.get("LOG_FILE")
    if log_file or sys.stderr is None:
        _redirect_output(Path(log_file) if log_file else s.data_dir / "server.log")
    if s.host not in ("127.0.0.1", "localhost", "::1") and not s.auth_enabled:
        print("WARNING: listening on the network with AUTH_MODE=none. "
              "Anyone on your network can use this. Set AUTH_MODE=local.")
    ssl = {}
    if s.https:
        files = tls.ensure_certificates(s.data_dir, list(s.tls_hostnames))
        ssl = {"ssl_certfile": str(files.cert), "ssl_keyfile": str(files.key)}
    elif s.host not in ("127.0.0.1", "localhost", "::1"):
        print("Note: office-network access without HTTPS; logins cross the network unencrypted. "
              "Set HTTPS=on (or re-run setup).")
    uvicorn.run(create_app(s), host=s.host, port=s.port, **ssl)


if __name__ == "__main__":
    run()
