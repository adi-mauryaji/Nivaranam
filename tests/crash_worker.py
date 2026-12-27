"""The worker, in a process that can be killed on an exact statement.

Run as `python -m tests.crash_worker`. It is `nivaranam run --once` with one
thing added: if `NIVARANAM_CRASH_FILE` and `NIVARANAM_CRASH_LINE` are set, the
process freezes itself the moment control reaches that line, and waits to be
killed from outside.

**Why freeze instead of exiting.** M2's requirement is a real `kill -9`: "a
test that mocks the crash does not count." A process that called `os._exit`
would be choosing its own death, and an uncatchable signal is the point --
nothing runs afterwards, no `finally`, no `atexit`, no rollback, no closing
handshake with PostgreSQL. So this raises `SIGSTOP` on itself and stops dead;
the parent sees state `T` in `/proc/<pid>/stat` and sends `SIGKILL`. The
signal comes from another process, the process is stopped exactly on the
statement it was about to run, and nothing in `nivaranam/` knows any of this
is happening -- the whole mechanism is `sys.settrace`, which needs no hook in
the code being traced.

This file lives under `tests/` because it is test machinery. Nothing in
`nivaranam/` reads these variables, so it cannot weaken a running system.
"""

import os
import signal
import sys
import threading
from types import FrameType
from typing import Any

#: A frozen worker is waiting for the parent's SIGKILL. If the parent is gone,
#: or never looks, the process must not sit stopped forever holding a lease.
#: SIGALRM does not fire while a process is stopped, so this only matters
#: before the stop and after a SIGCONT -- it is a seatbelt, not the mechanism.
STUCK_SECONDS = 120


def _install(path_suffix: str, lineno: int) -> None:
    """Freeze when control reaches `lineno` of the file ending `path_suffix`."""
    hit = threading.Event()

    def trace_lines(frame: FrameType, event: str, arg: Any) -> Any:
        if event == "line" and frame.f_lineno == lineno and not hit.is_set():
            hit.set()
            # Stop tracing first: the parent may send SIGCONT instead of
            # SIGKILL, and a second freeze would make the kill point a lie.
            sys.settrace(None)
            threading.settrace(None)  # type: ignore[arg-type]
            print(
                f"crash point reached: {path_suffix}:{lineno}", flush=True
            )
            os.kill(os.getpid(), signal.SIGSTOP)
        return trace_lines

    def trace_calls(frame: FrameType, event: str, arg: Any) -> Any:
        if frame.f_code.co_filename.endswith(path_suffix):
            return trace_lines
        return None

    threading.settrace(trace_calls)  # type: ignore[arg-type]
    sys.settrace(trace_calls)


def main() -> int:
    # Imported before the hook goes on, so the import graph is not traced.
    # Tracing it costs seconds and cannot contain a crash point: none of the
    # twenty is reached at import time.
    from nivaranam.cli import main as cli_main

    where = os.environ.get("NIVARANAM_CRASH_FILE")
    if where:
        signal.alarm(STUCK_SECONDS)
        _install(where, int(os.environ["NIVARANAM_CRASH_LINE"]))

    return cli_main(["run", "--once"])


if __name__ == "__main__":
    sys.exit(main())
