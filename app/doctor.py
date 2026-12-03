"""`python -m app.cli doctor`: check that this machine is ready to run the app.

Checks the settings, the model server, the chat and embedding models (with a
real generation to measure speed), the data folder, and the hardware. Run it
on the actual AI PC after installing; it prints what to fix.
"""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .llm import LLMError
from .pool import ModelPool

GB = 1024**3


@dataclass
class Report:
    lines: list[tuple[str, str, str]] = field(default_factory=list)  # (status, title, detail)

    def ok(self, title: str, detail: str = "") -> None:
        self.lines.append(("ok", title, detail))

    def warn(self, title: str, detail: str = "") -> None:
        self.lines.append(("warn", title, detail))

    def fail(self, title: str, detail: str = "") -> None:
        self.lines.append(("FAIL", title, detail))

    def info(self, title: str, detail: str = "") -> None:
        self.lines.append(("info", title, detail))

    @property
    def failed(self) -> bool:
        return any(s == "FAIL" for s, _, _ in self.lines)

    def render(self) -> str:
        # Plain ASCII so it prints fine in any Windows console.
        out = []
        for status, title, detail in self.lines:
            out.append(f"[{status:>4}] {title}")
            for line in detail.splitlines():
                out.append(f"       {line}")
        n_fail = sum(s == "FAIL" for s, _, _ in self.lines)
        n_warn = sum(s == "warn" for s, _, _ in self.lines)
        out.append("")
        out.append("All checks passed." if not (n_fail or n_warn)
                   else f"{n_fail} problem(s), {n_warn} warning(s).")
        return "\n".join(out)


# ------------------------------------------------------------------ hardware

def cpu_name() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    if platform.system() == "Windows":
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                 r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        except OSError:
            pass
    return platform.processor() or "unknown"


def total_ram() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    if platform.system() == "Windows":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(m)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return int(m.ullTotalPhys)
    return None


def amd_gpu_memory(sys_drm: Path = Path("/sys/class/drm")) -> tuple[int, int] | None:
    """(dedicated VRAM, GTT) bytes for an AMD GPU on Linux. On Strix Halo the GPU
    can use both: VRAM is what the BIOS reserves, GTT is shared system memory."""
    best = None
    for card in sorted(sys_drm.glob("card[0-9]*")):
        dev = card / "device"
        try:
            vram = int((dev / "mem_info_vram_total").read_text())
            gtt = int((dev / "mem_info_gtt_total").read_text())
        except (OSError, ValueError):
            continue
        if best is None or vram + gtt > sum(best):
            best = (vram, gtt)
    return best


def is_strix_halo(cpu: str) -> bool:
    return "ryzen ai max" in cpu.lower()


# ------------------------------------------------------------------ checks

def _port_in_use(host: str, port: int) -> bool:
    check = "127.0.0.1" if host in ("0.0.0.0", "", "localhost") else host
    with socket.socket(socket.AF_INET6 if ":" in check else socket.AF_INET) as s:
        s.settimeout(1)
        return s.connect_ex((check.strip("[]"), port)) == 0


async def _check_port(s: Settings, r: Report, transport) -> None:
    if not _port_in_use(s.host, s.port):
        r.ok(f"Port {s.port} is free for the app")
        return
    check = "127.0.0.1" if s.host in ("0.0.0.0", "", "localhost") else s.host
    scheme = "https" if s.https else "http"
    try:
        # Only asks "is this our app?" on this PC, so certificate checks aren't needed here.
        async with httpx.AsyncClient(timeout=3, transport=transport, verify=False, trust_env=False) as c:
            body = (await c.get(f"{scheme}://{check}:{s.port}/api/config")).json()
        if "auth_mode" in body:
            r.ok(f"The app is already running on port {s.port}")
            return
    except (httpx.HTTPError, ValueError):
        pass
    r.fail(f"Port {s.port} is used by another program",
           "Set PORT=8080 (or another free port) in .env.")


