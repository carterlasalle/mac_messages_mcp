"""scripts/setup_http_launchd.sh parses and never prints the token."""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "setup_http_launchd.sh"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_setup_script_parses():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_setup_script_is_strict_and_never_prints_token():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    # `launchctl print` dumps the job environment, token included.
    assert "launchctl print" not in text
