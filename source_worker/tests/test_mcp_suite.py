"""The MCP conformance suite runner. Unmarked: a stub suite command stands in for the
suite, for what the runner passes it, what it reads of its exit, where what it prints
goes, and how it ends a run past its time or cancelled. Marked `mcp_suite`: the pinned
suite itself against the model upstream's MCP server, directly with the baseline of what
the model does not serve, and through the relay, which lets the read-only scenarios
through and no tool call."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import shutil
import socket
import stat
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest
import uvicorn
from conftest import SUITE_DIR
from loom_source_worker.conformance import mcp_suite
from loom_source_worker.conformance.harness import CheckResult
from loom_source_worker.conformance.mcp_relay import relay
from loom_source_worker.conformance.mcp_suite import (
    LIVE_SCENARIOS,
    SPEC_VERSION,
    SUITE_COMMAND,
    run_suite,
)
from mcp.types import LATEST_PROTOCOL_VERSION
from model_upstream import ModelUpstream, mcp_app
from starlette.applications import Starlette

BASELINE = Path(__file__).parent / "fixtures" / "mcp_suite_baseline.yml"


def test_the_suite_judges_the_revision_the_worker_asks_for() -> None:
    assert SPEC_VERSION == LATEST_PROTOCOL_VERSION


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A suite directory whose command is a shell script the test writes, with a
    stand-in `node` first on the path. The script's arguments and environment are kept
    in `tmp_path`."""
    bin_dir = tmp_path / "bin"
    _executable(bin_dir / "node", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("LOOM_SECRET_OF_THE_CALLER", "kept")
    yield tmp_path / "suite"


def _suite(suite_dir: Path, body: str) -> None:
    _executable(suite_dir / SUITE_COMMAND, f"#!/bin/sh\n{body}\n")


async def test_each_scenario_runs_at_the_revision_with_the_path_alone(
    stub: Path, tmp_path: Path
) -> None:
    calls = tmp_path / "calls"
    _suite(stub, f'echo "$@" >> {calls}\nenv >> {tmp_path / "env"}\nexit 0')
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=LIVE_SCENARIOS, baseline=None
    )
    assert result == CheckResult("mcp_conformance", "passed")
    url_and_revision = f"server --url http://127.0.0.1:1/mcp --spec-version {SPEC_VERSION}"
    assert calls.read_text().splitlines() == [
        f"{url_and_revision} --scenario {scenario}" for scenario in LIVE_SCENARIOS
    ]
    environment = (tmp_path / "env").read_text()
    assert "LOOM_SECRET_OF_THE_CALLER" not in environment
    assert f"PATH={tmp_path / 'bin'}" in environment


async def test_the_active_suite_runs_once_against_the_baseline(stub: Path, tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    _suite(stub, f'echo "$@" >> {calls}')
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=None, baseline=BASELINE
    )
    assert result.outcome == "passed"
    [call] = calls.read_text().splitlines()
    assert call.endswith(f"--spec-version {SPEC_VERSION} --expected-failures {BASELINE.resolve()}")


async def test_the_first_run_that_exits_nonzero_fails_the_check(stub: Path, tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    _suite(stub, f'echo "$@" >> {calls}\nexit 1')
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=LIVE_SCENARIOS, baseline=None
    )
    assert result == CheckResult("mcp_conformance", "failed", "exit_1")
    assert len(calls.read_text().splitlines()) == 1


