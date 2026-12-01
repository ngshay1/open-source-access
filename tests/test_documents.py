import hashlib
import io
import json
import re
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.documents import ParseError, chunk_pages, extract_text
from app.main import create_app
from app.rag import fts_query

DIM = 64
SYNONYMS = {"vacation": "leave", "holiday": "leave", "pto": "leave", "days": "day"}


def fake_embed(text: str) -> list[float]:
    """Bag-of-words hashing 'embedding' with a few synonyms, so semantic
    search behaves meaningfully in tests."""
    v = [0.0] * DIM
    for w in re.findall(r"[a-z]+", text.lower()):
        w = SYNONYMS.get(w, w)
        v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
    return v


class FakeServer:
    def __init__(self, embeddings_work=True):
        self.embeddings_work = embeddings_work
        self.chat_requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "llama3.2:3b"}]})
        if path.endswith("/embeddings"):
            if not self.embeddings_work:
                return httpx.Response(404, json={"error": "model not found"})
            inputs = json.loads(request.content)["input"]
            return httpx.Response(200, json={"data": [
                {"index": i, "embedding": fake_embed(t)} for i, t in enumerate(inputs)]})
        if path.endswith("/chat/completions"):
            self.chat_requests.append(json.loads(request.content))
            sse = f"data: {json.dumps({'choices': [{'delta': {'content': 'Answer [1]'}}]})}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)


def make_client(tmp_path, server, auth_mode="none") -> TestClient:
    settings = Settings(
        llm_base_url="http://fake/v1", llm_api_key="", default_model="llama3.2:3b",
        host="127.0.0.1", port=0, data_dir=tmp_path, auth_mode=auth_mode,
        session_hours=1, max_concurrent_generations=1, queue_timeout_seconds=5,
        system_prompt="test", embed_model="fake-embed", rag_top_k=3, chunk_size=300,
        chunk_overlap=50, max_upload_mb=1,
    )
    return TestClient(create_app(settings, transport=httpx.MockTransport(server)))


