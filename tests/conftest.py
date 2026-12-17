"""Suite-wide guard: no test may drive the real Messages app."""

import os
import subprocess
from collections.abc import Iterator
from typing import Any

import pytest

_REAL_POPEN = subprocess.Popen

_PROCESS_SPAWN_NAMES = (
    "system",
    "popen",
    "posix_spawn",
    "posix_spawnp",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "execl",
    "execle",
    "execlp",
    "execlpe",
)


class _OsascriptBlocked(AssertionError):
    pass


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, (str, bytes, os.PathLike)):
        yield os.fsdecode(value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def _mentions_osascript(value: Any) -> bool:
    return any(
        os.path.basename(text) == "osascript" or "osascript" in text
        for text in _iter_strings(value)
    )


@pytest.fixture(autouse=True)
def _block_osascript(monkeypatch):
    """Fail any unmocked AppleScript spawn; it can send real texts.

    Guards subprocess.Popen and the os process-spawn APIs, and scans every argv
    element so wrappers such as `sh -c "osascript ..."` are caught. Teardown
    re-checks so a caller that swallows the error still fails the test.
    """
    blocked: list[object] = []

    def _record_and_raise(args: object) -> None:
        blocked.append(args)
        raise _OsascriptBlocked(
            "test spawned osascript; mock mac_messages_mcp.messages.run_applescript"
        )

    def guarded_popen(*args, **kwargs):
        target = args[0] if args else kwargs.get("args")
        if _mentions_osascript(target):
            _record_and_raise(target)
        return _REAL_POPEN(*args, **kwargs)

    def _guard_os(original):
        def guarded(*args, **kwargs):
            if _mentions_osascript((args, kwargs)):
                _record_and_raise(args)
            return original(*args, **kwargs)

        return guarded

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    for name in _PROCESS_SPAWN_NAMES:
        original = getattr(os, name, None)
        if callable(original):
            monkeypatch.setattr(os, name, _guard_os(original))

    yield blocked
    if blocked:
        pytest.fail(f"unmocked osascript spawn(s): {len(blocked)}")