async def test_what_the_suite_prints_goes_to_the_output_file_alone(
    stub: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _suite(stub, 'echo "tools-list: failed"\necho "the server said no" >&2\nexit 1')
    output = tmp_path / "suite.log"
    with caplog.at_level("DEBUG"):
        result = await run_suite(
            "http://127.0.0.1:1/mcp",
            suite_dir=stub,
            scenarios=LIVE_SCENARIOS,
            baseline=None,
            output=output,
        )
    assert result == CheckResult("mcp_conformance", "failed", "exit_1")
    assert output.read_text() == "tools-list: failed\nthe server said no\n"
    assert "failed" in caplog.text and "the server said no" not in caplog.text


_SPAWNING = "sleep 60 &\necho $! > {started}\nwait"  # a suite that starts a child and waits


async def test_a_run_past_its_time_is_killed_with_what_it_started(
    stub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = tmp_path / "started"
    _suite(stub, _SPAWNING.format(started=started))
    monkeypatch.setattr(mcp_suite, "SUITE_TIMEOUT_S", 1)
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=None, baseline=None
    )
    assert result == CheckResult("mcp_conformance", "failed", "timeout")
    child = int(started.read_text())
    assert await _within_seconds(lambda: not _alive(child))


async def test_a_cancelled_run_is_killed_with_what_it_started(stub: Path, tmp_path: Path) -> None:
    started = tmp_path / "started"
    _suite(stub, _SPAWNING.format(started=started))
    running = asyncio.create_task(
        run_suite("http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=None, baseline=None)
    )
    assert await _within_seconds(lambda: started.exists() and started.read_text().endswith("\n"))
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    child = int(started.read_text())
    assert await _within_seconds(lambda: not _alive(child))


async def _within_seconds(holds: Callable[[], bool], seconds: float = 5) -> bool:
    """Whether `holds` comes to hold within `seconds`."""
    for _ in range(int(seconds / 0.05)):
        if holds():
            return True
        await asyncio.sleep(0.05)
    return holds()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with contextlib.suppress(OSError):
        # A killed child the stub no longer waits for stays a zombie until it is reaped.
        with open(f"/proc/{pid}/stat") as stat_file:
            return stat_file.read().split()[2] != "Z"
    return True


async def test_a_suite_that_cannot_run_is_not_run(
    stub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=None, baseline=None
    )
    assert result == CheckResult("mcp_conformance", "not_run", "suite_missing")

    # Installed but not executable.
    (stub / SUITE_COMMAND).parent.mkdir(parents=True)
    (stub / SUITE_COMMAND).write_text("#!/bin/sh\nexit 0\n")
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=None, baseline=None
    )
    assert result == CheckResult("mcp_conformance", "not_run", "suite_missing")

    _suite(stub, "exit 0")
    monkeypatch.setenv("PATH", str(stub))
    result = await run_suite(
        "http://127.0.0.1:1/mcp", suite_dir=stub, scenarios=None, baseline=None
    )
    assert result == CheckResult("mcp_conformance", "not_run", "node_missing")


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@contextlib.asynccontextmanager
async def _served(app: Starlette) -> AsyncIterator[str]:
    """`app` served on a loopback port while the context is open: its MCP URL."""
    server = _Server(uvicorn.Config(app, log_config=None, access_log=False, http="h11"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        serving.result()
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await serving


async def _loopback(host: str) -> ipaddress.IPv4Address:
    return ipaddress.IPv4Address("127.0.0.1")


def _model() -> ModelUpstream:
    model = ModelUpstream()
    model.create("first page")
    model.create("second page")
    return model


@pytest.mark.mcp_suite
async def test_the_model_upstream_passes_the_suite_but_its_baseline() -> None:
    async with _served(mcp_app(_model())) as url:
        result = await run_suite(url, suite_dir=SUITE_DIR, scenarios=None, baseline=BASELINE)
    assert result == CheckResult("mcp_conformance", "passed")


@pytest.mark.mcp_suite
async def test_a_baseline_entry_the_model_passes_fails_the_suite(tmp_path: Path) -> None:
    stale = tmp_path / "baseline.yml"
    shutil.copy(BASELINE, stale)
    with stale.open("a") as baseline:
        baseline.write("  - tools-list\n")
    async with _served(mcp_app(_model())) as url:
        result = await run_suite(url, suite_dir=SUITE_DIR, scenarios=None, baseline=stale)
    assert result == CheckResult("mcp_conformance", "failed", "exit_1")


@pytest.mark.mcp_suite
async def test_the_relay_passes_the_live_scenarios_and_no_tool_call() -> None:
    called: list[str] = []
    calling = ("tools-call-simple-text",)
    async with _served(mcp_app(_model(), called)) as url:
        async with relay(url, "t0ken", resolve=_loopback) as relayed:
            live = await run_suite(
                relayed, suite_dir=SUITE_DIR, scenarios=LIVE_SCENARIOS, baseline=None
            )
            refused = await run_suite(
                relayed, suite_dir=SUITE_DIR, scenarios=calling, baseline=None
            )
        assert live == CheckResult("mcp_conformance", "passed")
        assert refused == CheckResult("mcp_conformance", "failed", "exit_1")
        assert called == []

        direct = await run_suite(url, suite_dir=SUITE_DIR, scenarios=calling, baseline=None)
    assert direct.outcome == "passed"
    assert called == ["test_simple_text"]
