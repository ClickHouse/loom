"""`loom lite --ephemeral` as real processes: this tree's supervisor, with a stand-in
for the server it starts, is stopped by its pipe closing, by a termination signal, and
by the death of the application that started it through `loom.lite.ephemeral`. Each
time Lite leaves no directory, no ready file and no server. A killed application
leaves its own temporary directory, which holds Lite's output.

Each case takes a few seconds, most of it the supervisor's imports. They stay in the
unit job: they need this tree alone, no ClickHouse and no Loom server, and no other
test runs the supervisor as a process of its own."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and sessions")

ROOT = Path(__file__).resolve().parents[2]
_WAIT_S = 60.0

# In place of `loom serve --port N`: it answers the health probes as the server does,
# is ready unless told not to be, and dies on SIGTERM.
_SERVER = """
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Probes(BaseHTTPRequestHandler):
    def do_GET(self):
        ready = self.path != "/v1/health/ready" or os.environ["STAND_IN_READY"] == "1"
        body = {"status": "ok", "instance": f"stand-in:{os.getpid()}", "failing": []}
        self.send_response(200 if ready else 503)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *args):
        pass


server = HTTPServer(("127.0.0.1", int(sys.argv[1])), Probes)
print(f"stand-in up {os.getpid()}", flush=True)
server.serve_forever()
"""

# `clickhouse-loom-lite <flags>` from this tree, its server child replaced by the stand-in.
# Told to, it takes a termination signal as its server starts (the server's process ID
# goes to the file named), once the start returned, before an ephemeral directory's
# removal, or inside a destructor once it serves. Ctrl-C and the hangup reach it as they
# do a start from a terminal, whatever the test run itself started with; told to, it
# starts out ignoring the hangup, as under `nohup`.
_LITE = """
import os, signal, subprocess, sys
from server.cli import app, lite

signal.signal(signal.SIGINT, signal.default_int_handler)
nohup = os.environ.get("STAND_IN_IGNORES_THE_HANGUP")
signal.signal(signal.SIGHUP, signal.SIG_IGN if nohup else signal.SIG_DFL)


def signalled():
    os.kill(os.getpid(), signal.SIGTERM)
    for _ in range(1000):  # the handler runs in here
        pass


def child(module, args, env, **kwargs):
    assert module == "server.cli", module
    port = args[args.index("--port") + 1]
    server = subprocess.Popen(
        [sys.executable, sys.argv[1], port], env=env, start_new_session=True, **kwargs
    )
    if started := os.environ.get("STAND_IN_SIGNAL_AS_THE_SERVER_STARTS"):
        with open(started, "w") as said:
            said.write(str(server.pid))
        signalled()
    return server


def start(args, started=lite._start):
    code = started(args)
    signalled()
    return code


class Signalled:
    def __del__(self):  # Python drops what a handler raises in here
        signalled()


def banner(*args, said=lite._banner, **kwargs):
    said(*args, **kwargs)
    Signalled()


lite._child = child
if os.environ.get("STAND_IN_SIGNAL_BEFORE_REMOVAL"):
    lite._start = start
if os.environ.get("STAND_IN_SIGNAL_IN_DESTRUCTOR"):
    lite._banner = banner
raise SystemExit(app.main(["lite", *sys.argv[2:]]))
"""

# An application that holds an ephemeral Lite and never leaves the block. Given a file,
# it forks a worker first, which writes its process ID there and outlives it.
_APPLICATION = """
import os, sys, time
from loom import lite

lite.command = lambda: [sys.executable, *sys.argv[1:3]]
with lite.ephemeral() as url:
    if sys.argv[3:] and os.fork() == 0:
        with open(sys.argv[3], "w") as said:
            said.write(str(os.getpid()))
        time.sleep(120)
        os._exit(0)
    time.sleep(120)
"""

# What `uvx` is to Lite: a process that starts the command and waits for it.
_LAUNCHER = """
import subprocess, sys

