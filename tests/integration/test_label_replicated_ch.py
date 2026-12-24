"""A write's label on replicated tables: a restricted read a bot's token recorded through
one replica is in the label of its next write, computed at once through the other. The
record is a quorum insert and the label reads it with sequential consistency, so no
replica's lag drops a read from a label (docs/architecture/labels.md)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines, namespace_labels
from server.core import ch
from server.core.ch import describe_cache_clear
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, TargetFacts, principal_of
from server.observability import run_context
from server.settings import settings
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.lite_differs("Replicated tables need a replicated cluster; Lite is one node"),
]

X = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
EXPERIMENTAL = SimpleNamespace(name="knowledge.upsert", maturity="experimental")


@pytest.fixture
def replicas() -> Iterator[tuple[str, str]]:
    """Two replicas of one Replicated database holding a ReplicatedMergeTree copy of
    `run_reads`: the names of the databases each replica serves."""
    raw = ch_client_from_env()
    path = f"label_repl_{uuid.uuid4().hex[:8]}"
    names = (f"{path}_r1", f"{path}_r2")
    try:
        for name, replica in zip(names, ("r1", "r2"), strict=True):
            raw.command(
                f"CREATE DATABASE {name} ENGINE = Replicated('/clickhouse/databases/{path}',"
                f" 's1', '{replica}')"
            )
        engine = raw.query(
            "SELECT engine_full FROM system.tables WHERE database = %(db)s AND name = 'run_reads'",
            parameters={"db": settings.ch_database},
        ).result_rows[0][0]
        raw.command(
            f"CREATE TABLE {names[0]}.run_reads AS {settings.ch_database}.run_reads"
            f" ENGINE = Replicated{engine}"
        )
        raw.command(f"SYSTEM SYNC DATABASE REPLICA {names[1]}")
        yield names
    finally:
        for name in names:
            raw.command(f"DROP DATABASE IF EXISTS {name} SYNC")
        raw.close()


async def _no_machine(name: str, **_: Any) -> None:
    return None


async def _ready() -> bool:
    return True


async def _facts(ctx: Any, names: Any) -> TargetFacts:
    return TargetFacts(ctx.target)


@pytest.fixture
async def client(replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(machines, "get", _no_machine)
    monkeypatch.setattr(labels, "target_facts", _facts)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    describe_cache_clear()
    await connected.disconnect()


def _serve_from(monkeypatch: pytest.MonkeyPatch, database: str) -> None:
    monkeypatch.setattr(settings, "ch_database", database)
    describe_cache_clear()


async def test_a_read_recorded_on_one_replica_labels_a_write_on_the_other(
    client: Any, replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("label-repl")
    first, second = replicas
    _serve_from(monkeypatch, first)
    ident = run_reads.Ident(actor=X.subject)
    await run_reads.store.insert(
        [run_reads._row(org, "tok:jti-x::", "read", "r1", 0, "", X, ident)]
    )
    _serve_from(monkeypatch, second)
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, X, "")
    got = await labels.label_for_write(ctx, labels.Declared((), "", None))
    assert (got.entries, got.names) == (("r1#0",), ("r1",))
