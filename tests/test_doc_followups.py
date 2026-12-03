"""Document Q&A follow-ups (#10): OCR, re-indexing, choosing which documents to search."""

import asyncio
import dataclasses
import io
import json
import struct
import zlib

import httpx
import pytest
from fastapi.testclient import TestClient

from app import doctor, ocr
from app.config import Settings
from app.main import create_app
from tests.test_documents import FakeServer, ask, make_pdf, upload, wait_ready

HAS_TESSERACT = ocr.find_tesseract() is not None
needs_ocr = pytest.mark.skipif(not HAS_TESSERACT, reason="Tesseract not installed")


def settings(tmp_path, **kw):
    base = dict(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="127.0.0.1",
                port=0, data_dir=tmp_path, auth_mode="none", session_hours=1,
                max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="t",
                embed_model="fake-embed", rag_top_k=3, chunk_size=300, chunk_overlap=50, max_upload_mb=5)
    base.update(kw)
    return Settings(**base)


def client(tmp_path, server=None, **kw):
    return TestClient(create_app(settings(tmp_path, **kw), transport=httpx.MockTransport(server or FakeServer())))


def scanned_pdf(pages_text):
    """A PDF whose pages are images only (no text layer), like a scanner produces."""
    import pypdfium2 as pdfium

    src = pdfium.PdfDocument(make_pdf(pages_text))
    out = pdfium.PdfDocument.new()
    for i in range(len(src)):
        bitmap = src[i].render(scale=3)
        image = pdfium.PdfImage.new(out)
        image.set_bitmap(bitmap)
        w, h = src[i].get_size()
        page = out.new_page(w, h)
        image.set_matrix(pdfium.PdfMatrix().scale(w, h))
        page.insert_obj(image)
        page.gen_content()
    buf = io.BytesIO()
    out.save(buf)
    return buf.getvalue()