async def run_checks(s: Settings, transport: httpx.AsyncBaseTransport | None = None,
                     generate: bool = True, port_transport=None) -> Report:
    r = Report()

    # ---- settings
    r.info("Settings", f"hardware profile {s.hardware_profile or '(not set)'}\nmodel server{'s' if len(s.llm_base_urls) > 1 else ''} {', '.join(s.llm_base_urls)}\nchat model {s.default_model}, "
                       f"embedding model {s.embed_model or '(none: keyword search only)'}\n"
                       f"app on {s.host}:{s.port}, AUTH_MODE={s.auth_mode}, "
                       f"{s.max_concurrent_generations} generation(s) at once, context {s.context_tokens} tokens")
    if s.host not in ("127.0.0.1", "localhost", "::1") and not s.auth_enabled:
        r.warn("Network access without login",
               "HOST lets other PCs connect but AUTH_MODE=none. Set AUTH_MODE=local.")
    if s.https:
        from . import tls

        info = tls.describe(s.data_dir)
        if info:
            r.ok(f"HTTPS certificate valid until {info['expires']}",
                 f"covers {', '.join(info['names'])}\nstaff devices install /ca.crt once")
        else:
            r.info("HTTPS certificate not created yet", "It is created when the app starts.")
    elif s.host not in ("127.0.0.1", "localhost", "::1"):
        r.warn("Office-network access without HTTPS",
               "Logins and chats cross the network unencrypted. Set HTTPS=on "
               "(or re-run the installer and answer yes to HTTPS).")
    url = urlsplit(s.llm_base_url)
    if url.hostname in ("localhost", "127.0.0.1", "::1") and url.port == s.port:
        r.fail("LLM_BASE_URL points at this app's own port",
               f"The model server and this app can't both use port {s.port}. "
               "Change PORT in .env (e.g. PORT=8080).")
    await _check_port(s, r, port_transport)

    # ---- data folder
    try:
        s.data_dir.mkdir(parents=True, exist_ok=True)
        probe = s.data_dir / ".doctor-write-test"
        probe.write_text("ok")
        probe.unlink()
        free = shutil.disk_usage(s.data_dir).free
        (r.ok if free > 5 * GB else r.warn)(
            f"Data folder is writable ({s.data_dir.resolve()})", f"{free / GB:.0f} GB free")
    except OSError as exc:
        r.fail(f"Can't write to the data folder {s.data_dir}", str(exc))

    # ---- OCR and documents
    from . import ocr as ocr_mod

    cfg = ocr_mod.config_from_settings(s.ocr_mode, s.ocr_languages, s.ocr_tesseract, s.ocr_max_pages)
    if s.ocr_mode == "off":
        r.info("OCR is turned off", "Scanned PDFs and images won't be read (OCR=off in .env).")
    elif not cfg:
        r.warn("OCR not installed: scanned PDFs and images can't be read",
               "Install Tesseract: Ubuntu 'sudo apt install tesseract-ocr', Windows "
               "https://github.com/UB-Mannheim/tesseract/wiki (or set OCR_TESSERACT to its path).")
    else:
        try:
            have = ocr_mod.installed_languages(cfg)
            missing = [lang for lang in s.ocr_languages.split("+") if lang not in have]
            if missing:
                r.warn(f"OCR language pack missing: {', '.join(missing)}",
                       f"Installed: {', '.join(sorted(have)) or 'none'}. Ubuntu: sudo apt install "
                       + " ".join(f"tesseract-ocr-{m}" for m in missing))
            else:
                r.ok(f"OCR ready ({ocr_mod.version(cfg)})", f"languages: {s.ocr_languages}")
        except Exception as exc:  # e.g. a broken install
            r.warn("OCR (Tesseract) is installed but doesn't run", str(exc))

    db_file = s.data_dir / "app.db"
    if db_file.is_file():
        import sqlite3

        from contextlib import closing

        with closing(sqlite3.connect(db_file)) as c:
            try:
                failed, old_model = c.execute(
                    "SELECT SUM(status = 'error'), SUM(status = 'ready' AND IFNULL(embed_model, '') != ?) "
                    "FROM documents", (s.embed_model,)).fetchone()
            except sqlite3.Error:
                failed = old_model = 0
        failed, old_model = failed or 0, (old_model or 0) if s.embed_model else 0
        if failed or old_model:
            r.warn(f"{failed + old_model} document(s) would improve with re-indexing",
                   f"{failed} failed, {old_model} without semantic search for {s.embed_model or 'the current model'}."
                   "\nRe-index them from the Documents panel (or System, for admins).")

    # ---- backups
    from . import backup

    found = backup.list_backups(s.backup_dir)
    if not found:
        r.warn("No backups yet", f"Run: python -m app.cli backup (the installers schedule one daily). "
                                 f"Folder: {s.backup_dir}")
    else:
        age_days = (time.time() - found[0].created) / 86400
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(found[0].created))
        detail = f"{len(found)} kept in {s.backup_dir}"
        if age_days > 2:
            r.warn(f"Last backup is {age_days:.0f} days old ({when})",
                   detail + "\nIs the daily backup still scheduled? Re-run the installer to set it up.")
        else:
            r.ok(f"Last backup {when}", detail)

    # ---- hardware
    cpu, ram = cpu_name(), total_ram()
    r.info("Hardware", f"{cpu}" + (f", {ram / GB:.0f} GB RAM" if ram else ""))
    gpu = amd_gpu_memory()
    if gpu:
        vram, gtt = gpu
        usable = vram + gtt
        detail = f"VRAM {vram / GB:.1f} GB + shared (GTT) {gtt / GB:.1f} GB"
        if is_strix_halo(cpu) and ram and usable < 0.6 * ram:
            r.warn("GPU can only use part of system memory", detail +
                   "\nLarge models may not fit. See docs/corsair-ai-workstation-300.md (Linux memory setup).")
        else:
            r.ok("GPU memory available to models", detail)
    if is_strix_halo(cpu):
        r.info("Ryzen AI Max (Strix Halo) detected",
               "Recommended profile: ai-workstation-300 (128 GB) or large (64 GB). Choose it by re-running "
               "the installer or: python -m app.cli setup. Guide: docs/corsair-ai-workstation-300.md")

    # ---- model server(s)
    llm = ModelPool(s.llm_base_urls, s.llm_api_key, transport=transport, queue_timeout=30)
    try:
        await llm.refresh()
        servers = llm.servers
        up = [x for x in servers if x.healthy]
        hint = "Is Ollama / LM Studio / Lemonade running? Check LLM_BASE_URL(S) in .env."
        if len(servers) == 1:
            if not up:
                r.fail("Model server unreachable", f"{servers[0].last_error}\n{hint}")
                return r
            models = sorted(up[0].models)
            r.ok(f"Model server reachable ({len(models)} model(s))", ", ".join(models[:12]))
        else:
            for x in servers:
                if x.healthy:
                    r.ok(f"Model server {x.url} reachable ({len(x.models)} model(s), {x.latency_ms} ms)",
                         ", ".join(sorted(x.models)[:12]))
                else:
                    r.warn(f"Model server {x.url} is down", f"{x.last_error}\nThe other servers keep serving.")
            if not up:
                r.fail("No model server reachable", hint)
                return r
            models = sorted(set().union(*(x.models for x in up)))

        if s.default_model in models:
            missing = [x.url for x in up if s.default_model not in x.models]
            if missing:
                r.warn(f"Chat model {s.default_model} is installed on only some servers",
                       "Not on: " + ", ".join(missing) + ". Requests use the servers that have it.")
            else:
                r.ok(f"Chat model {s.default_model} is installed")
        else:
            r.fail(f"Chat model {s.default_model} is not installed",
                   f"Ollama: ollama pull {s.default_model}   (or set DEFAULT_MODEL in .env)")

        if not s.embed_model:
            r.warn("No embedding model set", "Document Q&A will use keyword search only.")
        else:
            try:
                vec = (await llm.embed(s.embed_model, ["doctor check"]))[0]
                r.ok(f"Embedding model {s.embed_model} works ({len(vec)} dimensions)")
            except LLMError as exc:
                r.warn(f"Embedding model {s.embed_model} unavailable",
                       f"{exc}\nDocument Q&A will fall back to keyword search.")

        if generate and s.default_model in models:
            await _check_generation(s, llm, r)
    finally:
        await llm.close()
    return r


