"""The server entry point, as used by the Linux service and Windows task."""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Start the server the way pythonw.exe does on Windows: no stdout/stderr at all.
NO_CONSOLE = "import sys; sys.stdout = sys.stderr = None; from app.main import run; run()"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(tmp_path, extra_env):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k != "LOG_FILE"}
    env.update(HOST="127.0.0.1", PORT=str(port), DATA_DIR=str(tmp_path / "data"),
               LLM_BASE_URL="http://127.0.0.1:9/v1", AUTH_MODE="none", PYTHONPATH=str(ROOT))
    env.update(extra_env)
    proc = subprocess.Popen([sys.executable, "-c", NO_CONSOLE], cwd=tmp_path, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, port


def wait_healthy(port, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=5) as r:
                return r.status == 200
        except OSError:
            time.sleep(0.2)
    return False


def run_without_console(tmp_path, extra_env=None):
    proc, port = start_server(tmp_path, extra_env or {})
    try:
        if not wait_healthy(port):
            logs = [p for p in [tmp_path / "data" / "server.log",
                                Path((extra_env or {}).get("LOG_FILE", tmp_path / "none"))] if p.is_file()]
            detail = "\n".join(p.read_text(errors="replace")[-3000:] for p in logs)
            raise AssertionError(f"server did not start (exit code {proc.poll()}):\n{detail}")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_no_console_logs_to_data_dir(tmp_path):
    run_without_console(tmp_path)
    log = (tmp_path / "data" / "server.log").read_text()
    assert "Uvicorn running" in log and "GET /api/config" in log


def test_log_file_setting(tmp_path):
    target = tmp_path / "logs" / "custom.log"
    run_without_console(tmp_path, {"LOG_FILE": str(target)})
    assert "Uvicorn running" in target.read_text()
    assert not (tmp_path / "data" / "server.log").exists()
