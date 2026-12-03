"""Runs the browser tests for Markdown rendering (tests/browser/markdown.test.js),
and checks the bundled libraries haven't been modified."""

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "app" / "static" / "vendor"


def test_vendored_libraries_match_recorded_hashes():
    recorded = dict(
        (name, digest) for digest, name in re.findall(r"^([0-9a-f]{64})\s+(\S+)$",
                                                     (VENDOR / "README.md").read_text(), re.M))
    assert set(recorded) == {"marked.umd.js", "purify.min.js"}
    for name, digest in recorded.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name


def playwright_available() -> bool:
    if not shutil.which("node"):
        return False
    probe = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, cwd=ROOT)
    return probe.returncode == 0


@pytest.mark.skipif(not playwright_available(), reason="needs Node.js with Playwright")
def test_markdown_rendering_in_browser():
    result = subprocess.run(["node", str(ROOT / "tests" / "browser" / "markdown.test.js")],
                            capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