def png_of_text(text):
    """A PNG photo-like image of some text (rendered via a PDF; written with zlib, no Pillow)."""
    import numpy as np
    import pypdfium2 as pdfium

    gray = pdfium.PdfDocument(make_pdf([text]))[0].render(scale=3, grayscale=True).to_numpy()
    gray = np.ascontiguousarray(gray.reshape(gray.shape[0], gray.shape[1], -1)[:, :, 0])
    h, w = gray.shape
    raw = b"".join(b"\x00" + gray[y].tobytes() for y in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ---------------------------------------------------------------- OCR

@needs_ocr
def test_scanned_pdf_is_read_with_ocr(tmp_path):
    with client(tmp_path) as c:
        doc = wait_ready(c, upload(c, "scan.pdf", scanned_pdf(["Invoice 4471 total due 1250 dollars",
                                                               "Delivery to warehouse B on Friday"])))
        assert doc["status"] == "ready", doc
        assert "OCR (2 pages)" in doc["note"]
        sources = next(e for e in ask(c, "invoice 4471 total") if e["type"] == "sources")["sources"]
        assert sources[0]["filename"] == "scan.pdf" and sources[0]["page"] == 1
        assert "1250" in sources[0]["snippet"]


@needs_ocr
def test_image_upload_is_read_with_ocr(tmp_path):
    with client(tmp_path) as c:
        doc = wait_ready(c, upload(c, "receipt.png", png_of_text("Receipt total 89 dollars paid by card")))
        assert doc["status"] == "ready" and "OCR" in doc["note"]
        sources = next(e for e in ask(c, "receipt total") if e["type"] == "sources")["sources"]
        assert "89" in sources[0]["snippet"]
        r = c.get(f"/api/documents/{doc['id']}/file")
        assert r.headers["content-type"] == "image/png"


def test_without_ocr(tmp_path):
    with client(tmp_path, ocr_mode="off") as c:
        doc = wait_ready(c, upload(c, "scan.pdf", scanned_pdf(["Invoice 4471 total due"])))
        assert doc["status"] == "error" and "Install Tesseract" in doc["note"]
        doc = wait_ready(c, upload(c, "photo.png", png_of_text("hello")))
        assert doc["status"] == "error" and "needs OCR" in doc["note"]

        # Mixed PDF: real text page + scanned page. Usable now; flagged once OCR is available.
        import pypdfium2 as pdfium
        mixed = pdfium.PdfDocument(make_pdf(["This page has a real text layer with enough words in it."]))
        mixed.import_pages(pdfium.PdfDocument(scanned_pdf(["Scanned appendix with totals"])))
        buf = io.BytesIO()
        mixed.save(buf)
        doc = wait_ready(c, upload(c, "mixed.pdf", buf.getvalue()))
        assert doc["status"] == "ready" and "1 page looked scanned" in doc["note"]
        assert doc["outdated"] is None  # nothing to gain yet: OCR is off

    if HAS_TESSERACT:  # same data, OCR now on: re-index is recommended, then reads the page
        with client(tmp_path) as c:
            doc = next(d for d in c.get("/api/documents").json() if d["filename"] == "mixed.pdf")
            assert doc["outdated"] == "has scanned pages that OCR can now read"
            c.post(f"/api/documents/{doc['id']}/reindex")
            doc = wait_ready(c, doc["id"])
            assert "OCR (1 page)" in doc["note"] and doc["outdated"] is None


# ---------------------------------------------------------------- re-indexing

def test_reindex_after_embedding_model_installed(tmp_path):
    with client(tmp_path, FakeServer(embeddings_work=False)) as c:
        doc = wait_ready(c, upload(c, "notes.txt", b"The vacation policy grants 25 days of leave."))
        assert not doc["semantic"] and doc["outdated"] == "indexed for keyword search only"

    with client(tmp_path, FakeServer(embeddings_work=True)) as c:   # embedding model now installed
        assert c.post("/api/documents/reindex", json={}).json() == {"count": 1}
        doc = wait_ready(c, doc["id"])
        assert doc["semantic"] and doc["outdated"] is None
        assert c.post("/api/documents/reindex", json={}).json() == {"count": 0}   # nothing left
        assert c.post("/api/documents/reindex", json={"only_outdated": False}).json() == {"count": 1}
        wait_ready(c, doc["id"])


def test_reindex_after_changing_embedding_model(tmp_path):
    with client(tmp_path) as c:
        doc = wait_ready(c, upload(c, "notes.txt", b"Some notes about the office."))
    with client(tmp_path, embed_model="other-embed") as c:
        doc = c.get("/api/documents").json()[0]
        assert doc["outdated"] == "indexed with an older embedding model (fake-embed)"
        info = c.get("/api/admin/system").json()["documents"]
        assert info["total"] == 1 and info["outdated"] == 1


def test_reindex_permissions(tmp_path):
    with client(tmp_path, auth_mode="local") as boss:
        boss.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
        boss.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
        shared = wait_ready(boss, upload(boss, "handbook.txt", b"Shared handbook text.", shared="true"))
        # Alice's requests share the app's event loop (the portal of `boss`), so background
        # indexing started by her uploads runs to completion. She signs in with a token.
        alice = TestClient(boss.app)
        alice.portal = boss.portal
        token = alice.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"}).json()["token"]
        alice.cookies.clear()
        alice.headers["Authorization"] = f"Bearer {token}"

        mine_id = alice.post("/api/documents", files={"file": ("mine.txt", b"Alice's own notes.")}).json()["id"]
        wait_ready(alice, mine_id)
        assert alice.post(f"/api/documents/{shared['id']}/reindex").status_code == 403
        assert alice.post(f"/api/documents/{mine_id}/reindex").status_code == 202
        wait_ready(alice, mine_id)
        # "re-index all" covers your own documents; admins cover everyone's
        assert alice.post("/api/documents/reindex", json={"only_outdated": False}).json() == {"count": 1}
        wait_ready(alice, mine_id)
        assert boss.post("/api/documents/reindex", json={"only_outdated": False}).json() == {"count": 2}
        wait_ready(boss, shared["id"])
        wait_ready(alice, mine_id)
        assert boss.post(f"/api/documents/{mine_id}/reindex").status_code == 404  # private to alice


# ---------------------------------------------------------------- choosing documents

def test_search_only_chosen_documents(tmp_path):
    with client(tmp_path) as c:
        a = wait_ready(c, upload(c, "budget.txt", b"The Q3 budget is 48000 dollars."))
        b = wait_ready(c, upload(c, "hiring.txt", b"The Q3 hiring cap is 3 people."))
        everywhere = next(e for e in ask(c, "Q3 budget hiring") if e["type"] == "sources")["sources"]
        assert {s["filename"] for s in everywhere} == {"budget.txt", "hiring.txt"}
        only_b = next(e for e in ask(c, "Q3 budget hiring", document_ids=[b["id"]])
                      if e["type"] == "sources")["sources"]
        assert {s["filename"] for s in only_b} == {"hiring.txt"}
        none = next(e for e in ask(c, "Q3 budget", document_ids=[]) if e["type"] == "sources")["sources"]
        assert none == []


# ---------------------------------------------------------------- doctor

def titles(s):
    down = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x")))
    return {t: st for st, t, _ in asyncio.run(doctor.run_checks(s, transport=down, generate=False)).lines}


def test_doctor_ocr_checks(tmp_path, monkeypatch):
    assert "OCR is turned off" in titles(settings(tmp_path, ocr_mode="off"))
    monkeypatch.setattr(ocr, "find_tesseract", lambda setting="": None)
    assert titles(settings(tmp_path))["OCR not installed: scanned PDFs and images can't be read"] == "warn"


@needs_ocr
def test_doctor_ocr_languages(tmp_path):
    t = titles(settings(tmp_path))
    assert any(k.startswith("OCR ready (tesseract") for k in t)
    t = titles(settings(tmp_path, ocr_languages="eng+xyz"))
    assert t["OCR language pack missing: xyz"] == "warn"
