"""The conftest guard blocks real AppleScript before a process starts."""

import pytest

from mac_messages_mcp.messages import run_applescript


def test_unmocked_run_applescript_is_blocked(_block_osascript):
    with pytest.raises(AssertionError, match="osascript"):
        run_applescript("return 1")

    assert len(_block_osascript) == 1
    # Clear so this deliberate spawn attempt does not fail teardown.
    _block_osascript.clear()
