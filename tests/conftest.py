"""Suite-wide guard: no test may drive the real Messages app."""

import os
import subprocess

import pytest

_REAL_POPEN = subprocess.Popen


class _OsascriptBlocked(AssertionError):
    pass


@pytest.fixture(autouse=True)
def _block_osascript(monkeypatch):
    """Fail any unmocked AppleScript spawn; it can send real texts.

    Teardown re-checks so a caller that swallows the error still fails the test.
    """
    blocked: list[object] = []

    def guarded_popen(args, *rest, **kwargs):
        argv = [args] if isinstance(args, (str, bytes)) else list(args)
        if argv and os.path.basename(os.fsdecode(argv[0])) == "osascript":
            blocked.append(args)
            raise _OsascriptBlocked(
                "test spawned osascript; mock mac_messages_mcp.messages.run_applescript"
            )
        return _REAL_POPEN(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    yield blocked
    if blocked:
        pytest.fail(f"unmocked osascript spawn(s): {len(blocked)}")
