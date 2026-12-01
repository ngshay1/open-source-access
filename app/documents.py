"""Extract text from uploaded files and split it into chunks for search.

Supported: PDF, Word (.docx), plain text, Markdown and CSV. Each extracted
"page" keeps its page number (PDFs only) so answers can cite e.g. "page 4".
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".markdown", ".csv"}

# Guard against "zip bombs": a .docx is a zip, refuse absurdly large XML inside.
_MAX_DOCX_XML_BYTES = 100 * 1024 * 1024
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class ParseError(ValueError):
    pass


Page = tuple[int | None, str]  # (page number or None, text)


def extract_text(path: Path, ext: str) -> list[Page]:
    ext = ext.lower()
    if ext == ".pdf":
        pages = _pdf(path)
    elif ext == ".docx":
        pages = [(None, _docx(path))]
    elif ext in SUPPORTED_EXTENSIONS:
        pages = [(None, path.read_bytes().decode("utf-8", errors="replace"))]
    else:
        raise ParseError(f"Unsupported file type: {ext}")
    pages = [(n, _clean(t)) for n, t in pages]
    pages = [(n, t) for n, t in pages if t]
    if not pages:
        hint = " It may be a scanned PDF; OCR isn't supported yet." if ext == ".pdf" else ""
        raise ParseError("No text could be extracted from this file." + hint)
    return pages


def _pdf(path: Path) -> list[Page]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ParseError("This PDF is password-protected.")
        return [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
    except ParseError:
        raise
    except (PdfReadError, ValueError, KeyError) as exc:
        raise ParseError(f"Couldn't read PDF: {exc}") from exc


def _docx(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > _MAX_DOCX_XML_BYTES:
                raise ParseError("Word document is too large.")
            root = ElementTree.fromstring(z.read(info))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise ParseError("Not a valid .docx file (old .doc files aren't supported).") from exc

    paragraphs = []
    for p in root.iter(f"{_W}p"):
        parts = []
        for el in p.iter():
            if el.tag == f"{_W}t" and el.text:
                parts.append(el.text)
            elif el.tag == f"{_W}tab":
                parts.append("\t")
            elif el.tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        paragraphs.append("".join(parts))
    return "\n\n".join(paragraphs)


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------- chunking

def chunk_pages(pages: list[Page], size: int = 1000, overlap: int = 150) -> list[Page]:
    """Split pages into ~`size`-character chunks on paragraph/sentence
    boundaries. Chunks never span pages, so citations stay accurate. Each chunk
    starts with the last ~`overlap` characters of the previous one so facts
    split across a boundary are still findable."""
    out: list[Page] = []
    for page, text in pages:
        pieces: list[str] = []
        for para in re.split(r"\n\s*\n", text):
            para = para.strip()
            if para:
                pieces.extend([para] if len(para) <= size else _split_long(para, size))
        buf = ""
        for piece in pieces:
            if buf and len(buf) + 2 + len(piece) > size:
                out.append((page, buf))
                buf = _tail(buf, overlap)
                buf = f"{buf}\n\n{piece}" if buf else piece
            else:
                buf = f"{buf}\n\n{piece}" if buf else piece
        if buf:
            out.append((page, buf))
    return out


def _split_long(text: str, size: int) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out, buf = [], ""
    for s in sentences:
        while len(s) > size:  # one enormous "sentence" (tables, URLs...)
            cut = s.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if buf:
                out.append(buf)
                buf = ""
            out.append(s[:cut].strip())
            s = s[cut:].strip()
        if buf and len(buf) + 1 + len(s) > size:
            out.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}" if buf else s
    if buf:
        out.append(buf)
    return out


def _tail(text: str, n: int) -> str:
    if n <= 0 or len(text) <= n:
        return ""  # tiny chunk: repeating all of it would just duplicate it
    tail = text[-n:]
    space = tail.find(" ")
    return tail[space + 1 :] if 0 <= space < len(tail) - 1 else tail
