"""A later process on the same host proves a provider participant stopped
(server/core/provider_process.py `proves_stopped`), and retires it
(server/insights/app/provider_barrier.py `retire_dead_here`)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from server.core import provider_process as pp
from server.insights.app import provider_barrier as barrier

pytestmark = pytest.mark.skipif(not pp.host_proof(), reason="this host gives no process identity")


_KEYS = ("host", "boot", "container", "pidns", "pid", "start", "namespace", "pod")


def _with(**part: str) -> str:
    fields = dict(zip(_KEYS, pp.host_proof().split("|"), strict=True)) | part
    return "|".join(fields[k] for k in _KEYS)


def _dead_pid() -> str:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return str(child.pid)


def test_a_running_process_is_never_proven_stopped() -> None:
    assert not pp.proves_stopped(pp.host_proof())
    assert not pp.proves_stopped(_with(pid=str(os.getppid()), start=pp._start_ticks(os.getppid())))


def test_a_pid_that_exited_or_was_reused_is_proven_stopped() -> None:
    assert pp.proves_stopped(_with(pid=_dead_pid()))
    assert pp.proves_stopped(_with(start="1"))  # the pid now runs a later process


@pytest.mark.parametrize("error", [PermissionError, OSError, IndexError])
def test_a_process_that_cannot_be_inspected_is_never_proven_stopped(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def _unreadable(pid: int | str) -> str:
        if str(pid) == str(os.getppid()):
            raise error("no access")
        return real(pid)

    real = pp._start_ticks
    monkeypatch.setattr(pp, "_start_ticks", _unreadable)
    assert not pp.proves_stopped(_with(pid=str(os.getppid()), start="1"))


def test_a_pid_this_process_may_not_signal_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    def _eperm(pid: int, sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(pp.os, "kill", _eperm)
    monkeypatch.setattr(pp, "_start_ticks", lambda pid: (_ for _ in ()).throw(PermissionError()))
    assert not pp.proves_stopped(_with(pid=_dead_pid()))


def test_a_changed_container_pid_namespace_does_not_prove_the_old_process_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pp, "_container", lambda: "c" * 64)
    monkeypatch.setattr(pp, "_host_pidns", lambda proc="/proc": None)  # not on the host
    assert not pp.proves_stopped(_with(container="c" * 64, pidns="1"))


@pytest.mark.parametrize("theirs", ["d" * 64, ""])
def test_another_container_with_this_host_name_is_never_proven_stopped(
    monkeypatch: pytest.MonkeyPatch, theirs: str
) -> None:
    """Host networking, or two containers of one pod, share a host name and boot:
    a pid namespace of another container proves nothing about its processes."""
    monkeypatch.setattr(pp, "_host_pidns", lambda proc="/proc": None)  # not on the host
    monkeypatch.setattr(pp, "_container", lambda: "c" * 64)
    assert not pp.proves_stopped(_with(container=theirs, pidns="1"))
    monkeypatch.setattr(pp, "_container", lambda: "")
    assert not pp.proves_stopped(_with(container="", pidns="1"))


def test_the_container_id_is_read_from_the_mounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import builtins

    docker = "907 896 259:1 /var/lib/docker/containers/" + "a" * 64 + "/hostname /etc/hostname rw\n"
    kube = (
        "1 2 0:1 /var/lib/kubelet/pods/0b6f2c1e-1111-2222-3333-444455556666/containers/"
        "loom/0f1e /dev/termination-log rw\n"
    )
    real_open = builtins.open
    for mounts, want in (
        (docker, "a" * 64),
        (kube, "0b6f2c1e-1111-2222-3333-444455556666/loom"),
        ("", ""),
    ):
        f = tmp_path / "mountinfo"
        f.write_text(mounts)
        monkeypatch.setattr(
            builtins,
            "open",
            lambda p, *a, _f=f, **k: real_open(_f if p == "/proc/self/mountinfo" else p, *a, **k),
        )
        assert pp._container() == want


@pytest.mark.parametrize(
    "part",
    [
        pytest.param(
            {"host": "elsewhere"},
            marks=pytest.mark.skipif(
                sys.platform == "darwin", reason="a Mac's boot session id alone names its boot"
            ),
        ),
        {"boot": "another-boot"},
    ],
)
def test_another_host_or_boot_proves_nothing(part: dict[str, str]) -> None:
    assert not pp.proves_stopped(_with(pid=_dead_pid(), **part))


@pytest.mark.parametrize("proof", ["", "a|b", "h|b|p|1|2", "pre-heartbeat build"])
def test_a_row_without_a_proof_proves_nothing(proof: str) -> None:
    assert not pp.proves_stopped(proof)


def _row(participant: UUID, proof: str, **over: Any) -> dict[str, Any]:
    return {
        "participant_id": participant,
        "transition_id": UUID(int=0),
        "state": "running",
        "version": 5,
        "expired": False,
        "host_proof": proof,
        **over,
    }


def _deployment(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The ClickHouse `_default_client` reads, which records its authority, with no query
    of any participant running and nothing retired yet."""
    from types import SimpleNamespace

    from server.core import pg_profile
    from server.settings import settings

    async def authority(sql, params=None):
        assert sql == pg_profile._CH_RECORD
        return {"authority": "clickhouse", "deployment_id": str(UUID(int=1)), "epoch": 1}

    client = SimpleNamespace(query_one=authority)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(barrier, "_default_client", lambda: client)
    monkeypatch.setattr(barrier, "running_queries", AsyncMock(return_value=0))
    monkeypatch.setattr(barrier, "record_retirement", AsyncMock())
    monkeypatch.setattr(barrier, "_last_here", -float("inf"))
    return client


