"""Settings loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so we don't need python-dotenv. Real env vars win."""
    if not path.is_file():
        return
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")  # later lines win
    for key, value in values.items():
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_api_key: str
    default_model: str
    host: str
    port: int
    data_dir: Path
    auth_mode: str  # "none" | "local"
    session_hours: int
    max_concurrent_generations: int
    queue_timeout_seconds: float
    system_prompt: str
    # ---- document Q&A ----
    embed_model: str = "nomic-embed-text"
    rag_top_k: int = 5
    chunk_size: int = 1000
    chunk_overlap: int = 150
    max_upload_mb: int = 25
    # How many tokens the model can take in at once (match OLLAMA_CONTEXT_LENGTH).
    # Chat history is trimmed to fit; see app/context.py.
    context_tokens: int = 4096
    # Serve over HTTPS with a local certificate authority (see app/tls.py).
    https: bool = False
    # Extra names for the HTTPS certificate, e.g. "ai.office.lan" (comma-separated).
    tls_hostnames: tuple[str, ...] = ()
    # Where backups go (default: DATA_DIR/backups) and how many to keep.
    backup_dir_setting: str = ""
    backup_keep: int = 7
    # OCR for scanned PDFs and images (needs Tesseract; see app/ocr.py).
    ocr_mode: str = "auto"          # auto: use Tesseract if installed / off
    ocr_languages: str = "eng"      # Tesseract language codes, e.g. "eng+deu"
    ocr_tesseract: str = ""         # path to tesseract, if not on PATH
    ocr_max_pages: int = 300
    # Usage statistics for the admin dashboard (no message content is stored).
    usage_tracking: bool = True
    usage_days: int = 365

    @property
    def backup_dir(self) -> Path:
        return Path(self.backup_dir_setting) if self.backup_dir_setting else self.data_dir / "backups"
    # Name of the hardware profile chosen at setup (deploy/profiles/<name>); informational.
    hardware_profile: str = ""

    # Several model servers (comma-separated); empty = just llm_base_url.
    llm_base_urls_setting: tuple[str, ...] = ()

    @property
    def llm_base_urls(self) -> list[str]:
        return list(self.llm_base_urls_setting) or [self.llm_base_url]

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def auth_enabled(self) -> bool:
        return self.auth_mode == "local"


def load_settings(env_file: str | None = ".env") -> Settings:
    if env_file:
        _load_dotenv(Path(env_file))
    e = os.environ.get
    auth_mode = e("AUTH_MODE", "none").lower()
    if auth_mode not in ("none", "local"):
        raise ValueError(f"AUTH_MODE must be 'none' or 'local', got {auth_mode!r}")
    return Settings(
        llm_base_url=(e("LLM_BASE_URLS", "").split(",")[0].strip()
                      or e("LLM_BASE_URL", "http://localhost:11434/v1")).rstrip("/"),
        llm_base_urls_setting=tuple(u.strip().rstrip("/") for u in e("LLM_BASE_URLS", "").split(",") if u.strip()),
        llm_api_key=e("LLM_API_KEY", ""),
        default_model=e("DEFAULT_MODEL", "llama3.2:3b"),
        host=e("HOST", "127.0.0.1"),
        port=int(e("PORT", "8000")),
        data_dir=Path(e("DATA_DIR", "./data")),
        auth_mode=auth_mode,
        session_hours=int(e("SESSION_HOURS", "168")),
        max_concurrent_generations=max(1, int(e("MAX_CONCURRENT_GENERATIONS", "1"))),
        queue_timeout_seconds=float(e("QUEUE_TIMEOUT_SECONDS", "120")),
        system_prompt=e(
            "SYSTEM_PROMPT", "You are a helpful assistant running locally on this computer."
        ),
        embed_model=e("EMBED_MODEL", "nomic-embed-text"),
        rag_top_k=max(1, int(e("RAG_TOP_K", "5"))),
        chunk_size=max(200, int(e("CHUNK_SIZE", "1000"))),
        chunk_overlap=max(0, int(e("CHUNK_OVERLAP", "150"))),
        max_upload_mb=max(1, int(e("MAX_UPLOAD_MB", "25"))),
        context_tokens=max(1024, int(e("CONTEXT_TOKENS", "4096"))),
        https=e("HTTPS", "off").strip().lower() in ("on", "true", "1", "yes"),
        tls_hostnames=tuple(h.strip() for h in e("TLS_HOSTNAMES", "").split(",") if h.strip()),
        backup_dir_setting=e("BACKUP_DIR", ""),
        backup_keep=max(1, int(e("BACKUP_KEEP", "7"))),
        ocr_mode="off" if e("OCR", "auto").strip().lower() in ("off", "0", "false", "no") else "auto",
        ocr_languages=e("OCR_LANGUAGES", "eng").strip() or "eng",
        ocr_tesseract=e("OCR_TESSERACT", "").strip(),
        ocr_max_pages=max(1, int(e("OCR_MAX_PAGES", "300"))),
        usage_tracking=e("USAGE_TRACKING", "on").strip().lower() not in ("off", "0", "false", "no"),
        usage_days=max(1, int(e("USAGE_DAYS", "365"))),
        hardware_profile=e("HARDWARE_PROFILE", ""),
    )
