"""A read of memory at keys or ids prunes by the namespace names alone and applies the
label condition after the merge (`reads._get_by_key`, `_row_by_id`, `_keys_locate`,
`_newest_by_ids_sql`, `live_heads`), so the rows and bytes it reads grow with a row at the
key that the caller is not served, in a granule the read keeps: another label set's version
of the key in the derived shadow. Those figures reach the caller in the `ch` and `pg` parts
of `Server-Timing` and the request's ledger row. So a request whose label scope can leave
such a row out holds its store figures back (`request_work.withhold_store_parts`), decided
by the scope and never by what the read found. A read under the plain filter or a shadow's
own name holds them back in an org that may hold a labelled row: a table sorts by namespace
name, so once the parts merge, a granule at the edge of a namespace's rows can hold rows of
a derived shadow sorted beside it, which a read at any key there reads too. A read of a
key's or an id's heads whatever its caller reads (a write's head read, its own-writer read,
the pair read under both names) holds them back in an org that may hold a labelled row, and
an id's org-wide holder lookup and the reach checks of the holders it finds run apart from
the request: uncounted, on copies of its memos, noting nothing on it. A keyed record
write's read of the record it replaces (the key's active records on ClickHouse, the key's
head under Postgres) holds them back in every org: what it reads and what the write does
next follow a record that memory.record.query may leave out whatever the org holds.

A defect these fail on: a read at keys or ids under a scope that reads a label set of the
shadow or that leaves rows of the namespace out by their removals, or, in an org that may
hold a labelled row, under the plain filter or a scope that names a shadow, whose request
keeps its store figures, under either memory authority; a write's head read or own-writer
read that keeps them in an org that may hold a labelled row; a read under the plain filter
or a shadow's name, a write's head read or an own-writer read that holds them back in an
org that holds none; a choice
that follows whether the read found a row; a keyed record write's read of the record it
replaces that keeps them in an org that holds no labelled row; a `memory.get_by_id`,
`memory.update_by_id`, `memory.dedup_resolve` or Postgres `memory.record.write` whose
figures tell a row its caller is not served from no row; a check of a namespace an
in-process caller named that counts in nothing; a failure of a gate check of the
org-wide scope or of the publication
requests read that leaves the request unmarked as answered unverified; a lookup that
reads those requests for a caller whose scopes read no requested row; a scope the lookup
builds for a holder that fills the request's memos (a gate check, an item load and its
charge to the item-row bound, an item's collection, a collection's limits) or notes on it
a served shadow, a failed count, a platform grant, a handler check, an audience cut, a
degraded read or a mirror mark; a holder's reach check that fills them (a creator's
grant); and a check such a scope could not verify that its caller hears, that marks the
request or that raises the flag of `namespaces_for_ids`, whatever the holder.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import authz, context, fail_closed, namespace_labels
from server.auth import reach as auth_reach
from server.auth.jwt import AuthInfo
from server.core import grant_cache, label_scope, per_item_scope, pg, request_work
from server.core.diagnostics import private_work
from server.core.label_scope import ItemRef, ItemsChecked, LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.app import item_check, source_access
from server.knowledge.store import mirrors as mirrors_repo
from server.memory import store as memory_repo
from server.memory.api.models_crud import (
    MemoryGetByIdInput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
)
from server.memory.api.models_graph import MemoryDedupResolveInput
from server.memory.api.models_records import MemoryRecordWriteInput
from server.memory.app import (
    dedup,
    handlers,
    id_namespace,
    labels,
    publish_requests,
    query,
    record_publish,
)
from server.memory.app import provenance as app_provenance
from server.memory.app import records as records_app
from server.memory.app import update as memory_update
from server.memory.app.decision_trust import RowTrust
from server.memory.store import past_time as past_time_store
from server.memory.store import pg_memory, pg_records, reads, records
from server.memory.store.reads import kind_heads_for_write
from server.memory.store.rows import IdHead
from server.observability import audit, degradations
from server.operations.base import Role
from server.transport.http import server_timing_header
from tests.unit import principals
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.memory_rows import projection_row
from tests.unit.test_memory_get_if_version import _row

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
DUP = "00000000-0000-0000-0000-000000000002"
IDENTITY = memory_repo.Identity(org=ORG, namespace=NS, agent="a")
ANY_AGENT = memory_repo.Identity(org=ORG, namespace=NS, agent="*")

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

Read = Callable[[RecordingCH], Awaitable[Any]]

# Each read at keys or ids that serves a caller under the request's label scope of NS.
READS: dict[str, Read] = {
    "get_by_key": lambda ch: memory_repo.get_by_key(IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch),
    "get_by_key, any agent": lambda ch: memory_repo.get_by_key(
        ANY_AGENT, "k", scope=WHOLE_NAMESPACE, ch=ch
    ),
    "get_by_id": lambda ch: memory_repo.get_by_id(
        MID, org=ORG, namespace=NS, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "get_many_by_keys": lambda ch: memory_repo.get_many_by_keys(
        IDENTITY, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "head_versions_by_keys": lambda ch: memory_repo.head_versions_by_keys(
        IDENTITY, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "label_heads_by_keys": lambda ch: memory_repo.label_heads_by_keys(
        IDENTITY, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "statuses_by_ids": lambda ch: memory_repo.statuses_by_ids(
        ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "versions_by_ids": lambda ch: memory_repo.versions_by_ids(
        ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "heads_by_ids": lambda ch: memory_repo.heads_by_ids(ORG, NS, [MID], ch=ch),
    "live_heads": lambda ch: memory_repo.live_heads(ORG, [MID], [NS], strong=True, ch=ch),
    "served_heads_by_ids": lambda ch: _served_heads(ch),
}


async def _served_heads(ch: RecordingCH) -> Any:
    label = await label_scope.scope(ORG, [NS])
    return await memory_repo.served_heads_by_ids(ORG, NS, [MID], label, strong=True, ch=ch)


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    yield


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _withheld(read: Read, ch: RecordingCH | None = None) -> bool:
    """Whether the request bag holds its store figures back once `read` ran in it."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        await read(ch or RecordingCH(strict=False))
    return work.store_parts_withheld


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_read_at_keys_under_a_scope_that_leaves_rows_out_holds_its_figures_back(
    name: str, scope: LabelScope, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(scope)
    assert await _withheld(READS[name])


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_at_keys_under_the_plain_filter_holds_them_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The plain filter names no shadow, but once the parts merge a granule at the edge of
    the namespace's rows can hold rows of a derived shadow sorted beside it: the org
    decides."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert await _withheld(READS[name]) is possible
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize(
    ("scope", "possible", "held"),
    [
        (LEAVES_REMOVED_OUT, False, True),
        (READS_A_SET, True, True),
        (READS_A_SET, False, False),
        (PLAIN, True, True),
        (PLAIN, False, False),
    ],
    ids=[
        "leaves removed rows out",
        "reads a set, org may hold labels",
        "reads a set, org holds none",
        "plain, org may hold labels",
        "plain, org holds none",
    ],
)
async def test_a_read_of_a_namespaces_own_heads_holds_its_figures_back_by_its_scope(
    scope: LabelScope,
    possible: bool,
    held: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """`own_heads_by_ids` names no shadow (`label_scope.without_shadows`): a scope that
    leaves removed rows of the namespace out holds the figures back, and one whose only
    rows to leave out are a shadow's holds them where the org may hold a labelled row, as
    the plain filter does, since a merged granule at the edge of the namespace's rows can
    hold rows of a shadow sorted beside it."""
    scope_of(scope)
    org_labels(possible)
    assert await _withheld(lambda ch: memory_repo.own_heads_by_ids(ORG, NS, [MID], ch=ch)) is held


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_under_a_shadows_own_name_holds_its_figures_back_where_labels_may_be(
    possible: bool, org_labels: Callable[[bool], list[str]]
) -> None:
    """A scope of the shadow's own name reads every row there, whatever set it carries, in
    an org that may hold one; in an org with no label set and no removal entry the shadow
    holds no row."""
    asked = org_labels(possible)
    in_shadow = memory_repo.Identity(org=ORG, namespace=SHADOW, agent="a")
    assert (
        await _withheld(
            lambda ch: memory_repo.get_by_key(in_shadow, "k", scope=WHOLE_NAMESPACE, ch=ch)
        )
        is possible
    )
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_writers_own_rows_read_by_id_hold_its_figures_back_where_labels_may_be(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A write's own-writer clause reads every shadow row of its writer, of any set, in an
    org that may hold one; in an org with no label set and no removal entry the shadows
    hold no row."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert (
        await _withheld(
            lambda ch: memory_repo.get_by_id(
                MID, org=ORG, namespace=NS, scope=WHOLE_NAMESPACE, ch=ch, own_actor="human:ana"
            )
        )
        is possible
    )
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("found", [True, False], ids=["found", "missing"])
async def test_the_scope_decides_never_the_row_found(
    found: bool, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    if found:
        ch.on("FROM loom.memory FINAL", [projection_row(org=ORG, namespace=NS, agent="a")])
    assert await _withheld(READS["get_by_key"], ch)


@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, True), (READS_A_SET, False), (PLAIN, True), (PLAIN, False)],
    ids=[
        "reads a set, org may hold labels",
        "reads a set, org holds none",
        "plain, org may hold labels",
        "plain, org holds none",
    ],
)
async def test_the_postgres_authority_holds_them_back_as_clickhouse_does(
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def none(*_: Any, **__: Any) -> Any:
        return None

    async def nothing(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "head_by_key", none)
    monkeypatch.setattr(pg_memory, "head_by_id", none)
    monkeypatch.setattr(pg_memory, "heads_for_identity", nothing)
    monkeypatch.setattr(pg_memory, "live_versions_by_ids", nothing)
    scope_of(scope)
    org_labels(possible)
    for name in ("get_by_key", "get_by_id", "get_many_by_keys", "versions_by_ids"):
        assert await _withheld(READS[name]) is (scope is READS_A_SET or possible), name


# The reads of a key's or an id's heads whatever the caller reads: a write's head read and
# the pair read under both names, whose statements, and the write's after them, follow a
# version the caller is not served.
WRITE_READS: dict[str, Read] = {
    "get_by_key_for_write": lambda ch: memory_repo.get_by_key_for_write(IDENTITY, "k", ch=ch),
    "live_heads_of_key": lambda ch: memory_repo.live_heads_of_key(
        IDENTITY, "k", scope=WHOLE_NAMESPACE, strong=True, ch=ch
    ),
    "heads_by_ids_for_write": lambda ch: memory_repo.heads_by_ids_for_write(ORG, NS, [MID], ch=ch),
    "settling_heads_by_ids": lambda ch: reads.settling_heads_by_ids(ORG, NS, [MID], ch=ch),
    "kind_heads_for_write": lambda ch: kind_heads_for_write(ORG, NS, ["k"], ch=ch),
    "label_heads_by_identity_keys": lambda ch: memory_repo.label_heads_by_identity_keys(
        [(ORG, NS, "a", "-", "-", "k")], ch=ch
    ),
}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(WRITE_READS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_whatever_the_caller_reads_holds_its_figures_back_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Under the plain scope too, which reads the shadow's rows here: the org decides. In an
    org that holds no label set and no removal entry, no row is hidden from any reader."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert await _withheld(WRITE_READS[name]) is possible
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_record_writes_read_of_the_keys_active_records_holds_its_figures_back(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A keyed record write's read of the key's active records under both names holds the
    request's store figures back in an org that may hold a labelled row and in one that
    holds none, without asking which the org is. Fails when the read decides the figures
    by the org's label state."""
    scope_of(PLAIN)
    asked = org_labels(possible)

    async def read(ch: RecordingCH) -> Any:
        return await records.active_records_of_key(ORG, NS, "schema", "k", ch=ch)

    assert await _withheld(read)
    assert asked == []


@pytest.mark.parametrize("name", ["label_heads_by_identity_keys", "live_heads_of_key"])
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_write_read_from_the_postgres_authority_holds_its_figures_back_as_clickhouse(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pair read or a write's read of label heads holds the request's
    store figures back only on ClickHouse: under the Postgres authority it returns the
    authority's heads before its ClickHouse statement, and the org decides the hold there
    too, before the read."""

    async def no_heads(*_: Any, **__: Any) -> Any:
        return [] if name == "live_heads_of_key" else {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, name, no_heads)
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert await _withheld(WRITE_READS[name]) is possible
    assert set(asked) == {ORG}


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_bulk_writes_pair_read_holds_its_figures_back_where_labels_may_be(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(
        "server.memory.store.reads._default_client", lambda: RecordingCH(strict=False)
    )
    scope_of(PLAIN)
    org_labels(possible)
    work = request_work.RequestWork()
    with request_work.bind(work):
        assert await labels.key_pairs(IDENTITY, ["k"]) == {}
    assert work.store_parts_withheld is possible


async def test_the_platform_installs_the_orgs_label_check_with_its_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process with no loader reads every row under the plain filter, so it hides none;
    a loader installed without a check counts every org as one that may hold labelled
    rows."""
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(label_scope, "_labels_possible", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    assert not await label_scope.may_hold_labelled_rows(ORG)
    namespace_labels.install(lambda _auth: "")
    assert label_scope._loader is namespace_labels.request_scope
    assert label_scope._labels_possible is namespace_labels.may_hold_labelled_rows
    label_scope.install(namespace_labels.request_scope)
    assert await label_scope.may_hold_labelled_rows(ORG)


@pytest.mark.usefixtures("clickhouse_authority")
async def test_a_read_in_private_work_holds_nothing_back(
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Private work counts none of its statements, and a private check that ran over a row
    the caller may not read must not tell by the answer that it ran."""
    scope_of(READS_A_SET)

    async def private(ch: RecordingCH) -> None:
        with private_work():
            await READS["get_by_key"](ch)
            await WRITE_READS["live_heads_of_key"](ch)

    assert not await _withheld(private)


@pytest.mark.usefixtures("clickhouse_authority")
async def test_outside_a_request_the_reads_run_as_before(
    scope_of: Callable[[LabelScope], None],
) -> None:
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    assert await READS["get_by_key"](ch) is None
    assert await WRITE_READS["live_heads_of_key"](ch) == []


def _insert(*rows: tuple[str, int, str, int]) -> str:
    """One insert, so one part, of the versions at the key, each (namespace, label set,
    value, version)."""
    entries = f"['{NS}']"
    values = ", ".join(
        f"('{ORG}', '{namespace}', 'a', '-', '-', 'k', '{MID}', '{value}', {version}, "
        f"{label_set}, {entries if label_set else '[]'}, 'active')"
        for namespace, label_set, value, version in rows
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version, label_set_id, input_namespaces, status) VALUES {values}"
    )


# Other keys of the namespace and its shadow, a part each, as a namespace written over time
# holds them.
_OTHER_KEYS = [
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, version, label_set_id, status) SELECT "
    f"'{ORG}', if(number % 2 = 0, '{NS}', '{SHADOW}'), 'a', '-', '-', "
    f"concat('f', toString(number * 4 + {part})), generateUUIDv4(), repeat('x', 300), 1, "
    "number % 2, 'active' FROM numbers(2000)"
    for part in range(4)
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_hidden_version_at_the_key_grows_the_rows_a_point_read_reads(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the figures are held back: the point read's statement, run on clickhouse-local
    over the production table, serves the namespace's row alike with and without the
    shadow's version of another label set at the key, and reads one more row with that
    version there. The version is written in the namespace row's part, whose granule the
    read keeps; in a part of its own, the reserved-namespace index rules out the namespace's
    term and the label-set index the shadow's set, and the read skips it."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    await READS["get_by_key"](ch)
    (call,) = ch.calls
    served = (NS, 0, "shared", 1)
    hidden = (SHADOW, 2, "hidden " + "h" * 4000, 2)
    read = {}
    cases = {"alone": [_insert(served)], "beside a hidden version": [_insert(served, hidden)]}
    for case, rows in cases.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *_OTHER_KEYS, *rows]
            read[case] = rows_read(call.sql, call.params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside a hidden version"]
    assert [r["value"] for r in alone] == [r["value"] for r in beside] != []
    assert n_beside > n_alone, read


def _summary(rows: int) -> dict[str, Any]:
    """A statement's response summary that read `rows` rows, 100 bytes each."""
    return {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}


class _HeadsCH:
    """A ClickHouse client over the heads of MID in `heads`, (namespace, label set) pairs.
    `live_heads`' statement answers those inside the names it binds (every namespace for
    an org-wide read), and any other statement no row. Each statement's summary is folded
    into the request as the client folds it, its rows read one more than it answers."""

    def __init__(self, heads: list[tuple[str, int]]) -> None:
        self.heads = heads

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if "toString(argMax(memory_id, version)) AS id" in sql:
            names = (params or {}).get(label_scope.names_param())
            rows = [
                {
                    "namespace": ns,
                    "id": MID,
                    "deleted_at": None,
                    "head_status": "active",
                    "redacted": False,
                    "label_set_id": label,
                    "input_namespaces": [NS] if label else [],
                }
                for ns, label in self.heads
                if names is None or ns in names
            ]
        request_work.note_ch_summary(_summary(len(rows) + 1))
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


# The holders of MID: the namespace the caller reads alone, beside a person's kept version
# in its shadow, which shares the id, and beside a copy restored into a namespace the
# caller cannot reach.
HOLDERS = {
    "alone": [(NS, 0)],
    "beside a kept version": [(NS, 0), (SHADOW, 7)],
    "beside a copy it cannot reach": [(NS, 0), ("restored", 0)],
}


@pytest.fixture
def by_id(monkeypatch: pytest.MonkeyPatch, scope_of: Callable[[LabelScope], None]) -> None:
    """memory.get_by_id by a caller that reads NS under the plain filter and reaches no
    other namespace; the row's own read counts one statement under either authority."""
    scope_of(PLAIN)

    async def reach(org: str, namespace: str, *_: Any) -> bool:
        return namespace == NS

    async def no_namespace(org: str) -> frozenset[str]:
        return frozenset()

    async def row(memory_id: str, *, org: str, namespace: str, **_: Any) -> Any:
        if pg.enabled():
            request_work.note_pg_statement(1.0)
        else:
            request_work.note_ch_summary(_summary(1))
        return _row().model_copy(
            update={"memory_id": memory_id, "org": org, "namespace": namespace}
        )

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    def row_trust(*_: Any, **__: Any) -> Any:
        async def read() -> RowTrust:
            return RowTrust()

        return read()

    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", no_namespace)
    monkeypatch.setattr(memory_repo, "get_by_id", row)
    monkeypatch.setattr(audit, "emit", nothing)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    monkeypatch.setattr(handlers, "row_trust", row_trust)


async def _get_by_id() -> tuple[Any, ...]:
    """memory.get_by_id of MID in a request: what it answers, the request's store figures
    and whether it holds them back."""
    with _request() as work:
        out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=MID))
    figures = (work.ch_statements, work.ch_read_rows, work.ch_read_bytes, work.pg_statements)
    return (out.found, out.namespace), figures, work.store_parts_withheld


@pytest.mark.usefixtures("by_id")
async def test_a_read_by_id_tells_no_kept_version_or_unreachable_copy_on_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lookup of the id's holders reads every namespace's heads of it: a kept version
    in the shadow adds a row and a second statement that reads the shadow's id under its
    target, and a restored copy a row. The caller keeps its figures, the same with and
    without either: the fixture stubs the row's own read (`memory_repo.get_by_id`), and
    the lookup runs as private work, which holds nothing back."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    got = {}
    for case, heads in HOLDERS.items():
        ch = _HeadsCH(heads)
        monkeypatch.setattr("server.memory.store.reads._default_client", lambda ch=ch: ch)
        monkeypatch.setattr("server.core.ch.get_client", lambda ch=ch: ch)
        got[case] = await _get_by_id()
    assert got["alone"][0] == (True, NS)
    assert got["alone"][2] is False and got["alone"][1][0] > 0
    assert got["beside a kept version"] == got["alone"]
    assert got["beside a copy it cannot reach"] == got["alone"]


@pytest.mark.usefixtures("by_id")
async def test_a_read_by_id_tells_no_kept_version_or_unreachable_copy_on_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same lookup from the Postgres authority, a statement for each read of heads."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr("server.core.ch.get_client", lambda: RecordingCH(strict=False))
    got = {}
    for case, heads in HOLDERS.items():

        async def pg_heads(
            org: str, ids: Any, label: LabelScope, *, own_actor: str = "", heads: Any = heads
        ) -> list[IdHead]:
            request_work.note_pg_statement(1.0)
            names = None if label.targets is None else set(label.targets)
            return [
                IdHead(ns, MID, None, "active", False, label_set_id=label_set)
                for ns, label_set in heads
                if names is None or ns in names
            ]

        monkeypatch.setattr(pg_memory, "live_heads", pg_heads)
        got[case] = await _get_by_id()
    assert got["alone"][0] == (True, NS)
    assert got["alone"][2] is False and got["alone"][1][3] > 0
    assert got["beside a kept version"] == got["alone"]
    assert got["beside a copy it cannot reach"] == got["alone"]


_ROW_REACH = authz.row_reach


class _CountedCH(_HeadsCH):
    """`_HeadsCH` that answers every other single-row statement an empty row, as a grant
    read finds none, and keeps the parameters of each statement it runs counted in the
    request (one whose request bag is not hidden)."""

    def __init__(self, heads: list[tuple[str, int]]) -> None:
        super().__init__(heads)
        self.counted: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if request_work.current() is not None:
            self.counted.append(dict(params or {}))
        return await super().query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else {}

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


@pytest.mark.claim_cap
@pytest.mark.sharing_loads
@pytest.mark.label_state
@pytest.mark.usefixtures("by_id")
async def test_the_reach_check_of_a_holder_the_caller_cannot_reach_runs_uncounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real reach check of each holder, on cold caches: that of a namespace the caller
    holds no grant in reads that namespace's grant rows, a statement the check of NS does
    not run. No statement counted in the request names the unreached holder, and the
    request counts as many statements beside its copy as alone."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(authz, "row_reach", _ROW_REACH)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    got = {}
    for case in ("alone", "beside a copy it cannot reach"):
        grant_cache.clear()
        clear_all()
        ch = _CountedCH(HOLDERS[case])
        monkeypatch.setattr("server.memory.store.reads._default_client", lambda ch=ch: ch)
        monkeypatch.setattr("server.core.ch.get_client", lambda ch=ch: ch)
        with principals.acting_as(auth):
            answer, figures, _ = await _get_by_id()
        assert answer == (True, NS)
        assert not [p for p in ch.counted if "restored" in repr(p)], case
        got[case] = figures
    assert got["beside a copy it cannot reach"] == got["alone"]


@pytest.mark.usefixtures("by_id")
async def test_the_reach_checks_of_the_holders_fill_no_memo_of_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real reach check of each holder of MID, NS and a namespace holding a restored
    copy, by a token another principal made for its subject: the check of NS, which the
    token names, reads the creator's grant there once per request
    (`authz.creator_grant`), as a check the request makes itself shows. The creator holds
    no grant there, so no holder is reached. Fails when the holders' checks, which run on
    copies of the request's memos, leave that grant in the request's memo: a later check
    of the request would take it and run a statement fewer for a lookup whose holders
    follow rows the caller may not read."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(authz, "row_reach", _ROW_REACH)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.VIEWER,),
        is_service_account=False,
        creator="user:bo",
    )
    ch = _CountedCH(HOLDERS["beside a copy it cannot reach"])
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def checked(check: Awaitable[Any]) -> tuple[Any, dict[Any, Any]]:
        """What `check` answers in a request on cold caches, and the creator grants the
        request keeps."""
        grant_cache.clear()
        clear_all()
        context.set_current_auth(auth)
        try:
            memo = context.creator_grant_memo.get()
            with _request():
                return await check, dict(memo or {})
        finally:
            context.set_current_auth(None)

    assert await checked(authz.row_reach(ORG, NS)) == (False, {(ORG, NS, "user:bo"): None})
    assert await checked(id_namespace.namespace_for_id(ORG, MID, strong=True)) == (None, {})


@pytest.mark.usefixtures("by_id")
async def test_a_namespace_an_in_process_caller_names_is_checked_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace an in-process caller of an op by id names comes from no lookup of the
    id's holders, so its check counts in the request, as the check of a call that names
    its namespace does; the check of a holder found by the id counts in nothing."""

    async def reach(org: str, namespace: str, *_: Any) -> bool:
        request_work.note_ch_summary(_summary(1))
        return namespace == NS

    monkeypatch.setattr(authz, "row_reach", reach)
    counted = {}
    for case, check in {
        "named": lambda: id_namespace.namespace_named(ORG, NS),
        "found holding the id": lambda: id_namespace.one_reached_holder(ORG, [NS]),
    }.items():
        with _request() as work:
            assert await check() == NS
        counted[case] = work.ch_statements
    assert counted == {"named": 1, "found holding the id": 0}


@pytest.mark.usefixtures("by_id")
async def test_an_unverified_check_of_the_org_wide_scope_marks_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org-wide scope of an id's holder lookup is built while the lookup's statements
    run uncounted; a gate check its build could not verify still marks the request
    answered unverified when the id's only head is one that scope leaves out."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    unheld = {NS: ("r#0",)}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets is None:
            fail_closed.note_answered_unverified()
        return LabelScope(targets=targets, unheld=unheld, org=ORG)

    class Removed(_HeadsCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            rows = await super().query_all(sql, params, **kw)
            return [{**r, "reach_removed": ["r#0"]} for r in rows]

    ch = Removed([(NS, 0)])
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    with _request() as work:
        out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=MID))
    assert out.found is False
    assert work.answered_unverified


class _RowCH(_HeadsCH):
    """`_HeadsCH` that answers the read of MID's row in NS by the writer `a`, a statement
    that reads one row."""

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        if "memory_id = {mid:UUID}" in sql and "AS id" not in sql:
            request_work.note_ch_summary(_summary(1))
            return projection_row(org=ORG, namespace=NS, agent="a", memory_id=MID, version=3)
        return await super().query_one(sql, params, **kw)


_GET_BY_ID = memory_repo.get_by_id


@pytest.mark.usefixtures("by_id")
@pytest.mark.parametrize("reached", [True, False], ids=["reached", "not reached"])
async def test_a_failed_request_read_in_the_holder_lookup_marks_the_request(
    reached: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MID's head is a per-item row in NS's shadow, so the holder lookup reads it again
    under NS's scope, apart from the request, and that scope reads the open publication
    requests naming the caller, as a scope of a shadow holding a set that carries items
    reads them for a read that serves admitted items and rows. The read fails, and a failed
    read is kept nowhere: the lookup reads the requests counted before it, which marks the
    request answered unverified, the lookup reads them again, and so does the counted read
    after it, the point read's scope where the caller reaches NS and the requested-holder
    check where it does not."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    reads: list[str] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets is None:
            return LabelScope(targets=None)
        assert namespace_labels.scopes_read_requested()
        await namespace_labels.requested_rows(org)
        return LabelScope(targets=targets, shadows={SHADOW: (7,)}, org=ORG)

    async def unread(org: str, subject: Any) -> list[Any]:
        reads.append(org)
        raise ConnectionError("publication requests unreachable")

    async def reach(org: str, namespace: str, *_: Any) -> bool:
        return reached and namespace == NS

    ch = _RowCH([(SHADOW, 7)])
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(namespace_labels, "open_requests_for", unread)
    monkeypatch.setattr(memory_repo, "get_by_id", _GET_BY_ID)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    context.set_current_auth(auth)
    try:
        with _request() as work:
            out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=MID))
    finally:
        context.set_current_auth(None)
    assert work.answered_unverified
    assert out.found is reached
    assert len(reads) == 3


# A write over HTTP: an op of no census class, whose input sends no per-item field.
_HTTP_WRITE = per_item_scope.resolve(
    None, None, per_item_scope.RequestFacts(op="memory.update_by_id", transport="http")
)


@pytest.mark.usefixtures("by_id")
async def test_a_failed_request_read_marks_a_lookup_nothing_counted_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write by id over HTTP, which `per_item_scope.resolve` binds to serve admitted
    items and rows, so its scopes read the rows open publication requests naming the
    caller let it read, looks up MID, whose only head is a row in NS's shadow that the
    caller reads under such a request. The requests cannot be read, so the lookup finds no
    holder and the write reads nothing after it. The lookup read the requests counted
    before its private block, so the request is marked answered unverified all the same."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets is None:
            return LabelScope(targets=None)
        assert namespace_labels.scopes_read_requested()
        rows = await namespace_labels.requested_rows(org)
        return LabelScope(
            targets=targets, shadows={SHADOW: (7,)} if SHADOW in rows else {}, org=ORG
        )

    async def unread(org: str, subject: Any) -> list[Any]:
        raise ConnectionError("publication requests unreachable")

    ch = _HeadsCH([(SHADOW, 7)])
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(namespace_labels, "open_requests_for", unread)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    per_item_scope.bind(_HTTP_WRITE)
    context.set_current_auth(auth)
    try:
        with _request() as work:
            found = await id_namespace.namespace_for_id(ORG, MID, Role.WRITER, strong=True)
    finally:
        context.set_current_auth(None)
    assert found is None
    assert work.answered_unverified


OTHER = "other"
# The namespace both shadows' label sets name, which the caller reads; one a platform
# grant admits the caller to; and one the caller reads and the request's audience cuts.
GATE, PLATFORM, CUT = "hr", "ops", "pay"
_MIRROR = "acl-" + "a" * 24


def _items(*names: str) -> tuple[ItemRef, ...]:
    return tuple(ItemRef(_MIRROR, f"https://docs.example.com/{n}") for n in names)


# Each shadow's label sets, (id, the namespaces it names, its item set): NS's shadow and
# the other namespace's each hold one naming GATE that carries two items, the other's
# naming PLATFORM too, and beside it the other shadow holds one naming CUT. The caller's
# item check admits the other namespace's items alone, each by a platform grant on their
# collection: NS's scope reads the plain filter, and where the org check answers no its
# answer keeps its figures.
_LABEL_SETS: dict[str, list[tuple[int, tuple[str, ...], int]]] = {
    SHADOW: [(11, (GATE,), 111)],
    shadow_of(OTHER): [(21, (GATE, PLATFORM), 121), (22, (CUT,), 0)],
}
_ITEM_SETS = {111: _items("a1", "a2"), 121: _items("b1", "b2")}
_ADMITTED_ITEMS = frozenset(_ITEM_SETS[121])
_COLLECTION = "docs"
# A read that serves the items the caller's check admits and counts what it leaves out.
_SERVES_ITEMS = PerItemScope(Items.ADMITTED, Rows.ADMITTED, counts=True)
# An automatic `include_per_item: true` read by id, which the recall limit clamps.
_AUTOMATIC = per_item_scope.resolve(
    per_item_scope.CensusClass.READ,
    True,
    per_item_scope.RequestFacts(op="memory.get_by_id", transport="http", automatic=True),
)


@pytest.fixture
def labelled(monkeypatch: pytest.MonkeyPatch, by_id: None) -> list[tuple[str, Any, bool]]:
    """memory.get_by_id under the real label scope loader (`namespace_labels.request_scope`)
    on cold caches, by a caller named in one open publication request, of a row in NS
    whose shadow's set the caller's item check refuses. Each read the scopes and checks
    make is a statement that reads one row; the list keeps each as (what, of what, whether
    it counted in the request)."""
    calls: list[tuple[str, Any, bool]] = []

    def read(what: str, of: Any) -> None:
        calls.append((what, of, request_work.current() is not None))
        request_work.note_ch_summary(_summary(1))

    async def read_sets(org: str, shadows: list[str]) -> list[dict[str, Any]]:
        read("sets", tuple(shadows))
        return [
            {
                "namespace": shadow,
                "label_set_id": label_set,
                "input_namespaces": [f"{n}#0" for n in names],
                "item_set_id": item_set,
                "item_count": len(_ITEM_SETS.get(item_set, ())),
            }
            for shadow in shadows
            for label_set, names, item_set in _LABEL_SETS.get(shadow, ())
        ]

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        read("items", tuple(ids))
        return [(i, item.mirror, item.source_uri) for i in ids for item in _ITEM_SETS[i]]

    async def check(org: str, items: Any) -> ItemsChecked:
        read("check", tuple(sorted(i.source_uri for i in items)))
        # As `item_check.check` does, it reads its items' collections once per request.
        await item_check.collections_of(org, {i.mirror for i in items})
        admitted = frozenset(items) & _ADMITTED_ITEMS
        if admitted:
            # As a reach check that admits the caller on a collection keeps it.
            request_work.note_handler_check(org, _COLLECTION, "VIEWER", 1)
        return ItemsChecked(admitted, platform=dict.fromkeys(admitted, _COLLECTION))

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        read("collections", tuple(keys))
        return dict.fromkeys(keys, _COLLECTION)

    async def facts(org: str, names: Any) -> dict[str, Any]:
        read("facts", tuple(sorted(names)))
        return {n: namespace_labels.NamespaceLabelFacts() for n in names}

    async def reach(org: str, namespace: str, *_: Any, **__: Any) -> bool:
        read("reach", namespace)
        if namespace == PLATFORM:
            request_work.note_platform_access(org, namespace)
        if namespace == CUT:
            auth_reach.note_withheld(namespace)
        return namespace in (NS, GATE, PLATFORM)

    async def open_requests(org: str, subject: str) -> list[Any]:
        read("requests", subject)
        return [
            namespace_labels.OpenRequest(
                "r1", "elsewhere~derived", DUP, 31, "0" * 64, "elsewhere", "user:bo", None
            )
        ]

    async def still_holds(org: str, request: Any) -> bool:
        return True

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(namespace_labels, "_read_sets", read_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "open_requests_for", open_requests)
    monkeypatch.setattr(namespace_labels, "_request_check", still_holds)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(memory_repo, "get_by_id", _GET_BY_ID)
    return calls


async def _labelled_get_by_id(
    monkeypatch: pytest.MonkeyPatch,
    heads: list[tuple[str, int]],
    scope: PerItemScope = _SERVES_ITEMS,
) -> dict[str, Any]:
    """memory.get_by_id of MID, whose heads are `heads`, in a recorded request under an
    audience and the per-item `scope`, on cold caches: its answer, its store figures and
    whether it holds them back, what it served, whether a count failed, the platform
    grants, handler checks and audience cuts it noted, whether it answered unverified, its
    degraded reads and its mirror marks."""
    grant_cache.clear()
    clear_all()
    # As the transport binds a request's scope, so no read of an earlier call is taken.
    per_item_scope.bind(scope)
    ch = _RowCH(heads)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS, GATE, PLATFORM, CUT),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    context.set_current_auth(auth)
    try:
        with (
            _request() as work,
            degradations.scoped(),
            auth_reach.bound(auth_reach.Reach(org=ORG), metered=False),
            request_work.collect_served() as served,
        ):
            work.noting_handler_checks, work.handler_checks = True, {}
            out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=MID))
            uncounted = per_item_scope.uncounted()
            row = request_work.row_namespace()
            notes = (
                sorted(work.platform_access),
                request_work.handler_checks(),
                sorted(auth_reach.withheld_namespaces()),
            )
            degraded = degradations.current()
    finally:
        context.set_current_auth(None)
    return {
        "answer": (out.found, out.namespace, row),
        "figures": (work.ch_statements, work.ch_read_rows, work.ch_read_bytes),
        "figures held back": work.store_parts_withheld,
        "served": served,
        "uncounted": uncounted,
        "notes": notes,
        "unverified": work.answered_unverified,
        "degraded": degraded,
        "mirrored": (work.mirror_marked, work.mirror_marks),
    }


async def test_a_read_by_id_beside_a_copy_in_a_shadow_reads_what_it_reads_alone(
    labelled: list[tuple[str, Any, bool]],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MID's row in NS, alone and beside a copy in the other namespace's shadow, which the
    caller does not reach. Beside it, the holder lookup builds the other namespace's
    scope, which checks GATE, PLATFORM and CUT at the gate, loads and checks that shadow's
    item set and reads the publication requests naming the caller; NS's scope checks GATE,
    loads an item set and reads the requests too. The lookup's scopes read and fill copies
    of the request's memos, so the read of NS's row checks GATE, loads its own item set
    within the whole item-row bound, the size of one set, and reads the requests as a read
    alone does: the same statements counted, rows and bytes, the same answer and served
    namespaces. Nothing the lookup's scopes note stays on the request either: no platform
    grant, no handler check of the items' collection and no audience cut. The org check
    answers no, so the read of NS's row keeps its figures: a hold would be the lookup's."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 2)
    org_labels(False)
    got = {}
    counted = {}
    for case, heads in {
        "alone": [(NS, 0)],
        "beside a copy in a shadow": [(NS, 0), (shadow_of(OTHER), 21)],
    }.items():
        labelled.clear()
        got[case] = await _labelled_get_by_id(monkeypatch, heads)
        counted[case] = sorted((what, of) for what, of, inside in labelled if inside)
        if case != "alone":
            apart = {(what, of) for what, of, inside in labelled if not inside}
            # The lookup built the other namespace's scope, uncounted.
            built = {("reach", n) for n in (GATE, PLATFORM, CUT)} | {
                ("items", (121,)),
                ("collections", ((ORG, _MIRROR),)),
            }
            assert built <= apart, apart
    alone = got["alone"]
    assert alone["answer"] == (True, NS, (ORG, NS))
    assert alone["figures held back"] is alone["uncounted"] is False
    assert alone["notes"] == ([], {}, [])
    shared = {("reach", GATE), ("items", (111,)), ("collections", ((ORG, _MIRROR),))}
    assert shared | {("requests", "user:ada")} <= set(counted["alone"])
    assert counted["beside a copy in a shadow"] == counted["alone"]
    assert got["beside a copy in a shadow"] == alone


@pytest.mark.parametrize("bound", [2, 1], ids=["its set read", "its set past the bound"])
async def test_a_recorded_miss_held_only_in_an_unreached_shadow_records_nothing_of_it(
    bound: int, labelled: list[tuple[str, Any, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """MID's only head is in the other namespace's shadow, under a set the caller's scope
    of that namespace reads, or refuses unchecked past the item-row bound. The caller
    does not reach that namespace, so memory.get_by_id answers a miss, which records what
    a miss of an id no namespace holds records: no namespace and no shadow on the run's
    record (`Served.admitted`), no row namespace on the ledger, the per-item count whole,
    and no platform grant, handler check or audience cut, as the scopes the lookup built
    count in no answer."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", bound)
    missed = {}
    for case, heads in {"held by none": [], "held in the shadow": [(shadow_of(OTHER), 21)]}.items():
        labelled.clear()
        got = await _labelled_get_by_id(monkeypatch, heads)
        missed[case] = {k: got[k] for k in ("answer", "served", "uncounted", "notes")}
    assert missed["held by none"] == {
        "answer": (False, "", None),
        "served": request_work.Served(),
        "uncounted": False,
        "notes": ([], {}, []),
    }
    assert missed["held in the shadow"] == missed["held by none"]


@pytest.mark.usefixtures("by_id")
async def test_a_check_a_holders_scope_could_not_verify_is_heard_by_no_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MID's row in NS beside a copy in the other namespace's shadow, whose scope the
    holder lookup builds and whose gate check it could not verify. What the lookup's scopes
    could not verify follows a row the caller may not read, so neither the request nor a
    caller that hears the checks of what it awaits (`fail_closed.noting_unverified`) is
    told: the lookup answers NS, as alone."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets == (OTHER,):
            fail_closed.note_answered_unverified()
        return LabelScope(targets=targets)

    ch = _HeadsCH([(NS, 0), (shadow_of(OTHER), 21)])
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    with _request() as work:
        found, heard = await fail_closed.noting_unverified(
            id_namespace.namespace_for_id(ORG, MID, strong=True)
        )
    assert (found, heard, work.answered_unverified) == (NS, False, False)


@pytest.mark.parametrize("http", [False, True], ids=["in process", "over HTTP"])
async def test_a_write_by_id_reads_the_requests_naming_its_caller_where_its_scopes_do(
    http: bool, labelled: list[tuple[str, Any, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write by id looks up MID, held in NS alone, for a caller named in one open
    publication request, whose place in it the real test checks
    (`publish_requests.still_holds`). The lookup reads the requests counted before its
    private block only where the scopes built inside read the rows they let in
    (`namespace_labels.scopes_read_requested`): not for a call in process, bound to no
    per-item scope, which counts no statement; over HTTP, where the write serves admitted
    items and rows, it reads them and checks the request, whose first test, writer on its
    target, the caller fails. Neither notes a handler check or a platform grant."""
    monkeypatch.setattr(namespace_labels, "_request_check", publish_requests.still_holds)
    ch = _RowCH([(NS, 0)])
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    if http:
        per_item_scope.bind(_HTTP_WRITE)
    else:
        per_item_scope.clear()
    context.set_current_auth(auth)
    try:
        with _request() as work:
            work.noting_handler_checks, work.handler_checks = True, {}
            found = await id_namespace.namespace_for_id(ORG, MID, Role.WRITER, strong=True)
            notes = sorted(work.platform_access), request_work.handler_checks()
    finally:
        context.set_current_auth(None)
    counted = [(what, of) for what, of, inside in labelled if inside]
    assert found == NS
    assert counted == ([("requests", "user:ada"), ("reach", "elsewhere")] if http else [])
    assert work.ch_statements == len(counted)
    assert notes == ([], {}) and not work.answered_unverified


class _Plan:
    """A mirror plan whose check admits each item it is asked about, or one that could not
    read its evidence (`unread`)."""

    failed = False

    def __init__(self, *, unread: bool = False) -> None:
        self.unread = unread

    async def check(self, docs: list[dict[str, Any]], *, chunks: bool) -> list[Any]:
        return [SimpleNamespace(document=d) for d in docs]


def _knowledge_check(
    monkeypatch: pytest.MonkeyPatch, labelled: list[tuple[str, Any, bool]], fails: str
) -> None:
    """Install the knowledge plane's item check (`item_check.check`) in the `labelled`
    world: the caller reaches the items' collection, each mirror plan admits every item,
    and the collection sets no limit, so the deployment's default admits every caller.
    Inside private work, where the holder lookup builds the other namespace's scope, the
    read `fails` names fails: the collection's limits, or the mirror plan, which notes a
    degraded read and marks the request mirrored as `source_access.prepare` does."""

    def read(what: str, of: Any) -> bool:
        inside = request_work.current() is not None
        labelled.append((what, of, inside))
        request_work.note_ch_summary(_summary(1))
        return inside

    async def reach_among(org: str, namespaces: Any, *_: Any) -> set[str]:
        return set(namespaces)

    async def prepare(org: str, namespaces: list[str], **_: Any) -> _Plan:
        if not read("plan", tuple(namespaces)) and fails == "plan":
            degradations.partial("knowledge", "mirror_unread")
            request_work.mark_mirrored()
            return _Plan(unread=True)
        return _Plan()

    async def limits(org: str, collections: Any, **_: Any) -> dict[str, dict[str, str]]:
        if not read("limits", tuple(collections)) and fails == "limits":
            raise ConnectionError("per-item limits unreachable")
        return {}

    monkeypatch.setattr(label_scope, "_item_check", item_check.check)
    monkeypatch.setattr(authz, "reach_among", reach_among)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(namespaces_repo, "per_item_limits", limits)


@pytest.mark.parametrize("fails", ["", "limits", "plan"], ids=["", "limits fail", "plan fails"])
async def test_a_clamped_read_by_id_beside_a_copy_in_a_shadow_reads_what_it_reads_alone(
    fails: str, labelled: list[tuple[str, Any, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automatic `include_per_item: true` read of MID's row in NS, which the recall
    limit clamps, under the knowledge plane's item check: NS's scope admits its shadow's
    items, then reads their collection's limits. Beside a copy in the other namespace's
    shadow, the holder lookup builds that namespace's scope, whose check of its items
    plans their mirror and reads the same collection's limits apart from the request.
    Fails when the read of NS's row takes those limits and runs a statement fewer, or fails
    on them where they failed, or when a failed plan in the lookup lists a degraded read
    or marks the request mirrored: the answer, its figures and its notes are those of the
    read alone."""
    _knowledge_check(monkeypatch, labelled, fails)
    got, reads = {}, {}
    for case, heads in {
        "alone": [(NS, 0)],
        "beside a copy in a shadow": [(NS, 0), (shadow_of(OTHER), 21)],
    }.items():
        labelled.clear()
        got[case] = await _labelled_get_by_id(monkeypatch, heads, _AUTOMATIC)
        reads[case] = {(w, inside) for w, _, inside in labelled if w in ("plan", "limits")}
    alone = got["alone"]
    assert alone["answer"] == (True, NS, (ORG, NS))
    assert (alone["uncounted"], alone["unverified"]) == (False, False)
    assert (alone["degraded"], alone["mirrored"]) == ([], (False, 0))
    assert reads["alone"] == {("plan", True), ("limits", True)}
    apart = {("plan", False)} if fails == "plan" else {("plan", False), ("limits", False)}
    assert reads["beside a copy in a shadow"] == reads["alone"] | apart
    assert got["beside a copy in a shadow"] == alone


# Each case of a head a label scope the holder lookup builds leaves out beside a gate check
# it could not verify: MID's heads, and the namespace whose check could not verify.
_UNVERIFIED_HOLDERS = {
    # NS, which the caller reaches, through a set naming GATE.
    "reached": ([(SHADOW, 11)], GATE),
    # The other namespace, which the caller does not reach.
    "not reached": ([(shadow_of(OTHER), 21)], GATE),
    # Both, under one scope of both targets.
    "reached beside one not reached": ([(SHADOW, 11), (shadow_of(OTHER), 21)], GATE),
    # The other namespace beside a head in NS's shadow under a set NS's scope does not read.
    "not reached beside a set not read": ([(SHADOW, 99), (shadow_of(OTHER), 21)], PLATFORM),
    # NS, through a set naming a namespace the caller verifiably does not read, while the
    # check of GATE, which another set of NS's shadow names, could not verify.
    "reached under a refused set": ([(SHADOW, 12)], GATE),
    # NS, through a set naming GATE alone and carrying no items, which a verified check of
    # GATE serves (`test_a_head_a_verified_gate_check_serves_is_found`).
    "reached under a set served once verified": ([(SHADOW, 13)], GATE),
}


def _unverified(monkeypatch: pytest.MonkeyPatch, namespace: str) -> None:
    """In the `labelled` world, NS's shadow holds two more sets, 12, naming a namespace the
    caller has no grant on, and 13, naming GATE alone and carrying no items, and the gate
    check of `namespace` could not verify."""
    labelled_reach = authz.row_reach

    async def reach(org: str, name: str, *args: Any, **kw: Any) -> bool | None:
        found = await labelled_reach(org, name, *args, **kw)
        return None if name == namespace else found

    more = [(12, ("legal",), 0), (13, (GATE,), 0)]
    monkeypatch.setitem(_LABEL_SETS, SHADOW, [*_LABEL_SETS[SHADOW], *more])
    monkeypatch.setattr(authz, "row_reach", reach)


@pytest.mark.parametrize("case", sorted(_UNVERIFIED_HOLDERS))
async def test_a_head_left_out_beside_an_unverified_check_marks_nothing(
    case: str, labelled: list[tuple[str, Any, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """MID's heads are in shadows, and the scope of their targets the holder lookup builds
    leaves each out, beside a gate check that could not verify, so memory.get_by_id answers
    a miss. The lookup marks nothing of what its scopes could not verify, whatever the
    holder: a mark would follow a head the caller is never served, one under a set naming
    a namespace it does not read, or one of a namespace it does not reach. So the miss,
    its figures, whether it is answered unverified and its degraded reads are those of an
    id no namespace holds. The residual: a miss whose head a check of a namespace the
    caller reaches left out is no answer of the server's either."""
    heads, namespace = _UNVERIFIED_HOLDERS[case]
    _unverified(monkeypatch, namespace)
    got = await _labelled_get_by_id(monkeypatch, heads)
    without = await _labelled_get_by_id(monkeypatch, [])
    assert without["answer"] == (False, "", None)
    assert (without["unverified"], without["degraded"]) == (False, [])
    assert got == without


async def test_a_head_a_verified_gate_check_serves_is_found(
    labelled: list[tuple[str, Any, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """MID's head under set 13 of NS's shadow, with every check verified: memory.get_by_id
    finds it in NS, unmarked. So the plain miss of the case where the check of GATE could
    not verify is a miss of a head the caller would be served."""
    _unverified(monkeypatch, "")
    got = await _labelled_get_by_id(monkeypatch, [(SHADOW, 13)])
    assert got["answer"] == (True, NS, (ORG, NS))
    assert got["unverified"] is False


async def _labelled_ids(monkeypatch: pytest.MonkeyPatch, heads: list[tuple[str, int]]) -> Any:
    """`id_namespace.namespaces_for_ids` of MID, whose heads are `heads`, in a request under
    the `labelled` world on cold caches: its answer and flag, its store figures, whether it
    answered unverified, and its degraded reads."""
    grant_cache.clear()
    clear_all()
    per_item_scope.bind(_SERVES_ITEMS)
    ch = _RowCH(heads)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    auth = AuthInfo(
        subject="user:ada",
        org=ORG,
        namespaces=(NS, GATE, PLATFORM, CUT),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    context.set_current_auth(auth)
    try:
        with _request() as work, degradations.scoped():
            answer = await id_namespace.namespaces_for_ids(ORG, [MID])
            degraded = degradations.current()
    finally:
        context.set_current_auth(None)
    figures = (work.ch_statements, work.ch_read_rows, work.ch_read_bytes)
    return answer, figures, work.answered_unverified, degraded


@pytest.mark.parametrize("case", sorted(_UNVERIFIED_HOLDERS))
async def test_ids_whose_heads_a_lookup_left_out_beside_an_unverified_check_raise_no_flag(
    case: str, labelled: list[tuple[str, Any, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same heads resolved by `namespaces_for_ids`, which answers no id held only in a
    shadow and whose flag a caller turns into a degraded entry (`speaker_added`): the flag
    is down, nothing is marked, and the figures are those of an id no namespace holds."""
    heads, namespace = _UNVERIFIED_HOLDERS[case]
    _unverified(monkeypatch, namespace)
    got = await _labelled_ids(monkeypatch, heads)
    without = await _labelled_ids(monkeypatch, [])
    assert without[0] == ({}, False)
    assert without[2:] == (False, [])
    assert got == without


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_writers_revision_by_id_holds_its_figures_back_where_labels_may_be(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.update_by_id reads the row it revises with its writer's own shadow rows of
    any set, which an org holds only once it may hold a labelled row: there the answer
    holds its store figures back, and in an org that holds none it keeps its `ch` part."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    ch = _RowCH([(NS, 0)])

    async def reach(org: str, namespace: str, *_: Any) -> bool:
        return namespace == NS

    async def no_namespace(org: str) -> frozenset[str]:
        return frozenset()

    async def write(*_: Any, **__: Any) -> MemoryUpdateByIdOutput:
        return MemoryUpdateByIdOutput(updated=True)

    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(memory_update, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", no_namespace)
    monkeypatch.setattr(memory_update, "_update_live_row", write)
    with app_provenance.acting_as("human:ada"), _request() as work:
        out = await memory_update.handle_memory_update_by_id(
            MemoryUpdateByIdInput(org=ORG, memory_id=MID, tags=["t"])
        )
        timing = server_timing_header(1, narrowed=False)
    assert out.updated
    assert work.store_parts_withheld is possible and set(asked) == {ORG}
    assert ("ch;" in timing) is not possible


@pytest.mark.usefixtures("clickhouse_authority")
async def test_a_read_of_the_past_finds_an_ids_holders_uncounted(
    scope_of: Callable[[LabelScope], None],
) -> None:
    """memory.get_by_id at a past time looks for the id's holders across the org's
    history, the versions of namespaces its caller cannot reach too."""
    scope_of(PLAIN)
    with _request() as work:
        await past_time_store.namespaces_of_id(ORG, MID, ch=_HeadsCH([]))
    assert (work.ch_statements, work.ch_read_rows) == (0, 0)


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, True), (PLAIN, True), (PLAIN, False)],
    ids=["reads a set", "plain, org may hold labels", "plain, org holds none"],
)
async def test_dedup_resolves_pair_read_tells_no_hidden_head(
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.dedup_resolve reads the two ids under the namespace and the shadow's names
    its scope reads, and judges each head after: a head of a set the caller does not read
    that holds an id grows what that statement reads. Under a scope that reads a set the
    answer holds the store figures back. Under the plain filter it holds them back in an
    org that may hold a labelled row, where a merged granule at the edge of the namespace's
    rows can hold a shadow's rows, and keeps them in an org that holds none, where no shadow
    row is."""
    scope_of(scope)
    org_labels(possible)
    worlds = {"alone": [(NS, 0)]}
    if possible:
        worlds["beside a hidden head"] = [(NS, 0), (SHADOW, 2)]
    asked = MemoryDedupResolveInput(
        org=ORG,
        namespace=NS,
        canonical_id=MID,
        duplicate_id=DUP,
        decision="keep_canonical",
        confirm_canonical_key="k",
    )
    timing = {}
    for case, heads in worlds.items():
        ch = _HeadsCH(heads)
        monkeypatch.setattr("server.memory.store.reads._default_client", lambda ch=ch: ch)
        with _request():
            label = await label_scope.scope(ORG, [NS])
            with pytest.raises(HTTPException) as refused:
                await dedup._checked_pair(asked, label)
            assert refused.value.status_code == 404
            timing[case] = server_timing_header(1, narrowed=False)
    assert len(set(timing.values())) == 1, timing
    assert ("ch;" in timing["alone"]) is not possible


def _record_write(monkeypatch: pytest.MonkeyPatch, head: dict[str, bool]) -> None:
    """Postgres record writes of a key under the plain scope, whose transaction reads the
    key's head and, when `head["held"]`, a head the caller is not served, its fields and
    its deletion: two more statements."""

    async def write(build: Any, **_: Any) -> tuple[None, Any, bool]:
        for _statement in range(4 if head["held"] else 2):
            request_work.note_pg_statement(1.0)
        return None, build(None, 13, label_scope.head_defaults()), False

    async def schema(*_: Any) -> tuple[str, list[Any], dict[str, Any], str]:
        field = {"field_name": "name", "field_type": "string", "enum_values": []}
        return "11111111-1111-1111-1111-111111111111", [field], {"name": field}, ""

    async def sent(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(records_app, "_active_schema", schema)
    monkeypatch.setattr(records_app, "_check_record_fields", lambda *_: None)
    monkeypatch.setattr(pg_records, "write", write)
    monkeypatch.setattr(record_publish, "send_held", sent)


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_postgres_record_write_beside_a_hidden_head_tells_none(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keyed write's answer holds its store figures back, the same with and without
    a head it is not served, in an org that may hold a labelled row and in one that
    holds none. Fails when the write decides its figures by the org's label state."""
    scope_of(PLAIN)
    org_labels(possible)
    head = {"held": False}
    _record_write(monkeypatch, head)
    asked = MemoryRecordWriteInput(
        org=ORG,
        namespace=NS,
        schema_name="contact",
        memory_key="k",
        agent="a",
        fields={"name": {"value": "Ada"}},
    )
    timing = {}
    for held in (False, True):
        head["held"] = held
        with _request() as work:
            await records_app.write_record(asked)
            timing[held] = (server_timing_header(1, narrowed=False), work.store_parts_withheld)
    assert timing[False] == timing[True] == ("app;dur=1", True)