@pytest.mark.asyncio
async def test_this_host_retires_its_dead_participants_once_their_queries_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _deployment(monkeypatch)
    me, dead, busy, paused, remote = (uuid4() for _ in range(5))
    monkeypatch.setattr(barrier, "process_identity", lambda: me)
    gone = _with(pid=_dead_pid())
    last_beat = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [
        _row(me, pp.host_proof()),
        _row(dead, gone, heartbeat_at=last_beat),
        _row(busy, gone),
        _row(paused, _with(pid=str(os.getppid()), start=pp._start_ticks(os.getppid()))),
        _row(remote, _with(host="elsewhere", boot="another-boot", pid=_dead_pid())),
    ]
    monkeypatch.setattr(barrier, "participants", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        barrier,
        "running_queries",
        AsyncMock(side_effect=lambda p, **_scope: int(str(p) == str(busy))),
    )
    record = barrier.record_retirement
    assert await barrier.retire_dead_here(end=monotonic() + 1, now=100.0) == 1
    record.assert_awaited_once()
    # The retired row keeps the dead participant's last beat, not the time of its retirement.
    assert record.await_args.kwargs == {"ch": client, "last_beat": last_beat}
    proof = record.await_args.args[0]
    assert proof.participant == dead and proof.after == 5
    assert proof.host_proof == pp.certified(gone)
    assert (
        await barrier.retire_dead_here(end=monotonic() + 1, now=100.0 + barrier.HERE_S / 2) == 0
    )  # throttled


@pytest.fixture
def fresh_boot_read() -> Iterator[None]:
    """Drop this process's kept boot and PID namespace before and after a test that
    patches their read."""
    pp._boot_and_pidns.cache_clear()
    yield
    pp._boot_and_pidns.cache_clear()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_boot_read")
