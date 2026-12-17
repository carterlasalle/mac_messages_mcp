"""The experimental HTTP docs and setup script stay wired together and parseable."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "http-server.md"
SCRIPT = ROOT / "scripts" / "setup_http_launchd.sh"


def test_readme_links_http_doc():
    assert "docs/http-server.md" in (ROOT / "README.md").read_text(encoding="utf-8")


def test_doc_links_setup_script():
    assert "scripts/setup_http_launchd.sh" in DOC.read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_setup_script_parses():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_setup_script_is_strict_and_never_prints_token():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    # `launchctl print` dumps the job environment, token included.
    assert "launchctl print" not in text
