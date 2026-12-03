"""OCR (text recognition) for scanned PDFs and images, using Tesseract.

Tesseract is a separate free program:
  Ubuntu/Debian:  sudo apt install tesseract-ocr        (other languages: tesseract-ocr-deu, ...)
  Windows:        https://github.com/UB-Mannheim/tesseract/wiki (installer)
  macOS:          brew install tesseract

When it's installed, the app finds it automatically (or set OCR_TESSERACT to its
path). PDF pages are rendered to images with pypdfium2 and read by Tesseract only
when they have no text of their own, so normal PDFs are never slowed down.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

RENDER_DPI = 300           # what Tesseract reads best
PAGE_TIMEOUT = 180         # seconds per page
MIN_TEXT_CHARS = 25        # fewer than this on a PDF page: treat it as scanned
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff"}

_WINDOWS_PATHS = [
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
]


class OcrError(RuntimeError):
    pass


@dataclass(frozen=True)
class OcrConfig:
    tesseract: str   # path to the tesseract executable
    languages: str   # e.g. "eng" or "eng+deu"
    max_pages: int = 300


def find_tesseract(setting: str = "") -> str | None:
    if setting:
        return setting if Path(setting).is_file() else shutil.which(setting)
    found = shutil.which("tesseract")
    if found:
        return found
    if platform.system() == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Tesseract-OCR" / "tesseract.exe"
        for candidate in [*_WINDOWS_PATHS, str(local)]:
            if Path(candidate).is_file():
                return candidate
    return None


def config_from_settings(mode: str, languages: str, tesseract_setting: str = "",
                         max_pages: int = 300) -> OcrConfig | None:
    """None when OCR is off, or 'auto' and Tesseract isn't installed."""
    if mode == "off":
        return None
    exe = find_tesseract(tesseract_setting)
    if not exe:
        return None
    return OcrConfig(exe, languages or "eng", max_pages)


def version(cfg: OcrConfig) -> str:
    out = subprocess.run([cfg.tesseract, "--version"], capture_output=True, text=True, timeout=20)
    first = (out.stdout or out.stderr).splitlines()
    return first[0].strip() if first else "tesseract"


def installed_languages(cfg: OcrConfig) -> set[str]:
    out = subprocess.run([cfg.tesseract, "--list-langs"], capture_output=True, text=True, timeout=20)
    lines = (out.stdout or out.stderr).splitlines()
    return {line.strip() for line in lines[1:] if line.strip()}


def read_image(cfg: OcrConfig, image: Path) -> str:
    try:
        out = subprocess.run(
            [cfg.tesseract, str(image), "stdout", "-l", cfg.languages],
            capture_output=True, text=True, timeout=PAGE_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise OcrError("Text recognition took too long on a page") from exc
    except OSError as exc:
        raise OcrError(f"Couldn't run Tesseract: {exc}") from exc
    if out.returncode != 0:
        detail = (out.stderr or "").strip().splitlines()
        raise OcrError(f"Tesseract failed: {detail[-1] if detail else out.returncode}")
    return out.stdout


def _write_pgm(pixels, path: Path) -> None:
    """Save a grayscale image as PGM, which Tesseract reads natively (no Pillow needed)."""
    import numpy as np

    gray = np.ascontiguousarray(pixels.reshape(pixels.shape[0], pixels.shape[1], -1)[:, :, 0], dtype=np.uint8)
    with open(path, "wb") as f:
        f.write(f"P5\n{gray.shape[1]} {gray.shape[0]}\n255\n".encode())
        f.write(gray.tobytes())


def read_pdf_pages(cfg: OcrConfig, pdf: Path, page_numbers: list[int]) -> dict[int, str]:
    """OCR the given 1-based page numbers of a PDF. Returns {page: text}."""
    import pypdfium2 as pdfium

    results: dict[int, str] = {}
    doc = pdfium.PdfDocument(str(pdf))
    try:
        with tempfile.TemporaryDirectory(prefix="osa-ocr-") as tmp:
            for n in page_numbers[: cfg.max_pages]:
                page = doc[n - 1]
                try:
                    bitmap = page.render(scale=RENDER_DPI / 72, grayscale=True)
                    image = Path(tmp) / f"page-{n}.pgm"
                    _write_pgm(bitmap.to_numpy(), image)
                finally:
                    page.close()
                results[n] = read_image(cfg, image)
                image.unlink(missing_ok=True)
    finally:
        doc.close()
    return results