async def test_rows_of_another_namespace_are_skipped_with_no_system_call_per_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server in a container shares its ClickHouse with many short commands on its host
    and with other containers, whose processes it cannot judge: it skips each such row from
    the text of its proof, having read its own boot and PID namespace once, and holds the
    loop briefly."""
    import time

    _deployment(monkeypatch)
    reads: list[int] = []

    def read() -> tuple[str, str]:
        reads.append(1)
        return "boot-1", "4026532266"  # a container's PID namespace

    def probed(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a process outside this container was probed: {args}")

    monkeypatch.setattr(pp, "_read_boot_and_pidns", read)
    monkeypatch.setattr(pp.socket, "gethostname", probed)
    monkeypatch.setattr(pp, "_pid_stopped", probed)
    monkeypatch.setattr(pp, "namespace_census", probed)
    on_host = [f"host|boot-1||{pp._INITIAL_PIDNS}|{1000 + n}|{n}||" for n in range(10_000)]
    other_container = [f"c|boot-1|{'c' * 64}|4026532300|{n}|{n}||" for n in range(10_000)]
    rows = [_row(uuid4(), proof) for proof in on_host + other_container]
    participants = AsyncMock(return_value=rows)
    monkeypatch.setattr(barrier, "participants", participants)
    started = time.thread_time()
    assert await barrier.retire_dead_here(end=monotonic() + 30, now=100.0) == 0
    assert time.thread_time() - started < 0.5
    assert len(reads) == 1
    # Only this boot's rows are read: no process proves anything about another boot.
    assert participants.await_args.kwargs["boot"] == "boot-1"
    barrier.record_retirement.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_boot_read")
async def test_a_failed_read_of_its_own_boot_reads_no_row_and_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process that could not read its own boot judges no proof, so it reads no
    participant; the next call reads again, and the first read that works is kept."""
    _deployment(monkeypatch)
    results: list[Any] = [OSError("too many open files"), ("boot-1", "4026532266")]

    def read() -> tuple[str, str]:
        result = results.pop(0)
        if isinstance(result, OSError):
            raise result
        return result

    monkeypatch.setattr(pp, "_read_boot_and_pidns", read)
    participants = AsyncMock(return_value=[])
    monkeypatch.setattr(barrier, "participants", participants)
    assert await barrier.retire_dead_on_host(end=monotonic() + 1) == 0
    participants.assert_not_awaited()
    assert await barrier.retire_dead_on_host(end=monotonic() + 1) == 0
    assert participants.await_args.kwargs["boot"] == "boot-1"
    assert pp.this_boot() == "boot-1" and results == []  # kept: no third read


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX")
@pytest.mark.usefixtures("fresh_boot_read")
def test_a_forked_child_reads_its_own_boot_and_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pp, "_read_boot_and_pidns", lambda: ("boot-1", "4026532266"))
    assert pp._boot_and_pidns() == ("boot-1", "4026532266")
    monkeypatch.setattr(pp, "_read_boot_and_pidns", lambda: ("boot-1", "4026532267"))
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            code = 0 if pp._boot_and_pidns() == ("boot-1", "4026532267") else 1
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.WEXITSTATUS(status) == 0
    assert pp._boot_and_pidns() == ("boot-1", "4026532266")  # the parent keeps its own


@pytest.mark.asyncio
async def test_the_read_of_one_boots_rows_binds_the_boot() -> None:
    from types import SimpleNamespace

    from server.insights.store import provider_participants as store

    client = SimpleNamespace(query_all=AsyncMock(return_value=[]))
    assert await store.participants(ch=client, boot="b00t-1") == []
    sql, params = client.query_all.await_args.args
    assert sql.startswith(store.PARTICIPANTS_SQL)
    assert sql.endswith(" AND arrayElement(splitByChar('|', host_proof), 2) = {boot:String}")
    assert params == {"boot": "b00t-1"} and "b00t-1" not in sql


@pytest.mark.asyncio
async def test_only_a_judgeable_dead_process_is_retired_and_the_loop_runs_between_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    _deployment(monkeypatch)
    me, dead, other_namespace, other_boot = (uuid4() for _ in range(4))
    monkeypatch.setattr(barrier, "process_identity", lambda: me)
    pid = _dead_pid()
    gone = _with(pid=pid)
    rows = [
        _row(me, pp.host_proof()),
        _row(other_namespace, _with(container="", pidns="1", pid=_dead_pid())),
        _row(other_boot, _with(boot="another-boot", pid=_dead_pid())),
        _row(dead, gone),
    ]
    monkeypatch.setattr(barrier, "participants", AsyncMock(return_value=rows))
    probed: list[str] = []

    def pid_stopped(pid: str, start: str) -> bool:
        probed.append(pid)
        return real(pid, start)

    real = pp._pid_stopped
    monkeypatch.setattr(pp, "_pid_stopped", pid_stopped)
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    ticker = asyncio.create_task(tick())
    try:
        assert await barrier.retire_dead_here(end=monotonic() + 1, now=100.0) == 1
    finally:
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)
    assert ticks > 1  # the loop ran while the rows were checked
    assert set(probed) == {pid}  # never the other rows' dead pids
    proof = barrier.record_retirement.await_args.args[0]
    assert proof.participant == dead and proof.after == 5
    assert proof.host_proof == pp.certified(gone) and proof.evidence == ""
    barrier.record_retirement.assert_awaited_once()


def _enroll() -> None:
    from server.core import retirement

    retirement.get_gate().enrolled = True