def upload(c, name, data, **form):
    r = c.post("/api/documents", files={"file": (name, data)}, data=form)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def wait_ready(c, doc_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        doc = next(d for d in c.get("/api/documents").json() if d["id"] == doc_id)
        if doc["status"] != "processing":
            return doc
        time.sleep(0.05)
    raise AssertionError("document never finished indexing")


def ask(c, message, **extra):
    r = c.post("/api/chat", json={"message": message, "use_documents": True, **extra})
    return [json.loads(l[5:]) for l in r.text.split("\n\n") if l.startswith("data:")]


def make_pdf(pages: list[str]) -> bytes:
    """Build a minimal valid PDF with one line of text per page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None,
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream.decode()}\nendstream")
        content_id = len(objs)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n{body}\nendobj\n".encode())
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_docx(paragraphs: list[str]) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


HANDBOOK = """Employee Handbook

Annual leave: full-time staff receive 25 days of paid leave per year. Unused leave can be carried over up to 5 days.

Expenses: submit receipts within 30 days using form EXP-7. Meals are reimbursed up to 40 dollars per day.

Security: badges must be worn at all times. Report lost badges to facilities immediately."""


# ------------------------------------------------------------------ parsing

def test_pdf_pages_are_extracted(tmp_path):
    p = tmp_path / "a.pdf"
    p.write_bytes(make_pdf(["Revenue grew in Q1", "Headcount is 42 people"]))
    assert extract_text(p, ".pdf") == [(1, "Revenue grew in Q1"), (2, "Headcount is 42 people")]


def test_docx_paragraphs_are_extracted(tmp_path):
    p = tmp_path / "a.docx"
    p.write_bytes(make_docx(["Title", "Body text here"]))
    assert extract_text(p, ".docx") == [(None, "Title\n\nBody text here")]


def test_bad_files_raise_parse_error(tmp_path):
    p = tmp_path / "a.docx"
    p.write_bytes(b"not a zip")
    with pytest.raises(ParseError):
        extract_text(p, ".docx")
    e = tmp_path / "e.txt"
    e.write_text("   \n\n ")
    with pytest.raises(ParseError):
        extract_text(e, ".txt")


def test_chunking_respects_size_pages_and_overlap():
    text = "\n\n".join(f"Paragraph {i}. " + "word " * 40 for i in range(10))
    chunks = chunk_pages([(1, text), (2, "Short page.")], size=300, overlap=50)
    assert all(len(t) <= 360 for _, t in chunks)
    assert chunks[-1] == (2, "Short page.")
    assert {p for p, _ in chunks[:-1]} == {1}
    joined = " ".join(t for _, t in chunks)
    assert all(f"Paragraph {i}." in joined for i in range(10))
    # one giant unbroken paragraph still gets split
    assert len(chunk_pages([(None, "x" * 2000)], size=300)) >= 7


def test_fts_query_is_sanitized():
    assert fts_query('What is "the" policy? DROP TABLE; NEAR(') == '"policy" OR "drop" OR "table" OR "near"'
    assert fts_query("the a of") == ""


# ------------------------------------------------------------------ end to end

def test_upload_ask_and_cite(tmp_path):
    server = FakeServer()
    with make_client(tmp_path, server) as c:
        doc_id = upload(c, "handbook.txt", HANDBOOK.encode())
        doc = wait_ready(c, doc_id)
        assert doc["status"] == "ready" and doc["semantic"] and doc["chunk_count"] >= 2

        events = ask(c, "How much vacation do I get?")  # "vacation" only matches semantically
        sources = next(e for e in events if e["type"] == "sources")["sources"]
        assert sources[0]["filename"] == "handbook.txt"
        assert "25 days" in sources[0]["snippet"]

        prompt = server.chat_requests[-1]["messages"]
        assert prompt[-1] == {"role": "user", "content": "How much vacation do I get?"}
        assert "25 days" in prompt[-2]["content"] and "[1]" in prompt[-2]["content"]

        # sources are saved with the answer
        cid = events[0]["conversation_id"]
        msgs = c.get(f"/api/conversations/{cid}").json()["messages"]
        assert msgs[1]["sources"][0]["document_id"] == doc_id

        # keyword-only match on an exact code
        events = ask(c, "Which form is EXP-7?")
        sources = next(e for e in events if e["type"] == "sources")["sources"]
        assert "EXP-7" in sources[0]["snippet"]

        # original file can be opened from a citation
        r = c.get(f"/api/documents/{doc_id}/file")
        assert r.status_code == 200 and r.text == HANDBOOK
        assert r.headers["x-content-type-options"] == "nosniff"


def test_pdf_citations_include_page(tmp_path):
    with make_client(tmp_path, FakeServer()) as c:
        doc_id = upload(c, "report.pdf", make_pdf(["Intro and contents", "Headcount is 42 people"]))
        assert wait_ready(c, doc_id)["status"] == "ready"
        sources = next(e for e in ask(c, "What is the headcount?") if e["type"] == "sources")["sources"]
        assert (sources[0]["filename"], sources[0]["page"]) == ("report.pdf", 2)
        assert c.get(f"/api/documents/{doc_id}/file").headers["content-type"] == "application/pdf"


def test_without_documents_flag_no_retrieval(tmp_path):
    server = FakeServer()
    with make_client(tmp_path, server) as c:
        wait_ready(c, upload(c, "handbook.txt", HANDBOOK.encode()))
        r = c.post("/api/chat", json={"message": "How much leave?"})
        assert '"sources"' not in r.text
        assert len(server.chat_requests[-1]["messages"]) == 2


def test_keyword_fallback_when_no_embedding_model(tmp_path):
    with make_client(tmp_path, FakeServer(embeddings_work=False)) as c:
        doc = wait_ready(c, upload(c, "handbook.txt", HANDBOOK.encode()))
        assert doc["status"] == "ready" and not doc["semantic"]
        assert "Keyword search only" in doc["note"]
        sources = next(e for e in ask(c, "badges lost?") if e["type"] == "sources")["sources"]
        assert "badges" in sources[0]["snippet"]


def test_no_matches_tells_model(tmp_path):
    server = FakeServer(embeddings_work=False)
    with make_client(tmp_path, server) as c:
        wait_ready(c, upload(c, "handbook.txt", HANDBOOK.encode()))
        events = ask(c, "quantum chromodynamics")
        assert next(e for e in events if e["type"] == "sources")["sources"] == []
        assert "no relevant" in server.chat_requests[-1]["messages"][-2]["content"]


def test_upload_validation(tmp_path):
    with make_client(tmp_path, FakeServer()) as c:
        assert c.post("/api/documents", files={"file": ("x.exe", b"MZ")}).status_code == 415
        assert c.post("/api/documents", files={"file": ("x.txt", b"")}).status_code == 422
        big = b"a" * (1024 * 1024 + 1)
        assert c.post("/api/documents", files={"file": ("x.txt", big)}).status_code == 413
        bad = upload(c, "broken.pdf", b"%PDF-garbage")
        doc = wait_ready(c, bad)
        assert doc["status"] == "error" and doc["note"]


def test_delete_document_removes_it_from_search(tmp_path):
    with make_client(tmp_path, FakeServer()) as c:
        doc_id = upload(c, "handbook.txt", HANDBOOK.encode())
        wait_ready(c, doc_id)
        assert c.delete(f"/api/documents/{doc_id}").status_code == 200
        assert c.get("/api/documents").json() == []
        assert c.get(f"/api/documents/{doc_id}/file").status_code == 404
        assert next(e for e in ask(c, "badges") if e["type"] == "sources")["sources"] == []
        assert list((tmp_path / "uploads").iterdir()) == []


def test_private_and_shared_documents(tmp_path):
    server = FakeServer()
    with make_client(tmp_path, server, "local") as admin:
        admin.post("/api/auth/setup", json={"username": "boss", "password": "password123"})
        admin.post("/api/admin/users", json={"username": "alice", "password": "alicepass1"})
        private = upload(admin, "salaries.txt", b"Secret salary bands: level 5 earns a lot.")
        shared = upload(admin, "handbook.txt", HANDBOOK.encode(), shared="true")
        wait_ready(admin, private)
        wait_ready(admin, shared)

        with make_client(tmp_path, server, "local") as alice:
            alice.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"})
            names = {d["filename"] for d in alice.get("/api/documents").json()}
            assert names == {"handbook.txt"}
            assert alice.get(f"/api/documents/{private}/file").status_code == 404
            found = next(e for e in ask(alice, "salary bands level") if e["type"] == "sources")
            assert all(s["filename"] != "salaries.txt" for s in found["sources"])
            # non-admins can't share or delete shared docs
            r = alice.post("/api/documents", files={"file": ("a.txt", b"hi")}, data={"shared": "true"})
            assert r.status_code == 403
            assert alice.delete(f"/api/documents/{shared}").status_code == 403
            # but can upload and search their own
            mine = upload(alice, "notes.txt", b"Alice's project codename is BLUEBIRD.")
            wait_ready(alice, mine)
            found = next(e for e in ask(alice, "project codename") if e["type"] == "sources")
            assert found["sources"][0]["filename"] == "notes.txt"

        # admin can't see Alice's private notes
        assert "notes.txt" not in {d["filename"] for d in admin.get("/api/documents").json()}
