"""A Windows Lite child drains on its supervisor's pipe closing, even without a console."""

from __future__ import annotations

import _thread
import os
import runpy
import sys
import threading
from pathlib import Path

from server.cli._paths import write_private


def _wait_for_stop() -> None:
    # A blocking os.read holds the C runtime's descriptor lock while native modules
    # such as NumPy load. Read the Windows pipe handle directly.
    import win32api
    import win32file

    try:
        win32file.ReadFile(win32api.GetStdHandle(-10), 1)  # STD_INPUT_HANDLE
    except win32api.error as e:
        if e.winerror != 109:  # ERROR_BROKEN_PIPE is the normal stop.
            raise
    finally:
        _thread.interrupt_main()


if __name__ == "__main__":
    target = sys.argv.pop(1)
    if target == "server.cli":
        write_private(Path(os.environ["LOOM_CHDB_PATH"]) / "lite.pid", str(os.getpid()))
    threading.Thread(target=_wait_for_stop, daemon=True).start()
    runpy.run_module(target, run_name="__main__", alter_sys=True)