raise SystemExit(subprocess.call([sys.executable, *sys.argv[1:]]))
"""


class _Run:
    """One test's scripts, home directory and temporary directory."""

    def __init__(self, tmp_path: Path, *, ready: bool = True) -> None:
        self.home, self.tmp = tmp_path / "home", tmp_path / "tmp"
        self.home.mkdir()
        self.tmp.mkdir()
        self.log = tmp_path / "lite.log"
        # Named apart from the packages they import: a script's directory is searched first.
        self.lite = [str(tmp_path / "stand_in_lite.py"), str(tmp_path / "stand_in_server.py")]
        Path(self.lite[0]).write_text(_LITE)
        Path(self.lite[1]).write_text(_SERVER)
        # None of the session's Loom settings, and no network: a fake embedder, no
        # bundled extractor, no local model server to ask about.
        kept = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
        self.env = kept | {
            "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk" / "python")]),
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "LOOM_ENV_FILE": "",
            "LOOM_EMBEDDING_MODEL": "fake-ngram-1024",
            "LOOM_DOCUMENT_EXTRACTOR_URL": "http://127.0.0.1:9",
            "LOOM_ASSISTANT_ENABLED": "false",
            "OTEL_SDK_DISABLED": "true",
            "STAND_IN_READY": "1" if ready else "0",
        }

    def start(
        self, script: list[str], *flags: str, piped_output: bool = False
    ) -> subprocess.Popen[bytes]:
        """`script` on a pipe this test holds, its output in the log, or its standard
        output on a second pipe."""
        with self.log.open("ab") as out:
            return subprocess.Popen(
                [sys.executable, *script, *flags],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE if piped_output else out,
                stderr=out,
                env=self.env,
                cwd=self.home,
                start_new_session=True,
            )

    def until(self, what: str, done: Any, proc: subprocess.Popen[bytes] | None = None) -> Any:
        """`done()` once it is truthy, within `_WAIT_S` and while `proc` runs."""
        deadline = time.monotonic() + _WAIT_S
        while not (found := done()):
            alive = proc is None or proc.poll() is None
            assert alive and time.monotonic() < deadline, f"{what}:\n{self.said()}"
            time.sleep(0.05)
        return found

    def said(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def stopped(self, proc: subprocess.Popen[bytes]) -> int:
        """The exit code of `proc`, which exits within `_WAIT_S`; what it said, when
        it does not."""
        self.until("it did not stop", lambda: proc.poll() is not None)
        return int(proc.returncode)

    def directories(self) -> list[Path]:
        """The directories ephemeral starts hold under this run's temporary directory."""
        return [p for p in self.tmp.glob("loom-lite-*") if not p.name.startswith("loom-lite-sdk-")]


def _serving(file: Path) -> dict[str, Any]:
    """What a ready file names, {} until it is written."""
    try:
        return dict(json.loads(file.read_text()))
    except (OSError, ValueError):
        return {}


def _answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/v1/health", timeout=2) as answer:
            return bool(json.load(answer)["status"] == "ok")
    except OSError:
        return False


def _end(*procs: subprocess.Popen[bytes]) -> None:
    """End what a failed test left running: by a termination first, on which a
    supervisor stops its server."""
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(_WAIT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


_STOPS = ["its pipe closes", "its pipe and its output close", "a termination signal"]


@pytest.mark.parametrize("stop", _STOPS)
def test_a_real_ephemeral_start_serves_and_leaves_nothing_once_stopped(
    tmp_path: Path, stop: str
) -> None:
    run = _Run(tmp_path)
    ready = tmp_path / "ready.json"
    flags = ["--ephemeral", "--ready-file", str(ready)]
    if "pipe" in stop:
        flags.append("--stop-on-stdin-close")
    lite = run.start(run.lite, *flags, piped_output="output" in stop)
    try:
        known = run.until("Lite did not serve", lambda: _serving(ready), lite)
        data = Path(known["path"])
        assert run.directories() == [data] and data.stat().st_mode & 0o777 == 0o700
        assert (data / "loom.key").exists() and known["pid"] == lite.pid
        assert _answers(known["url"])
        assert lite.stdin is not None
        if lite.stdout is not None:
            # A caller that read the banner from its pipe, then went with both pipes.
            banner = b""
            while b"Ctrl-C" not in banner:
                assert (line := lite.stdout.readline()), run.said()
                banner += line
            assert known["url"].encode() in banner
            lite.stdout.close()
        if "pipe" in stop:
            lite.stdin.close()
        else:
            lite.send_signal(signal.SIGTERM)
        assert run.stopped(lite) == 0, run.said()
        assert list(run.tmp.iterdir()) == [] and list(run.home.iterdir()) == []
        assert not ready.exists() and not _answers(known["url"])
        with pytest.raises(ProcessLookupError):
            os.kill(known["server_pid"], 0)
        assert ("Standard input closed" in run.said()) == (stop == "its pipe closes")
    finally:
        _end(lite)


def test_a_real_ephemeral_start_stops_by_its_pipe_before_it_serves(tmp_path: Path) -> None:
    run = _Run(tmp_path, ready=False)
    ready = tmp_path / "ready.json"
    lite = run.start(run.lite, "--ephemeral", "--stop-on-stdin-close", "--ready-file", str(ready))
    try:
        # Its server is up and never ready: the supervisor waits, its directory made.
        up = run.until(
            "the server did not start", lambda: re.search(r"stand-in up (\d+)", run.said()), lite
        )
        (data,) = run.directories()
        assert (data / "loom.key").exists() and not ready.exists()
        assert lite.stdin is not None
        lite.stdin.close()
        assert run.stopped(lite) == 0, run.said()
        assert list(run.tmp.iterdir()) == [] and list(run.home.iterdir()) == []
        assert not ready.exists() and "Standard input closed" in run.said()
        with pytest.raises(ProcessLookupError):
            os.kill(int(up[1]), 0)
    finally:
        _end(lite)


def test_a_stop_signal_just_before_the_removal_does_not_interrupt_it(tmp_path: Path) -> None:
    """The children were stopped: the signal repeats the stop request and is only
    recorded, so the start's exit code stands."""
    run = _Run(tmp_path)
    run.env["STAND_IN_SIGNAL_BEFORE_REMOVAL"] = "1"
    ready = tmp_path / "ready.json"
    lite = run.start(run.lite, "--ephemeral", "--stop-on-stdin-close", "--ready-file", str(ready))
    try:
        known = run.until("Lite did not serve", lambda: _serving(ready), lite)
        assert run.directories() == [Path(known["path"])]
        assert lite.stdin is not None
        lite.stdin.close()
        assert run.stopped(lite) == 0, run.said()
        assert run.directories() == [] and not _answers(known["url"])
    finally:
        _end(lite)


def test_a_termination_signal_that_lands_in_a_destructor_still_stops_lite(
    tmp_path: Path,
) -> None:
    """Python drops what a signal handler raises there: the handler raises nothing,
    and the supervisor finds the signal at its next look."""
    run = _Run(tmp_path)
    run.env["STAND_IN_SIGNAL_IN_DESTRUCTOR"] = "1"
    ready = tmp_path / "ready.json"
    lite = run.start(run.lite, "--ephemeral", "--ready-file", str(ready))
    try:
        assert run.stopped(lite) == 0, run.said()
        assert "Exception ignored" not in run.said() and "Stopping Loom Lite" in run.said()
        assert run.directories() == [] and not ready.exists()
    finally:
        _end(lite)


def test_a_stop_signal_as_the_server_starts_leaves_no_server(tmp_path: Path) -> None:
    """The signal is handled before the supervisor holds the server's process: a
    handler that raised there would leave the server running with no supervisor."""
    run = _Run(tmp_path)
    started = tmp_path / "server.pid"
    run.env["STAND_IN_SIGNAL_AS_THE_SERVER_STARTS"] = str(started)
    lite = run.start(run.lite, "--ephemeral")
    server = 0
    try:
        assert run.stopped(lite) == 0, run.said()
        server = int(started.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(server, 0)
        assert "Stopping Loom Lite" in run.said() and list(run.tmp.iterdir()) == []
    finally:
        _end(lite)
        if server:  # a server the supervisor left running
            with contextlib.suppress(ProcessLookupError):
                os.kill(server, signal.SIGKILL)


@pytest.mark.parametrize(
    "together",
    [("SIGTERM", "SIGHUP"), ("SIGTERM", "SIGINT")],  # by name: Windows has no SIGHUP
    ids=["two terminations", "a termination and Ctrl-C"],
)
def test_two_stop_signals_at_once_still_stop_the_server(
    tmp_path: Path, together: tuple[str, str]
) -> None:
    """Both are pending when the supervisor runs again. After a first handler that raised,
    Python would run the second as the stop of the children begins, and interrupt it."""
    run = _Run(tmp_path)
    ready = tmp_path / "ready.json"
    lite = run.start(run.lite, "--ephemeral", "--ready-file", str(ready))
    known: dict[str, Any] = {}
    try:
        known = run.until("Lite did not serve", lambda: _serving(ready), lite)
        # Held while both are sent, so neither is handled before the other is pending.
        os.kill(lite.pid, signal.SIGSTOP)
        try:
            for name in together:
                os.kill(lite.pid, getattr(signal, name))
        finally:
            os.kill(lite.pid, signal.SIGCONT)
        assert run.stopped(lite) == 0, run.said()
        with pytest.raises(ProcessLookupError):
            os.kill(known["server_pid"], 0)
        assert "Stopping Loom Lite" in run.said()
        assert list(run.tmp.iterdir()) == [] and not ready.exists()
    finally:
        _end(lite)
        if known:  # a server the supervisor left running
            with contextlib.suppress(ProcessLookupError):
                os.kill(known["server_pid"], signal.SIGKILL)


def test_a_hangup_does_not_stop_a_lite_that_started_out_ignoring_it(tmp_path: Path) -> None:
    """As under `nohup`. A termination signal still stops it."""
    run = _Run(tmp_path)
    run.env["STAND_IN_IGNORES_THE_HANGUP"] = "1"
    ready = tmp_path / "ready.json"
    lite = run.start(run.lite, "--ephemeral", "--ready-file", str(ready))
    known: dict[str, Any] = {}
    try:
        known = run.until("Lite did not serve", lambda: _serving(ready), lite)
        os.kill(lite.pid, signal.SIGHUP)
        # A Lite that took the hangup begins its stop within a quarter second and exits.
        with pytest.raises(subprocess.TimeoutExpired):
            lite.wait(2)
        assert _answers(known["url"]), run.said()
        os.kill(lite.pid, signal.SIGTERM)
        assert run.stopped(lite) == 0, run.said()
        with pytest.raises(ProcessLookupError):
            os.kill(known["server_pid"], 0)
        assert list(run.tmp.iterdir()) == [] and not ready.exists()
    finally:
        _end(lite)
        if known:  # a server the supervisor left running
            with contextlib.suppress(ProcessLookupError):
                os.kill(known["server_pid"], signal.SIGKILL)


def test_a_pipe_closing_reaches_the_supervisor_through_a_launcher(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    launcher, ready = tmp_path / "stand_in_launcher.py", tmp_path / "ready.json"
    launcher.write_text(_LAUNCHER)
    flags = ["--ephemeral", "--stop-on-stdin-close", "--ready-file", str(ready)]
    launched = run.start([str(launcher), *run.lite], *flags)
    try:
        known = run.until("Lite did not serve", lambda: _serving(ready), launched)
        assert known["pid"] != launched.pid and _answers(known["url"])
        assert launched.stdin is not None
        launched.stdin.close()
        assert run.stopped(launched) == 0, run.said()
        assert list(run.tmp.iterdir()) == [] and list(run.home.iterdir()) == []
        assert not ready.exists() and not _answers(known["url"])
    finally:
        _end(launched)


@pytest.mark.parametrize("forks", [False, True])
def test_an_ephemeral_lite_stops_when_the_application_holding_it_is_killed(
    tmp_path: Path, forks: bool
) -> None:
    """With `forks`, a worker forked from the application lives on: it holds no end of
    Lite's pipe."""
    run = _Run(tmp_path)
    application, worker = tmp_path / "stand_in_application.py", tmp_path / "worker.pid"
    application.write_text(_APPLICATION)
    holder = run.start([str(application), *run.lite, *([str(worker)] if forks else [])])
    forked = 0
    try:
        # The file is there, whole, once Lite serves.
        ready = run.until("Lite did not serve", lambda: list(run.tmp.glob("*/ready.json")), holder)
        known = _serving(ready[0])
        (data,) = run.directories()
        assert data == Path(known["path"]) and _answers(known["url"])
        if forks:
            forked = int(
                run.until(
                    "no worker was forked", lambda: worker.exists() and worker.read_text(), holder
                )
            )
        holder.kill()  # no `finally` of the application runs
        holder.wait()
        run.until("Lite outlived the application", lambda: not run.directories())
        assert not ready[0].exists() and not _answers(known["url"])
        assert list(run.home.iterdir()) == []
        # What stays is the application's own: the directory that holds Lite's output.
        assert [p.name for p in run.tmp.glob("*/*")] == ["lite.log"]
        if forks:
            os.kill(forked, 0)  # still running
    finally:
        _end(holder)
        if forked:
            with contextlib.suppress(ProcessLookupError):
                os.kill(forked, signal.SIGKILL)
        for left in run.tmp.glob("*/ready.json"):  # a Lite the application left behind
            if pid := _serving(left).get("pid"):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
