"""Starts an agent command with a guard in its process group that kills the group once the
process that ran the command is gone, killed or out of memory included.

`run_command` (`bench/agent_command.py`) starts this file by path as the leader of a new
session and process group:

    python -I -S agent_watch.py <life fd> <caller pid> <LC_CTYPE> -- <argv...>

It forks the guard and then execs the command in its own place, so the command keeps the
pid, the pipes and the group leadership of the process the caller started. The guard holds
the read end of a pipe whose write end only the caller holds: the kernel closes it however
the caller dies. The caller's pid is the fallback, for a write end held past the caller by a
child it forked without exec.

`<LC_CTYPE>` is `=<value>` for the LC_CTYPE the caller gave the command and `-` for none:
this interpreter sets LC_CTYPE under a C or POSIX locale (PEP 538), and putting the caller's
back gives the command exactly the environment it was given. The standard library alone is
imported.
"""

import os
import select
import signal
import sys

# How long the guard waits on the pipe between two looks at the caller's pid.
POLL_S = 1.0


def gone(life: int, caller: int, wait_s: float) -> bool:
    """Whether the caller is gone: the pipe `life` ended within `wait_s`, or no process has
    the pid `caller`."""
    poller = select.poll()  # select.select refuses a descriptor past FD_SETSIZE
    poller.register(life, select.POLLIN)
    if poller.poll(wait_s * 1000):
        return True  # the caller never writes: any event is the pipe's end
    try:
        os.kill(caller, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass  # a process has the pid: a confined caller can refuse the probe
    return False


def guard(life: int, caller: int) -> None:
    """Wait for the caller to go, then kill the group, this process with it."""
    # The termination signal at the budget is the command's; the kill signal after it ends
    # the guard with the group.
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    while not gone(life, caller, POLL_S):
        pass
    os.killpg(0, signal.SIGKILL)


def main(args: list[str]) -> None:
    life_arg, caller_arg, ctype, _, *argv = args
    life, caller = int(life_arg), int(caller_arg)
    env = dict(os.environ)
    env.pop("LC_CTYPE", None)
    if ctype != "-":
        env["LC_CTYPE"] = ctype.removeprefix("=")

    # The guard holds none of the run's pipes, whose end tells the caller the run ended, and
    # is the grandchild, so the command has no child it did not start.
    child = os.fork()
    if child == 0:
        try:
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            if os.fork() == 0:
                guard(life, caller)
        except BaseException:  # noqa: BLE001 — a forked child ends by _exit, never unwinds
            os._exit(1)
        os._exit(0)
    if os.waitpid(child, 0)[1] != 0:
        sys.exit("the guard did not start")  # no command runs unguarded

    os.close(life)
    # This interpreter ignores these at start; a start by subprocess leaves them default.
    for sig in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(sig, signal.SIG_DFL)
    try:
        os.execvpe(argv[0], argv, env)
    except OSError as e:
        sys.stderr.write(f"the command did not start: {type(e).__name__}")
        sys.exit(127)


if __name__ == "__main__":
    main(sys.argv[1:])
