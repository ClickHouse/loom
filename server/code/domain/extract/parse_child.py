"""Tree-sitter parses in a process of their own, under limits: `python -I parse_child.py`,
started and fed by `bounded_parse`. Each request on stdin is a header (`HEADER`: the
grammar's name length, the source length, CPU seconds, address-space bytes), the grammar
(`module:function`) and the source; the address space is what the parse may take past
the process's own when it starts. On macOS the child first sends the absolute resident
limit (`RESIDENT_LIMIT`) so the parent can enforce it between input reads.
The process parses it, reading the source in chunks
until the CPU seconds are spent, and answers one byte: `DONE` (read in full and finished
within the CPU seconds, a tenth of them at most between reads or after the last) or
`STOPPED` (past them), uppercase when the process then exits (it grew, or nears an
inherited CPU limit). A parse past the address-space limit, or well past the CPU
seconds after its last read (the kernel's RLIMIT_CPU, whole seconds), ends the
process: no answer. Imports nothing of the server.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import importlib
import math
import os
import struct
import sys
import time
from functools import cache
from pathlib import Path
from typing import Any

if sys.platform != "win32":
    import resource

HEADER = struct.Struct("<IIdQ")
RESIDENT_LIMIT = struct.Struct("<Q")
DONE, STOPPED = b"d", b"s"
CHUNK = 256
_PR_SET_DUMPABLE = 4
_RETIRE_GROWTH = 64 << 20  # room for every grammar's mapping and heap a parse kept
_PROC_PIDTASKINFO = 4


class _ProcTaskInfo(ctypes.Structure):
    # libproc fills the whole proc_taskinfo record defined in sys/proc_info.h.
    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("timings", ctypes.c_uint64 * 4),
        ("counters", ctypes.c_int32 * 12),
    ]


@cache
def _proc_pidinfo() -> Any:
    read = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    read.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    read.restype = ctypes.c_int
    return read


def language(grammar: str) -> Any:
    """The tree-sitter `Language` that `grammar` (`module:function`) names."""
    import tree_sitter

    module, _, function = grammar.partition(":")
    return tree_sitter.Language(getattr(importlib.import_module(module), function)())


def _peak_bytes() -> int:
    # On macOS, malloc can fill reserved pages without increasing virtual size.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss if sys.platform == "darwin" else 0


def _parse(parser: Any, source: bytes, budget: float, *, peak_limit: int = 0) -> bytes:
    last_read = time.thread_time()
    deadline = last_read + budget
    stopped = whole = False
    longest = 0.0  # the longest stretch between reads

    def read(offset: int, _point: Any) -> bytes:
        nonlocal stopped, whole, last_read, longest
        if peak_limit and _peak_bytes() > peak_limit:
            # The child aborts on an allocation failure. Stop reading on this one too.
            stopped = True
            return b""
        now = time.thread_time()
        longest, last_read = max(longest, now - last_read), now
        if offset >= len(source):
            whole = True
            return b""
        if stopped or last_read > deadline:
            stopped = True
            return b""
        return source[offset : offset + CHUNK]

    parser.parse(read)
    # Native work after the last read also counts, even if the tree was freed.
    if peak_limit and _peak_bytes() > peak_limit:
        raise MemoryError
    # The server's repeat holds the GIL between reads and after the last: a stretch past a
    # tenth of the deadline is refused (real files take a few milliseconds at most).
    end = time.thread_time()
    longest = max(longest, end - last_read)
    within = whole and not stopped and end <= deadline and longest <= budget / 10
    return DONE if within else STOPPED


def _within(soft: int, inherited: tuple[int, int]) -> int:
    """`soft`, lowered to the inherited soft limit and kept under a finite hard one."""
    if inherited[0] != resource.RLIM_INFINITY:
        soft = min(soft, inherited[0])
    if inherited[1] != resource.RLIM_INFINITY:
        soft = min(soft, inherited[1] - 1)
    return soft


def _cpu_limit(budget: float) -> int:
    """The CPU limit, in whole seconds, a parse with `budget` gets from now."""
    return math.ceil(_cpu() + budget) + 1


def _cpu() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def task_info(pid: int) -> _ProcTaskInfo:
    """The parser process's virtual and resident sizes on macOS, in bytes."""
    info = _ProcTaskInfo()
    size = ctypes.sizeof(info)
    received = _proc_pidinfo()(pid, _PROC_PIDTASKINFO, 0, ctypes.byref(info), size)
    if received != size or not info.virtual_size:
        raise OSError(ctypes.get_errno() or errno.EIO, "Cannot read parser memory usage")
    return info


def _address_space() -> int:
    """Current virtual size in bytes, as counted by the kernel's address-space limit."""
    if sys.platform == "darwin":
        return int(task_info(os.getpid()).virtual_size)
    try:
        pages = int(Path("/proc/self/statm").read_text().split()[0])
    except OSError:
        return 0
    return pages * os.sysconf("SC_PAGE_SIZE")


def main() -> int:
    import tree_sitter  # here, not at the top: the server imports this module

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # the first process the kernel ends when memory runs out (before the server); written
    # before the process is made non-dumpable, which hands /proc/self to root
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")
    # not dumpable: a parse ended by a signal starts no core dump handler either
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
    inherited_cpu = resource.getrlimit(resource.RLIMIT_CPU)
    inherited_as = resource.getrlimit(resource.RLIMIT_AS)
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    start = _address_space()
    initial_peak = _peak_bytes()
    parsers: dict[str, Any] = {}
    while header := stdin.read(HEADER.size):
        grammar_len, source_len, budget, memory = HEADER.unpack(header)
        grammar = stdin.read(grammar_len).decode()
        source = stdin.read(source_len)
        if grammar not in parsers:
            parsers[grammar] = tree_sitter.Parser(language(grammar))
        # under a hard CPU limit: past it the kernel kills, which reads as memory running out
        cpu = _within(_cpu_limit(budget), inherited_cpu)
        space = _within(_address_space() + memory, inherited_as)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, inherited_cpu[1]))
        resource.setrlimit(resource.RLIMIT_AS, (space, inherited_as[1]))
        peak_limit = 0
        if sys.platform == "darwin":
            # Charge this parse from its live footprint, even after a larger parse.
            peak_limit = task_info(os.getpid()).resident_size + memory
            stdout.write(RESIDENT_LIMIT.pack(peak_limit))
            stdout.flush()
        try:
            answer = _parse(parsers[grammar], source, budget, peak_limit=peak_limit)
        except Exception:  # noqa: BLE001 — any error mid-parse ends it, as a limit hit does
            os.abort()
        # the next request is read under the limits this process started with
        resource.setrlimit(resource.RLIMIT_CPU, inherited_cpu)
        resource.setrlimit(resource.RLIMIT_AS, inherited_as)
        # Memory a parse freed stays mapped and would raise the next limit: one grown more
        # than `_RETIRE_GROWTH` past its start (its grammars included) retires.
        retire = _address_space() > start + _RETIRE_GROWTH
        retire = retire or _peak_bytes() > initial_peak + _RETIRE_GROWTH
        # and one near an inherited CPU limit, so the next parse gets its whole deadline
        need = _cpu_limit(budget)
        retire = retire or _within(need, inherited_cpu) < need
        stdout.write(answer.upper() if retire else answer)
        stdout.flush()
        if retire:
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
