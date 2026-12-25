"""`loom code backfill` and `loom code reconcile --heal` hold the entry's refresh lease in
both modes: the one code.refresh and the Postgres-mode ingest pass hold while they write an
entry's rows and `loom code ship` takes to read them. The backfill holds it from before it
resolves the head until its `--workers` processes have closed; the heal from before it
fetches and resolves the head to its end. Under ClickHouse alone a lease store that does not
answer leaves the run to go on without it, as code.refresh does; in Postgres mode the run
stops."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import multiprocessing
import os
import signal
import threading
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import code_backfill, code_backfill_workers, code_maintenance
from server.cli._proc import TERMINATED_EXIT
from server.code.app.index import dependents, gitrepo, reconcile
from server.core import leases, pg
from server.workers.registry import pass_deadline_seconds
from tests.unit.code_fixtures import repo_config
from tests.unit.test_cli_backfill_second_pass import _PATHS, _backfill, _harness

_NAME = "code_refresh:acme/code-x"
_CLUSTER_LEASE = leases.cluster_lease  # before a harness stubs it

_MODES = pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])


def _held_lease(monkeypatch: pytest.MonkeyPatch, seen: list[str] | None = None) -> dict[str, Any]:
    """A refresh lease that records each take, in `seen` too, and whether it is held now."""
    lease: dict[str, Any] = {"held": False, "taken": []}

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float, **options: Any) -> AsyncIterator[None]:
        lease["taken"].append((name, options["wait_s"]))
        if seen is not None:
            seen.append(f"take {name}")
        lease["held"] = True
        try:
            yield None
        finally:
            lease["held"] = False

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    return lease


def _refused(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    @contextlib.asynccontextmanager
    async def refused(name: str, **_k: Any) -> AsyncIterator[None]:
        raise error
        yield None

    monkeypatch.setattr(leases, "cluster_lease", refused)


def _recorded(monkeypatch: pytest.MonkeyPatch, lease: dict[str, Any], seen: list[str]) -> None:
    """Record, for each step of the run, whether the lease was held when it ran."""

    def wrapped(name: str) -> None:
        inner = getattr(code_backfill, name)

        async def step(*a: Any, **k: Any) -> Any:
            seen.append(f"{name}:{lease['held']}")
            return await inner(*a, **k)

        monkeypatch.setattr(code_backfill, name, step)

    for name in ("_backfill_head", "_held_batch", "_second_edge_pass", "_close_index"):
        wrapped(name)

    @contextlib.asynccontextmanager
    async def workers(*_a: Any) -> AsyncIterator[None]:
        yield None
        seen.append(f"workers closed:{lease['held']}")

    monkeypatch.setattr(code_backfill, "_workers_for", workers)


@_MODES
def test_a_backfill_writes_under_the_entrys_refresh_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, postgres: bool
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    lease = _held_lease(monkeypatch)
    seen: list[str] = []
    _recorded(monkeypatch, lease, seen)
    assert _backfill() == 0
    assert lease["taken"] == [(_NAME, pass_deadline_seconds("code_ingest"))]
    assert seen == [
        "_backfill_head:True",
        *["_held_batch:True"] * 4,
        "_second_edge_pass:True",
        "_close_index:True",
        "workers closed:True",
    ]
    assert not lease["held"]
    assert store.state["git_head"] == "f" * 40


@pytest.mark.parametrize(
    ("postgres", "error"),
    [
        (True, leases.LeaseBusy(_NAME)),
        (False, leases.LeaseBusy(_NAME)),
        (True, leases.LeaseUnavailable(_NAME)),
    ],
    ids=["busy-postgres", "busy-clickhouse", "unavailable-postgres"],
)
def test_a_lease_it_cannot_take_stops_the_backfill_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    postgres: bool,
    error: Exception,
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _refused(monkeypatch, error)
    seen: list[str] = []
    _recorded(monkeypatch, {"held": False}, seen)
    assert _backfill() == 1
    assert seen == []
    assert plan["batches"] == []
    assert store.state == {}
    assert f"the refresh lease {_NAME}" in capsys.readouterr().err


def test_under_clickhouse_alone_a_backfill_goes_on_when_the_lease_store_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _refused(monkeypatch, leases.LeaseUnavailable(_NAME))
    assert _backfill() == 0
    assert len(plan["batches"]) == 4
    assert store.state["git_head"] == "f" * 40
    assert "going on without it" in capsys.readouterr().err


@_MODES
def test_a_backfill_refused_for_its_embedder_does_not_wait_for_the_lease(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    postgres: bool,
) -> None:
    _store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    lease = _held_lease(monkeypatch)
    seen: list[str] = []
    _recorded(monkeypatch, lease, seen)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder",
        lambda: SimpleNamespace(model_name="fake-ngram-8"),
    )
    assert _backfill(embed=True) == 2
    assert lease["taken"] == []
    assert seen == []
    assert plan["batches"] == []
    assert "refusing to backfill with the fake embedder" in capsys.readouterr().err


def _lost_when(monkeypatch: pytest.MonkeyPatch, postgres: bool, lost: Callable[[], bool]) -> None:
    """The mode's real lease, whose renewals the store refuses once `lost()` holds."""
    monkeypatch.setattr(leases, "cluster_lease", _CLUSTER_LEASE)

    async def renewal() -> bool:
        return not lost()

    async def take(name: str, *, ttl_s: float, **_k: Any) -> leases.Lease:
        lease = leases.RowLease(name, ttl_s=3) if postgres else leases.Lease(name, ttl_s=3)
        lease._on_thread = False  # renewed from a task on this loop, with no client
        lease._renewed = time.monotonic()
        monkeypatch.setattr(lease, "_try_renew", renewal)
        return lease

    monkeypatch.setattr(leases, "take", take)


