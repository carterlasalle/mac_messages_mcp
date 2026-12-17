"""scripts/setup_http_launchd.sh parses and never prints the token."""

import os
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "setup_http_launchd.sh"
pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash not available"
)


def test_setup_script_parses():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_setup_script_is_strict_and_never_prints_token():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    # `launchctl print` dumps the job environment, token included.
    assert "launchctl print" not in text


def _write_stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _run_setup(
    tmp_path: Path,
    *,
    args: tuple[str, ...] = (),
    keychain_item: str | None = None,
    keychain_empty_read: bool = False,
    bootstrap_fail_once: bool = False,
    keychain_write_fail: bool = False,
    initial_plist: str | None = None,
    venv_version: str | None = None,
):
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    bin_dir.mkdir()
    log = tmp_path / "argv.log"
    keychain = tmp_path / "keychain.txt"
    mark = tmp_path / "bootstrapped"
    plist_dir = home / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True)
    plist_path = plist_dir / "local.mac-messages-mcp.plist"
    if initial_plist is not None:
        plist_path.write_text(initial_plist, encoding="utf-8")
    if keychain_item is not None:
        keychain.write_text(keychain_item, encoding="utf-8")

    _write_stub(
        venv / "bin" / "python",
        """case "$*" in
  *SecKeychainAddGenericPassword*)
    if [ -n "$STUB_KEYCHAIN_WRITE_FAIL" ]; then
      cat >/dev/null
      exit 1
    fi
    cat > "$STUB_KEYCHAIN_FILE"
    exit 0
    ;;
  *"sys.version_info"*)
    if [ -n "$STUB_VENV_VERSION" ]; then
      printf '%s\\n' "$STUB_VENV_VERSION"
      exit 0
    fi
    ;;
esac
exec "$STUB_REAL_PY" "$@"
""",
    )
    _write_stub(
        bin_dir / "uv",
        """printf '%s\\n' "uv $*" >> "$STUB_ARGV_LOG"
if [ "$1" = "python" ] && [ "$2" = "find" ]; then
  printf '%s\\n' "$STUB_REAL_PY"
fi
exit 0
""",
    )
    _write_stub(
        bin_dir / "security",
        """printf '%s\\n' "security $*" >> "$STUB_ARGV_LOG"
if [ "$1" = "find-generic-password" ]; then
  if [ ! -f "$STUB_KEYCHAIN_FILE" ]; then exit 44; fi
  case " $* " in
    *" -w "*)
      if [ -n "$STUB_KEYCHAIN_EMPTY_READ" ]; then
        printf '\\n'
        exit 0
      fi
      cat "$STUB_KEYCHAIN_FILE"
      printf '\\n'
      exit 0
      ;;
    *) exit 0 ;;
  esac
fi
exit 0
""",
    )
    _write_stub(
        bin_dir / "launchctl",
        """printf '%s\\n' "launchctl $*" >> "$STUB_ARGV_LOG"
if [ "$1" = "bootstrap" ] && [ -n "$STUB_BOOTSTRAP_FAIL_ONCE" ] && [ ! -f "$STUB_BOOTSTRAP_MARK" ]; then
  : > "$STUB_BOOTSTRAP_MARK"
  exit 1
fi
exit 0
""",
    )
    _write_stub(
        bin_dir / "plutil",
        """printf '%s\\n' "plutil $*" >> "$STUB_ARGV_LOG"
if [ "$1" = "-lint" ] && [ ! -f "$2" ]; then exit 1; fi
exit 0
""",
    )

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "USER": "tester",
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "MAC_MESSAGES_MCP_VENV": str(venv),
            "MAC_MESSAGES_MCP_LOG": str(tmp_path / "server.log"),
            "MAC_MESSAGES_MCP_SOURCE": "mac-messages-mcp",
            "STUB_ARGV_LOG": str(log),
            "STUB_KEYCHAIN_FILE": str(keychain),
            "STUB_BOOTSTRAP_MARK": str(mark),
            "STUB_REAL_PY": sys.executable,
        }
    )
    if keychain_empty_read:
        env["STUB_KEYCHAIN_EMPTY_READ"] = "1"
    if bootstrap_fail_once:
        env["STUB_BOOTSTRAP_FAIL_ONCE"] = "1"
    if keychain_write_fail:
        env["STUB_KEYCHAIN_WRITE_FAIL"] = "1"
    if venv_version is not None:
        env["STUB_VENV_VERSION"] = venv_version

    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, plist_path, keychain, log, home


def test_setup_script_never_prints_or_passes_token_in_argv(tmp_path):
    result, plist_path, keychain, log, home = _run_setup(tmp_path)

    assert result.returncode == 0, result.stderr
    plist = plistlib.loads(plist_path.read_bytes())
    token = plist["EnvironmentVariables"]["MAC_MESSAGES_MCP_TOKEN"]
    assert token
    assert keychain.read_text(encoding="utf-8") == token
    assert token not in result.stdout
    assert token not in result.stderr
    assert token not in log.read_text(encoding="utf-8")
    assert stat.S_IMODE(plist_path.stat().st_mode) == 0o600
    assert not (home / ".mac-messages-mcp-setup.lock").exists()


def test_setup_script_fails_on_empty_keychain_read(tmp_path):
    result, plist_path, _, _, _ = _run_setup(
        tmp_path,
        keychain_item="old-token",
        keychain_empty_read=True,
    )

    assert result.returncode != 0
    assert "failed to read token" in result.stderr
    assert not plist_path.exists()


def test_setup_script_restores_previous_plist_when_bootstrap_fails(tmp_path):
    old_plist = "<old-plist-marker/>"
    result, plist_path, _, log, home = _run_setup(
        tmp_path,
        keychain_item="old-token",
        initial_plist=old_plist,
        bootstrap_fail_once=True,
    )

    assert result.returncode != 0
    assert "restoring previous configuration" in result.stderr
    assert plist_path.read_text(encoding="utf-8") == old_plist
    assert log.read_text(encoding="utf-8").count("launchctl bootstrap") == 2
    assert not (home / ".mac-messages-mcp-setup.lock").exists()


def test_setup_script_restores_agent_and_keychain_on_rotate_failure(tmp_path):
    old_plist = "<old-plist-marker/>"
    result, plist_path, keychain, _, home = _run_setup(
        tmp_path,
        args=("--rotate-token",),
        keychain_item="old-token",
        initial_plist=old_plist,
        keychain_write_fail=True,
    )

    assert result.returncode != 0
    assert "failed to store token" in result.stderr
    assert plist_path.read_text(encoding="utf-8") == old_plist
    assert keychain.read_text(encoding="utf-8") == "old-token"
    assert not (home / ".mac-messages-mcp-setup.lock").exists()


def test_setup_script_refuses_venv_with_different_python(tmp_path):
    result, plist_path, _, _, _ = _run_setup(
        tmp_path,
        keychain_item="old-token",
        venv_version="3.11",
    )

    assert result.returncode != 0
    assert "MAC_MESSAGES_MCP_PYTHON" in result.stderr
    assert not plist_path.exists()
