"""The conftest guard blocks real AppleScript before a process starts."""

import os
import subprocess

import pytest

from mac_messages_mcp.messages import run_applescript


def test_unmocked_run_applescript_is_blocked(_block_osascript):
    with pytest.raises(AssertionError, match="osascript"):
        run_applescript("return 1")

    assert len(_block_osascript) == 1
    # Clear so this deliberate spawn attempt does not fail teardown.
    _block_osascript.clear()


def test_shell_wrapped_osascript_is_blocked(_block_osascript):
    with pytest.raises(AssertionError, match="osascript"):
        subprocess.run(["/bin/sh", "-c", "osascript -e 'return 1'"], check=True)

    assert len(_block_osascript) == 1
    _block_osascript.clear()


def test_os_system_osascript_is_blocked(_block_osascript):
    with pytest.raises(AssertionError, match="osascript"):
        os.system("osascript -e 'return 1'")

    assert len(_block_osascript) == 1
    _block_osascript.clear()
