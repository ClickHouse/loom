"""How a repository job runs on macOS (run as `python -I`, stdlib only).

  LIMITS PROFILE -- ARGV...
      set the job's rlimits from LIMITS (JSON: `cpu` seconds, `fsize` bytes and
      `nproc`, processes beyond those the uid already runs), then run ARGV as a child
      confined to the Seatbelt PROFILE, which holds for every process it starts. When
      ARGV exits, every other process left in this process group is killed (no pid
      namespace ends them; the caller starts this as a session leader, so the group
      is the job's alone), and this exits with ARGV's status, a signal as 128 + its
      number. Exits 126 when a limit or the profile cannot be applied, so no job runs
      unconfined, and 127 when ARGV cannot be run.

This process stays outside the profile and runs nothing but ARGV; a job may not
signal it. It is not imported by the server; sandbox.py runs it in front of each job.
"""

import ctypes
import json
import os
import resource
import signal
import sys

# libproc's proc_listpids types
_PROC_PGRP_ONLY = 2
_PROC_UID_ONLY = 4


def _pids(kind: int, which: int) -> list[int]:
    # loaded here, not at import: the tests import this module on Linux too
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    size = libproc.proc_listpids(kind, which, None, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "proc_listpids failed")
    # room for processes started since the first call
    pids = (ctypes.c_int * (size // ctypes.sizeof(ctypes.c_int) + 64))()
    size = libproc.proc_listpids(kind, which, pids, ctypes.sizeof(pids))
    if size < 0:
        raise OSError(ctypes.get_errno(), "proc_listpids failed")
    return [pid for pid in pids[: size // ctypes.sizeof(ctypes.c_int)] if pid]


def limit(limits: dict[str, int]) -> None:
    """macOS counts RLIMIT_NPROC per uid on the whole host, so the job's own budget sits
    on top of what the uid runs now, as both its soft and hard limit. macOS refuses to
    lower RLIMIT_DATA or RLIMIT_AS."""
    resource.setrlimit(resource.RLIMIT_CPU, (limits["cpu"], limits["cpu"]))
    resource.setrlimit(resource.RLIMIT_FSIZE, (limits["fsize"], limits["fsize"]))
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    nproc = len(_pids(_PROC_UID_ONLY, os.getuid())) + limits["nproc"]
    if hard != resource.RLIM_INFINITY:
        nproc = min(nproc, hard)
    resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))


def confine(profile: str) -> str:
    """'' once this process is under `profile`, else sandbox_init's reason."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    error = ctypes.c_char_p()
    if lib.sandbox_init(profile.encode(), ctypes.c_uint64(0), ctypes.byref(error)) == 0:
        return ""
    message = (error.value or b"").decode(errors="replace")
    lib.sandbox_free_error(error)
    return f"sandbox_init failed: {message or 'no reason given'}"


def program(name: str) -> str:
    """`name` looked up on PATH as execvp would, before `confine`: the profile need not
    show this Python's own library, which a lookup may import from."""
    if "/" in name:
        return name
    for directory in os.get_exec_path():
        path = os.path.join(directory, name)
        if os.access(path, os.X_OK) and not os.path.isdir(path):
            return path
    return name


def _run(path: str, argv: list[str], profile: str) -> None:
    """The child: confined, then ARGV."""
    if refused := confine(profile):
        sys.stderr.write(f"loom: the repository-job sandbox cannot start: {refused}\n")
        os._exit(126)
    try:
        os.execv(path, argv)
    except OSError as e:
        sys.stderr.write(f"{argv[0]}: {e.strerror}\n")
    os._exit(127)


def end_group() -> None:
    """SIGKILL every other process in this process group, until none is left."""
    for _ in range(100):  # not a setting: rounds against a group still forking
        others = [pid for pid in _pids(_PROC_PGRP_ONLY, os.getpgrp()) if pid != os.getpid()]
        if not others:
            return
        for pid in others:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def main(args: list[str]) -> int:
    if len(args) < 4 or args[2] != "--":
        sys.stderr.write("usage: seatbelt_exec.py LIMITS PROFILE -- ARGV\n")
        return 2
    argv = args[3:]
    path = program(argv[0])
    try:
        limit(json.loads(args[0]))
    except (OSError, ValueError, KeyError):
        sys.stderr.write("loom: the repository-job sandbox cannot set the job's rlimits\n")
        return 126
    child = os.fork()
    if child == 0:
        _run(path, argv, args[1])
    _, status = os.waitpid(child, 0)
    end_group()
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