@_MODES
def test_a_backfill_that_loses_the_lease_stops_at_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    postgres: bool,
) -> None:
    """The lease is lost once the first batch is written: `Lease.renewed` cancels the run
    in that batch, and it writes nothing after."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _lost_when(monkeypatch, postgres, lambda: bool(plan["batches"]))
    inner = code_backfill._held_batch

    async def batch(*a: Any, **k: Any) -> Any:
        written = await inner(*a, **k)
        await asyncio.sleep(10)  # the next renewal, half a second away, loses the lease
        return written

    monkeypatch.setattr(code_backfill, "_held_batch", batch)
    assert _backfill(concurrency=1) == 1
    assert plan["batches"] == ["f0.py"]
    assert plan["edges"] == 0
    assert "git_head" not in store.state
    assert f"the lease {_NAME} was lost" in capsys.readouterr().err


def _retiring_worker(code: int, lost: threading.Event) -> code_backfill_workers._Worker:
    """A worker process, ready at once, that retires once the run has closed its pipe and
    `lost` is set, then exits `code`."""
    mine, theirs = multiprocessing.Pipe()
    theirs.send(("ready",))
    exited, exiting = os.pipe()

    def retire() -> None:
        with contextlib.suppress(EOFError):
            theirs.recv()
        lost.wait(30)
        time.sleep(0.2)  # the loss cancels the run's wait for this exit first
        os.close(exiting)

    threading.Thread(target=retire, daemon=True).start()
    process = SimpleNamespace(sentinel=exited, exitcode=code, join=lambda: None)
    return code_backfill_workers._Worker(number=1, process=process, conn=mine)


@_MODES
@pytest.mark.parametrize("code", [0, 1], ids=["retired", "failed"])
def test_a_backfill_that_loses_the_lease_while_its_workers_retire_takes_their_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    postgres: bool,
    code: int,
) -> None:
    """The lease is lost while the run's worker retires, after the run's watermark and
    records are written. A worker that exits 0 has drained its writes too: the run's own
    exit stands, with a note, and no rerun is asked for. One that exits non-zero fails the
    run, as it does with the lease kept. Fails while every loss exits 1, or while a loss
    hides the worker's exit."""
    store, _plan = _harness(monkeypatch, tmp_path, _PATHS)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    lost = threading.Event()
    worker = _retiring_worker(code, lost)

    def retiring() -> bool:
        if worker.conn.closed:  # the next renewal, half a second away, is refused
            lost.set()
        return lost.is_set()

    _lost_when(monkeypatch, postgres, retiring)
    monkeypatch.setattr(code_backfill_workers, "_start", lambda *_a: worker)

    @contextlib.asynccontextmanager
    async def workers(*_a: Any) -> AsyncIterator[None]:
        # The real retirement; the run writes its batches in this process.
        async with code_backfill_workers.opened(1, argparse.Namespace(), "f" * 40):
            yield None

    monkeypatch.setattr(code_backfill, "_workers_for", workers)
    try:
        if code:
            with pytest.raises(SystemExit, match="did not retire cleanly .worker 1 exited 1"):
                _backfill()
        else:
            assert _backfill() == 0
            err = capsys.readouterr().err
            assert f"the lease {_NAME} was lost after the run's last write" in err
            assert "run it again" not in err
    finally:
        os.close(worker.process.sentinel)
    assert store.state["git_head"] == "f" * 40


