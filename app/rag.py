"""Document Q&A: indexing uploaded files and finding relevant excerpts.

Retrieval is *hybrid*:
  * keyword search (SQLite FTS5 / BM25): great for names, codes, exact terms
  * semantic search (local embedding model): finds passages that mean the
    same thing in different words
The two ranked lists are merged with Reciprocal Rank Fusion. If no embedding
model is available, keyword search alone still works.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import numpy as np

from .config import Settings
from .db import Database
from .documents import ParseError, chunk_pages, extract
from .ocr import config_from_settings as ocr_config
from .llm import LLMError

log = logging.getLogger(__name__)

EMBED_BATCH = 16
CANDIDATES = 30  # per retriever, before fusion
RRF_K = 60

_STOPWORDS = set(
    "a an and are as at be but by can could did do does for from had has have how i if in "
    "into is it its me my of on or our please should so tell than that the their them then "
    "there these they this to us was we were what when where which who why will with would "
    "you your about any all also".split()
)


def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 OR-query (user input never reaches
    FTS5 syntax directly)."""
    words = [w for w in re.findall(r"\w+", text.lower()) if w not in _STOPWORDS and len(w) > 1]
    seen = dict.fromkeys(words[:32])
    return " OR ".join(f'"{w}"' for w in seen)


def _prefixes(model: str) -> tuple[str, str]:
    """Some embedding models expect task prefixes on their input."""
    m = model.lower()
    if "nomic" in m:
        return "search_query: ", "search_document: "
    if "e5" in m:
        return "query: ", "passage: "
    return "", ""


def build_context_prompt(sources: list[dict]) -> str:
    blocks = []
    for s in sources:
        where = s["filename"] + (f", page {s['page']}" if s.get("page") else "")
        blocks.append(f"[{s['n']}] ({where})\n{s['text']}")
    return (
        "Answer the user's question using the document excerpts below. "
        "Cite the excerpts you rely on with their numbers in square brackets, like [1] or [2]. "
        "If the excerpts don't contain the answer, say so plainly instead of guessing.\n\n"
        + "\n\n---\n\n".join(blocks)
    )