@pytest.mark.asyncio
async def test_a_command_retires_an_earlier_command_on_its_host_that_was_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command killed before its shutdown leaves its row, which a server in a container
    can never prove stopped: the next command on the host retires it after its work."""
    from server.insights.app import provider_command as command

    _deployment(monkeypatch)
    killed, running = uuid4(), uuid4()
    rows = [
        _row(killed, _with(pid=_dead_pid())),
        _row(running, _with(pid=str(os.getppid()), start=pp._start_ticks(os.getppid()))),
    ]
    monkeypatch.setattr(barrier, "participants", AsyncMock(return_value=rows))
    events: list[str] = []
    monkeypatch.setattr(command, "register_process", AsyncMock(side_effect=_enroll))
    monkeypatch.setattr(
        command, "_finish_participant", AsyncMock(side_effect=lambda: events.append("finished"))
    )
    monkeypatch.setattr(
        barrier,
        "record_retirement",
        AsyncMock(side_effect=lambda proof, **_: events.append(f"retired {proof.participant}")),
    )
    async with command.participant_command():
        events.append("work")
    assert events == ["work", f"retired {killed}", "finished"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, RuntimeError])
async def test_a_command_whose_check_of_its_host_fails_still_succeeds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: type[Exception]
) -> None:
    from server.insights.app import provider_command as command

    _deployment(monkeypatch)
    monkeypatch.setattr(barrier, "participants", AsyncMock(side_effect=failure("cut off")))
    monkeypatch.setattr(command, "register_process", AsyncMock(side_effect=_enroll))
    monkeypatch.setattr(command, "_finish_participant", AsyncMock())
    with caplog.at_level("WARNING", logger=command.__name__):
        async with command.participant_command():
            pass
    command._finish_participant.assert_awaited_once()
    # Running out of time is no failure: the next command goes on with the rows left.
    assert ("not retired" in caplog.text) is (failure is RuntimeError)


@pytest.mark.asyncio
async def test_a_command_whose_work_failed_does_not_check_its_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.insights.app import provider_command as command

    _deployment(monkeypatch)
    participants = AsyncMock(return_value=[])
    monkeypatch.setattr(barrier, "participants", participants)
    monkeypatch.setattr(command, "register_process", AsyncMock(side_effect=_enroll))
    monkeypatch.setattr(command, "_finish_participant", AsyncMock())
    with pytest.raises(RuntimeError, match="the work failed"):
        async with command.participant_command():
            raise RuntimeError("the work failed")
    participants.assert_not_awaited()
    command._finish_participant.assert_awaited_once()


def _fresh_process_stat(
    monkeypatch: pytest.MonkeyPatch, text: str, error: type[Exception] | None = None
) -> str:
    """Hold the first birth check steady and supply the subsequent kernel record."""
    from io import StringIO

    monkeypatch.setattr(pp.socket, "gethostname", lambda: "host")
    monkeypatch.setattr(pp, "_boot_and_pidns", lambda: ("boot", "77"))
    monkeypatch.setattr(pp.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(pp, "_start_ticks", lambda pid: "900")

    def fresh_open(path: str, *args: Any, **kwargs: Any) -> StringIO:
        assert path == "/proc/424242/stat"
        if error is not None:
            raise error("uninspectable fresh process record")
        return StringIO(text)

    monkeypatch.setattr(pp, "open", fresh_open, raising=False)
    return "host|boot|container|77|424242|900||"


def _process_stat_record(state: str = "Z", threads: str = "1", start: str = "900") -> str:
    fields = ["0"] * 20
    fields[0], fields[17], fields[19] = state, threads, start
    return "424242 (owned child) " + " ".join(fields)


def test_an_exact_single_thread_zombie_record_proves_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    proof = _fresh_process_stat(monkeypatch, _process_stat_record())
    assert pp.proves_stopped(proof)


@pytest.mark.parametrize(
    "record",
    [
        _process_stat_record(threads="0"),
        _process_stat_record(threads="2"),
        _process_stat_record(threads="-1"),
        _process_stat_record(threads="unknown"),
        _process_stat_record(threads="1.0"),
        *[_process_stat_record(state=state) for state in ("S", "D", "R", "T", "t", "X")],
        _process_stat_record(start="901"),
        _process_stat_record(start="unknown"),
        "424242 (owned child) Z",
        "unparseable kernel record",
    ],
)
def test_fresh_kernel_record_must_prove_the_same_single_thread_exit(
    monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    proof = _fresh_process_stat(monkeypatch, record)
    assert not pp.proves_stopped(proof)


@pytest.mark.parametrize("error", [PermissionError, OSError, IndexError])
def test_unreadable_fresh_kernel_record_never_proves_exit(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    proof = _fresh_process_stat(monkeypatch, _process_stat_record(), error)
    assert not pp.proves_stopped(proof)
