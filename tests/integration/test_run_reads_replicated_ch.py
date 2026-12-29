"""A run's record on two replicas of one replicated table, each in a database of its own
on this server: a read row stored through one replica with the quorum settings reads back
through the other with sequential consistency, and replies recorded at once are each
stored, the table taking their quorum inserts one at a time. With the second replica
detached the quorum insert fails: a writing bot's content read is refused 503
`run_label_unavailable`, and a person's is served once its plain marker lands, which
`reads_of` reports from the live replica after a restart while the sequential
`read_level` alone does not return it. The label of the person's later write from that run
reads the marker too, before the replica returns: into a target that labels people's
writes, it answers 503 `derivation_pending` and stores nothing."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import ch, ch_errors, request_work
from server.core.ch import describe_cache_clear
from server.core.datetimes import naive_utc_now
from server.core.errors import DerivationPendingError, RunLabelUnavailableError
from server.memory.app import labels, run_reads
from server.memory.store import run_reads as store
from server.observability import metrics, run_context
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.lite_differs("Replicated tables need a replicated cluster; Lite is one node"),
]

GET = OPERATIONS_BY_NAME["memory.get"]
SET = OPERATIONS_BY_NAME["memory.set"]


def _bot(org: str, token: str = "jti-repl") -> AuthInfo:
    """A bot that can write."""
    return AuthInfo(
        subject="sa:repl",
        org=org,
        namespaces=("r1",),
        roles=(Role.WRITER,),
        is_service_account=True,
        token_id=token,
    )


def _person(org: str) -> AuthInfo:
    return AuthInfo(
        subject="p1@example.com",
        org=org,
        namespaces=("r1",),
        roles=(Role.WRITER,),
        is_service_account=False,
        token_id="jti-p1",
    )


@pytest.fixture
def raw() -> Iterator[Any]:
    client = ch_client_from_env()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def replicas(raw: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, str]]:
    """Two replicas of loom.run_reads under one Keeper path, in two databases, each beside
    an empty copy of loom.label_removals; the run takes the first as its schema."""
    tag = uuid.uuid4().hex[:8]
    names = (f"run_reads_r1_{tag}", f"run_reads_r2_{tag}")
    source = settings.ch_database
    engine = raw.query(
        "SELECT engine_full FROM system.tables WHERE database = %(db)s AND name = 'run_reads'",
        parameters={"db": source},
    ).result_rows[0][0]
    try:
        for replica, db in enumerate(names, 1):
            raw.command(f"CREATE DATABASE {db}")
            raw.command(
                f"CREATE TABLE {db}.run_reads AS {source}.run_reads ENGINE = Replicated"
                + str(engine).replace(
                    "MergeTree", f"MergeTree('/loom/tests/run_reads_{tag}', 'r{replica}')", 1
                )
            )
            # Every table but run_reads that a reply's record reads, copied empty: a row served
            # without its label columns makes the record read the org's label removal entries.
            # The gate key's control_state is stubbed in `org`, not copied: a KeeperMap copy
            # keeps loom's Keeper path and its keys.
            raw.command(f"CREATE TABLE {db}.label_removals AS {source}.label_removals")
        describe_cache_clear()
        monkeypatch.setattr(settings, "ch_database", names[0])
        yield names
    finally:
        # Only a replica `_down` detached is reattached, so the drop removes it from Keeper; a
        # setup that failed part way leaves nothing to reattach, and both databases drop.
        detached = raw.query(
            "SELECT database FROM system.detached_tables"
            " WHERE has(%(dbs)s, database) AND table = 'run_reads'",
            parameters={"dbs": list(names)},
        ).result_rows
        for (db,) in detached:
            raw.command(f"ATTACH TABLE {db}.run_reads")
        for db in names:
            raw.command(f"DROP DATABASE IF EXISTS {db} SYNC")
        describe_cache_clear()


@pytest.fixture
async def org(replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A connected client on the first replica, a request with auth on, every replica at
    the table's migration and no namespace settings."""
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)

    async def every_replica_at_the_migration(client: Any, migration: int) -> bool:
        return True

    async def no_settings(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    # The gate opens on that fleet, but its deployment-wide key reads absent and takes no write:
    # a stored key makes a later process with no heartbeat refuse a bot 503 `fleet_unread`.
    async def key_absent() -> bool:
        return False

    async def no_key_write() -> None:
        return None

    monkeypatch.setattr(run_reads.instances, "live_replicas_at", every_replica_at_the_migration)
    monkeypatch.setattr(run_reads, "_gate_state", run_reads.GateState())
    monkeypatch.setattr(store, "gate_opened", key_absent)
    monkeypatch.setattr(store, "note_gate_opened", no_key_write)
    monkeypatch.setattr(run_reads.namespace_labels, "facts", no_settings)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    _restart()
    yield unique_org("runreadsrepl")
    _restart()
    await connected.disconnect()


def _restart() -> None:
    """What a server restart forgets: the reads it recorded and the run families it read."""
    run_reads._seen.clear()
    run_reads._families.clear()


async def _get(auth: AuthInfo, ns: str) -> Any:
    """A memory.get of one item of `ns`, through the transport's handler step."""

    async def handler(input: Any) -> dict[str, Any]:
        request_work.note_served(ns)
        return {"memory": {"namespace": ns, "key": "k"}}

    op = SimpleNamespace(
        name=GET.name,
        row_scoped=GET.row_scoped,
        skip_namespace_authz=GET.skip_namespace_authz,
        input_model=GET.input_model,
        output_model=GET.output_model,
        handler=handler,
    )
    request_work.begin()
    body = SimpleNamespace(org=auth.org, namespace=ns)
    return await gates.handled(op, auth, None, body, transport="http")  # type: ignore[arg-type]


def _down(raw: Any, db: str) -> None:
    raw.command(f"DETACH TABLE {db}.run_reads")


def _incomplete_causes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Each `(cause, marked)` that a reply served after its record failed is counted with."""
    causes: list[tuple[str, bool]] = []

    def count(*, reason: str, marked: bool) -> None:
        causes.append((reason, marked))

    monkeypatch.setattr(metrics, "count_run_reads_incomplete", count)
    return causes


async def test_a_record_stored_through_one_replica_reads_back_through_the_other(
    org: str, replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _get(_bot(org), "r1")
    monkeypatch.setattr(settings, "ch_database", replicas[1])
    _restart()
    with ch.sequential_reads():
        got = await run_reads.reads_of(org, "tok:jti-repl::")
    assert got.entries == frozenset({"r1#0"}) and not got.incomplete


async def test_replies_recorded_at_once_are_each_stored(
    org: str, raw: Any, replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each quorum insert waits for the one ahead of it to reach both replicas: one sent
    while another is open is refused and sent again, never answered as not stored."""
    # A burst's quorum inserts are stored one at a time and its resends slow each one, so its
    # last reply waits for every one ahead of it within one record's wait (`RECORD_WAIT_S`).
    # The burst is sized from one record timed here, to fill a quarter of that wait: at
    # least 2, at most 20.
    began = time.monotonic()
    await _get(_bot(org, "jti-probe"), "r1")
    each = time.monotonic() - began
    n = max(2, min(20, int(store.RECORD_WAIT_S / (4 * each))))
    client = ch.get_client()
    send = client.insert
    codes: list[int | None] = []

    async def insert(table: str, rows: Any, *args: Any, **kw: Any) -> None:
        try:
            await send(table, rows, *args, **kw)
        except Exception as e:  # re-raised: the store decides what each failure means
            codes.append(ch_errors.error_code(e))
            raise

    monkeypatch.setattr(client, "insert", insert)
    await asyncio.gather(*(_get(_bot(org, f"jti-{i}"), "r1") for i in range(n)))
    count = raw.query(
        f"SELECT count() FROM {replicas[1]}.run_reads WHERE org = %(org)s",
        parameters={"org": org},
        settings={"select_sequential_consistency": 1},
    ).result_rows[0][0]
    assert count == n + 1
    assert 286 in codes  # a busy insert was met and resent


async def test_with_one_of_two_replicas_down_a_writing_bot_is_refused(
    org: str, raw: Any, replicas: tuple[str, str]
) -> None:
    _down(raw, replicas[1])
    bot = _bot(org)
    p = run_reads.principal(bot)
    assert p is not None
    row = run_reads._row(org, "run:x", "read", "r1", 0, "", p, run_reads.Ident(actor=p.subject))
    with pytest.raises(store.RunReadsUnavailable):
        await store.insert([row])
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _get(bot, "r1")
    assert refused.value.status_code == 503
    assert refused.value.extra["reason"] == "run_label_unavailable"
    assert refused.value.extra["cause"] == "store_unavailable"
    count = raw.query(
        f"SELECT count() FROM {replicas[0]}.run_reads WHERE org = %(org)s",
        parameters={"org": org},
    ).result_rows[0][0]
    assert count == 0


async def test_with_one_of_two_replicas_down_a_person_is_served_and_the_run_marked(
    org: str, raw: Any, replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = _person(org)
    person = run_reads.principal(auth)
    assert person is not None
    await run_reads.begin(org, "p-run", person)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p-run")
    causes = _incomplete_causes(monkeypatch)
    _down(raw, replicas[1])
    assert await _get(auth, "r1") == {"memory": {"namespace": "r1", "key": "k"}}
    # The run is marked for the lost quorum, not for any other failure of the record.
    assert causes == [("store_unavailable", True)]
    _restart()
    got = await run_reads.reads_of(org, "run:p-run")
    assert got.incomplete and not got.recorded
    since = naive_utc_now() - timedelta(days=1)
    assert await store.read_level(org, ["run:p-run"], 10, since) == []
    assert await store.incomplete_of(org, ["run:p-run"], 10, since) == {("run:p-run", "incomplete")}


async def test_with_one_of_two_replicas_down_a_persons_write_from_the_marked_run_is_pending(
    org: str, raw: Any, replicas: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = _person(org)
    person = run_reads.principal(auth)
    assert person is not None
    await run_reads.begin(org, "p-run", person)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p-run")

    async def labels_people(org: str, namespace: str) -> bool:
        return namespace == "c"

    monkeypatch.setattr(labels.namespace_labels, "label_person_writes", labels_people)
    causes = _incomplete_causes(monkeypatch)
    _down(raw, replicas[1])
    assert await _get(auth, "r1") == {"memory": {"namespace": "r1", "key": "k"}}
    assert causes == [("store_unavailable", True)]
    _restart()
    ctx = labels.WriteContext(org, "c", SET, auth, person, "")
    with pytest.raises(DerivationPendingError) as refused:
        await labels.label_for_write(ctx, labels.Declared())
    detail = refused.value.to_detail()
    assert refused.value.status_code == 503
    assert (detail["reason"], detail["category"], detail["retryable"]) == (
        "derivation_pending",
        "configuration",
        False,
    )
    # The label is computed before anything of the write is stored: the record holds the
    # run's begin row and the marker its lost read left, and nothing else.
    kinds = raw.query(
        f"SELECT kind FROM {replicas[0]}.run_reads WHERE org = %(org)s ORDER BY kind",
        parameters={"org": org},
    ).result_rows
    assert kinds == [("begin",), ("incomplete",)]