@pytest.mark.parametrize(
    "code",
    [130, TERMINATED_EXIT, -signal.SIGTERM, 1],
    ids=["ctrl-c", "sigterm", "killed-by-sigterm", "failed"],
)
def test_an_interrupt_while_the_workers_retire_stays_an_interrupt(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A Ctrl-C or a SIGTERM to the process group cancels the run while its worker retires
    and stops the worker too: the run's cancellation stands, so the run exits 130 or 143.
    A worker that failed for its own reason fails the run. Fails while an interrupted
    worker turns the run into one whose workers did not retire cleanly."""
    interrupted = threading.Event()
    worker = _retiring_worker(code, interrupted)
    monkeypatch.setattr(code_backfill_workers, "_start", lambda *_a: worker)
    close = code_backfill_workers._close

    async def closed_then_interrupted(workers: list[Any]) -> list[int]:
        if not interrupted.is_set():  # the signal lands once the run waits for their exits
            run = asyncio.current_task()
            assert run is not None
            asyncio.get_running_loop().call_soon(run.cancel)
            interrupted.set()
        return await close(workers)

    monkeypatch.setattr(code_backfill_workers, "_close", closed_then_interrupted)

    async def retire() -> None:
        async with code_backfill_workers.opened(1, argparse.Namespace(), "f" * 40):
            pass

    try:
        if code == 1:
            with pytest.raises(SystemExit, match="did not retire cleanly .worker 1 exited 1"):
                asyncio.run(retire())
        else:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(retire())
    finally:
        os.close(worker.process.sentinel)


def _reconcile_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, stale: list[str], owed: dict[str, Any]
) -> list[str]:
    """`loom code reconcile --heal` on stubbed stores: the record of owed dependents is
    `owed`, and each connect, take of the lease, fetch, read of the head and of the record,
    and heal is seen in order. The head is `e…` before the lease is held and `f…` once it
    is, as when the holder the run waited for indexed a newer commit."""
    seen: list[str] = []
    lease = _held_lease(monkeypatch, seen)
    cfg = repo_config(org="acme", namespace="code-x", git_dir=str(tmp_path))

    async def connect(*_a: Any, **_k: Any) -> None:
        seen.append("connect")

    async def fetch(*_a: Any, **_k: Any) -> None:
        seen.append(f"fetch:{lease['held']}")

    async def head(*_a: Any) -> str:
        seen.append(f"head:{lease['held']}")
        return "f" * 40 if lease["held"] else "e" * 40

    async def found(*_a: Any, **_k: Any) -> reconcile.ReconcileResult:
        return reconcile.ReconcileResult(head="f" * 40, paths_total=9, stale=list(stale))

    async def read_owed_record(*_a: Any) -> tuple[dict[str, Any], str]:
        seen.append(f"read_owed:{lease['held']}")
        return owed, ""

    async def heal(_repo: Any, _cfg: Any, at: str, todo: list[str], *_a: Any, **_k: Any) -> int:
        seen.append(f"heal {todo} @{at[0]}:{lease['held']}")
        return 0

    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(code_maintenance, "connect_declared", connect)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: object())
    monkeypatch.setattr(gitrepo, "fetch", fetch)
    monkeypatch.setattr(gitrepo, "head_sha", head)
    monkeypatch.setattr(reconcile, "find_stale_paths", found)
    monkeypatch.setattr(dependents, "read_owed_record", read_owed_record)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="m")
    )
    monkeypatch.setattr(code_maintenance, "_heal_owing", heal)
    return seen


def _reconcile(heal: bool = True) -> int:
    args = argparse.Namespace(
        org="acme", namespace="code-x", heal=heal, no_fetch=False, max_commits=10, show=0, limit=0
    )
    return asyncio.run(code_maintenance._reconcile(args))


@_MODES
def test_a_heal_resolves_the_head_and_writes_under_the_entrys_refresh_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, postgres: bool
) -> None:
    """The fetch, the head, the record and the heal all run once the lease is held, so the
    heal writes at the head the holder it waited for left, not at an older one."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    seen = _reconcile_harness(monkeypatch, tmp_path, ["a.py"], {})
    assert _reconcile() == 0
    assert seen == [
        "connect",
        f"take {_NAME}",
        "fetch:True",
        "head:True",
        "read_owed:True",
        "heal ['a.py'] @f:True",
    ]


def test_a_heal_with_nothing_stale_or_owed_writes_nothing_and_a_read_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    seen = _reconcile_harness(monkeypatch, tmp_path, [], {})
    assert _reconcile() == 0
    assert seen == ["connect", f"take {_NAME}", "fetch:True", "head:True", "read_owed:True"]
    seen.clear()
    assert _reconcile(heal=False) == 0
    assert seen == ["connect", "fetch:False", "head:False"]


def test_a_heal_runs_what_an_earlier_heal_owes_under_the_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    seen = _reconcile_harness(monkeypatch, tmp_path, [], {"b.py": []})
    assert _reconcile() == 0
    assert seen == [
        "connect",
        f"take {_NAME}",
        "fetch:True",
        "head:True",
        "read_owed:True",
        "heal [] @f:True",
    ]


def test_a_heal_whose_lease_stays_held_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _reconcile_harness(monkeypatch, tmp_path, ["a.py"], {})
    _refused(monkeypatch, leases.LeaseBusy(_NAME))
    assert _reconcile() == 1
    assert seen == ["connect"]
    assert f"the refresh lease {_NAME} stayed held" in capsys.readouterr().err


@_MODES
def test_a_heal_refused_for_its_embedder_does_not_wait_for_the_lease(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    postgres: bool,
) -> None:
    """Refused before the connect, the lease, the fetch and the stale-path scan, even with
    nothing stale or owed: on a recording cell the connect would record the org."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    seen = _reconcile_harness(monkeypatch, tmp_path, [], {})
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder",
        lambda: SimpleNamespace(model_name="fake-ngram-8"),
    )
    assert _reconcile() == 2
    assert seen == []
    assert "refusing to heal with the fake embedder" in capsys.readouterr().err