async def _check_generation(s: Settings, llm: ModelPool, r: Report) -> None:
    start = time.perf_counter()
    first = None
    chunks = 0
    thought = False
    text = ""
    try:
        async def run():
            nonlocal first, chunks, thought, text
            async for kind, part in llm.stream_chat(
                s.default_model,
                [{"role": "user", "content": "In one short sentence, what is a local LLM?"}],
                max_tokens=300,
            ):
                if first is None:
                    first = time.perf_counter()
                chunks += 1
                thought |= kind == "reasoning"
                if kind == "content":
                    text += part
        await asyncio.wait_for(run(), timeout=300)
    except asyncio.TimeoutError:
        r.fail("Test generation timed out after 5 minutes",
               "The model may be too large for the GPU memory and running on the CPU.")
        return
    except LLMError as exc:
        r.fail("Test generation failed", str(exc))
        return
    end = time.perf_counter()
    if first is None:
        r.fail("Test generation returned nothing")
        return
    load = first - start
    rate = chunks / (end - first) if end > first and chunks > 1 else 0
    detail = (f"first output after {load:.1f}s (includes loading the model if it wasn't loaded), "
              f"~{rate:.0f} tokens/s")
    if thought:
        detail += "\nreasoning model: it thinks before answering (shown as 'Thinking...' in the chat)"
    if text.strip():
        detail += f"\nreply: {text.strip()[:120]}"
    (r.ok if rate == 0 or rate >= 8 else r.warn)(
        f"Test generation with {s.default_model} works", detail +
        ("" if rate == 0 or rate >= 8 else
         "\nThis is slow for chat. Try a smaller or Mixture-of-Experts model, or check GPU offload."))


def main(settings: Settings) -> int:
    try:
        report = asyncio.run(run_checks(settings, generate=os.environ.get("DOCTOR_SKIP_GENERATE") != "1"))
    except Exception as exc:  # a check itself broke: say so plainly
        print(f"[FAIL] The checks could not run: {type(exc).__name__}: {exc}")
        return 1
    print(report.render())
    return 1 if report.failed else 0
