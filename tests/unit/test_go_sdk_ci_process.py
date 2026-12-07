"""The Go retry integration runner owns its complete subprocess tree."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.integration import test_sdk_go_retries as runner


@pytest.mark.parametrize("setup_step", ["module", "tests"])
@pytest.mark.asyncio
async def test_go_runner_clears_override_after_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup_step: str
) -> None:
    client = AsyncMock()
    client.post.return_value.raise_for_status = Mock()
    context = AsyncMock()
    context.__aenter__.return_value = client
    monkeypatch.setattr(runner.httpx, "AsyncClient", lambda **_: context)
    monkeypatch.setattr(runner.shutil, "which", lambda _: "fake-go")
    failure = Mock(side_effect=OSError("consumer setup failed"))
    if setup_step == "module":
        monkeypatch.setattr(Path, "write_text", failure)
    else:
        monkeypatch.setattr(runner.shutil, "copyfile", failure)
    spawn = AsyncMock()
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(OSError, match="consumer setup failed"):
        await runner.test_go_retries_against_loom(
            "http://unused", lambda **_: "token", SimpleNamespace(), tmp_path
        )
    spawn.assert_not_awaited()
    assert client.post.await_count == 2
    installed, cleared = client.post.await_args_list
    limit = {key: installed.kwargs["json"][key] for key in ("org", "op_class")}
    assert installed.kwargs["json"] == {**limit, "capacity": 1, "rate": 0}
    assert cleared.args == ("/v1/admin/ratelimit.set",)
    assert cleared.kwargs["json"] == {**limit, "clear": True}


@pytest.mark.parametrize("outcome", ["timeout", "cancel", "exited-parent", "failure", "complete"])
@pytest.mark.asyncio
async def test_go_runner_reaps_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    pid_file = tmp_path / "child.pid"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, pathlib, signal\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "while True: signal.pause()\n"
    )
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        "import subprocess, sys\n"
        f"child = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        f"outcome = {outcome!r}\n"
        'if outcome == "failure":\n'
        '    print("reported test failure", flush=True)\n'
        "    sys.exit(1)\n"
        'if outcome in ("complete", "exited-parent"):\n'
        "    for _ in range(4): print('--- PASS: TestLoomRetry', flush=True)\n"
        "    sys.exit(0)\n"
        "child.wait()\n"
    )
    client = AsyncMock()
    client.post.return_value.raise_for_status = Mock()
    context = AsyncMock()
    context.__aenter__.return_value = client
    monkeypatch.setattr(runner.httpx, "AsyncClient", lambda **_: context)
    monkeypatch.setattr(runner.shutil, "which", lambda _: "fake-go")
    processes: list[asyncio.subprocess.Process] = []
    waiting = asyncio.Event()

    async def spawn(*command, **kwargs):
        assert command[:2] == ("fake-go", "test")
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(parent_script),
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            start_new_session=True,
        )
        processes.append(process)
        deadline = asyncio.get_running_loop().time() + 5
        while not pid_file.exists():
            assert asyncio.get_running_loop().time() < deadline, "child did not start"
            await asyncio.sleep(0.01)
        # The actual group choice remains part of the contract under test.
        process.requested_new_session = kwargs.get("start_new_session", False)
        return process

    async def bounded_wait(awaitable, **options):
        assert options == {"timeout": 120}
        waiting.set()
        return await asyncio.wait_for(awaitable, 0.05 if outcome == "timeout" else 5)

    monkeypatch.setattr(
        runner,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=spawn,
            wait_for=bounded_wait,
            subprocess=asyncio.subprocess,
            to_thread=asyncio.to_thread,
        ),
    )
    ch_client = SimpleNamespace(
        query=lambda *_, **__: SimpleNamespace(result_rows=[["a", 1], ["b", 1]])
    )
    task = asyncio.create_task(
        runner.test_go_retries_against_loom(
            "http://unused", lambda **_: "token", ch_client, tmp_path
        )
    )
    child_alive = True
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        if outcome == "cancel":
            task.cancel()
        result = (await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5))[0]
        child_pid = int(pid_file.read_text())
        deadline = asyncio.get_running_loop().time() + 1
        while asyncio.get_running_loop().time() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                child_alive = False
                break
            await asyncio.sleep(0.01)
    finally:
        for process in processes:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert not child_alive, "Go test descendant survived runner cleanup"
    assert processes[0].requested_new_session, "runner did not create an owned session"
    assert processes[0].returncode is not None
    client.post.assert_any_await(
        "/v1/admin/ratelimit.set",
        json={
            "org": client.post.call_args.kwargs["json"]["org"],
            "op_class": "memory.read",
            "clear": True,
        },
    )
    if outcome == "timeout":
        assert isinstance(result, TimeoutError)
    elif outcome == "cancel":
        assert isinstance(result, asyncio.CancelledError)
    elif outcome == "failure":
        assert isinstance(result, AssertionError) and "reported test failure" in str(result)
    else:
        assert result is None