class DocumentIndex:
    def __init__(self, db: Database, llm, settings: Settings):  # llm: ModelPool or LLMClient
        self.db, self.llm, self.settings = db, llm, settings
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        # doc_id -> (chunk ids, normalized embedding matrix); avoids re-reading
        # vectors from SQLite on every question.
        self._vectors: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._ingest_slot = asyncio.Semaphore(1)  # index one file at a time
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------ files
    def file_path(self, doc: dict) -> Path:
        return self.settings.upload_dir / f"{doc['id']}{doc['ext']}"

    def delete(self, doc: dict) -> None:
        self.db.delete_document(doc["id"])
        self._vectors.pop(doc["id"], None)
        self.file_path(doc).unlink(missing_ok=True)

    # ------------------------------------------------------------ indexing
    def schedule(self, doc_id: str) -> None:
        task = asyncio.create_task(self.ingest(doc_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def needs_reindex(self, doc: dict) -> str | None:
        """Why re-indexing would improve this document, or None."""
        s = self.settings
        if doc["status"] == "error":
            return "indexing failed"
        if doc["status"] != "ready":
            return None
        if s.embed_model and doc["embed_model"] != s.embed_model:
            return "indexed for keyword search only" if doc["embed_model"] is None \
                else f"indexed with an older embedding model ({doc['embed_model']})"
        if "couldn't be read" in (doc["note"] or "") and \
                ocr_config(s.ocr_mode, s.ocr_languages, s.ocr_tesseract, s.ocr_max_pages):
            return "has scanned pages that OCR can now read"
        return None

    def reindex(self, doc_id: str) -> None:
        self.db.update_document(doc_id, status="processing", note=None)
        self.schedule(doc_id)

    def resume_pending(self) -> None:
        """Re-queue documents left half-processed by a restart."""
        for doc in self.db.documents_with_status("processing"):
            self.schedule(doc["id"])

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def ingest(self, doc_id: str) -> None:
        async with self._ingest_slot:
            doc = self.db.get_document(doc_id)
            if not doc:
                return  # deleted while queued
            try:
                await self._ingest(doc)
            except ParseError as exc:
                self.db.update_document(doc_id, status="error", note=str(exc))
            except Exception as exc:  # never leave a document stuck "processing"
                log.exception("Indexing %s failed", doc_id)
                self.db.update_document(doc_id, status="error", note=f"Indexing failed: {exc}")

    async def _ingest(self, doc: dict) -> None:
        s = self.settings
        path = self.file_path(doc)
        ocr = ocr_config(s.ocr_mode, s.ocr_languages, s.ocr_tesseract, s.ocr_max_pages)
        got = await asyncio.to_thread(extract, path, doc["ext"], ocr)
        chunks = chunk_pages(got.pages, s.chunk_size, s.chunk_overlap)
        notes = []
        if got.ocr_pages:
            notes.append(f"Text read with OCR ({got.ocr_pages} page{'s' if got.ocr_pages != 1 else ''}).")
        if got.unread_pages:
            notes.append(f"{got.unread_pages} page{'s' if got.unread_pages != 1 else ''} looked scanned "
                         "and couldn't be read" + (" (OCR page limit)." if ocr else
                                                   ": install Tesseract for OCR, then re-index."))
        ids = self.db.replace_chunks(doc["id"], chunks)
        self._vectors.pop(doc["id"], None)

        embed_model = None
        if s.embed_model:
            try:
                _, doc_prefix = _prefixes(s.embed_model)
                for i in range(0, len(chunks), EMBED_BATCH):
                    batch = [doc_prefix + text for _, text in chunks[i : i + EMBED_BATCH]]
                    vecs = _normalize(np.asarray(await self.llm.embed(s.embed_model, batch)))
                    self.db.set_embeddings(
                        [(cid, v.tobytes()) for cid, v in zip(ids[i : i + EMBED_BATCH], vecs)]
                    )
                embed_model = s.embed_model
            except LLMError as exc:
                notes.append(f"Keyword search only. {exc}")
        if self.db.get_document(doc["id"]) is None:
            return  # deleted while indexing
        self.db.update_document(
            doc["id"], status="ready", note=" ".join(notes) or None, chunk_count=len(chunks),
            embed_model=embed_model,
        )

    # ------------------------------------------------------------ retrieval
    async def search(
        self, user_id: str, query: str, k: int | None = None, doc_ids: list[str] | None = None,
        workspace_id: str | None = None,
    ) -> list[dict]:
        k = k or self.settings.rag_top_k
        docs = self.db.searchable_documents(user_id, doc_ids, workspace_id)
        if not docs or not query.strip():
            return []
        rankings = [self.db.keyword_search(fts_query(query), [d["id"] for d in docs], CANDIDATES)]

        model = self.settings.embed_model
        vec_docs = [d["id"] for d in docs if model and d["embed_model"] == model]
        if vec_docs:
            try:
                q_prefix, _ = _prefixes(model)
                q = _normalize(np.asarray(await self.llm.embed(model, [q_prefix + query])))[0]
                rankings.append(self._vector_search(vec_docs, q))
            except LLMError as exc:
                log.warning("Semantic search unavailable, using keywords only: %s", exc)

        fused = _rrf(rankings)[:k]
        rows = self.db.get_chunks(fused)
        return [
            {
                "n": n,
                "document_id": rows[cid]["document_id"],
                "filename": rows[cid]["filename"],
                "page": rows[cid]["page"],
                "text": rows[cid]["text"],
            }
            for n, cid in enumerate((c for c in fused if c in rows), start=1)
        ]

    def _vector_search(self, doc_ids: list[str], q: np.ndarray) -> list[int]:
        all_ids, mats = [], []
        for did in doc_ids:
            if did not in self._vectors:
                rows = self.db.load_embeddings(did)
                ids = np.array([r["id"] for r in rows], dtype=np.int64)
                mat = (
                    np.vstack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
                    if rows
                    else np.zeros((0, q.shape[0]), dtype=np.float32)
                )
                self._vectors[did] = (ids, mat)
            ids, mat = self._vectors[did]
            if len(ids) and mat.shape[1] == q.shape[0]:
                all_ids.append(ids)
                mats.append(mat)
        if not mats:
            return []
        ids, mat = np.concatenate(all_ids), np.vstack(mats)
        scores = mat @ q
        top = np.argsort(-scores)[:CANDIDATES]
        return [int(ids[i]) for i in top]


def _normalize(m: np.ndarray) -> np.ndarray:
    m = np.atleast_2d(m).astype(np.float32)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


def _rrf(rankings: list[list[int]]) -> list[int]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, cid in enumerate(ranking):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
    return sorted(scores, key=scores.__getitem__, reverse=True)
