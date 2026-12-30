"""A read of memory at keys or ids prunes by the namespace names alone and applies the
label condition after the merge (`reads._get_by_key`, `_row_by_id`, `_keys_locate`,
`_newest_by_ids_sql`), so the rows and bytes it reads grow with a row at the key that the
caller is not served: another label set's version of the key in the derived shadow. Those
figures reach the caller in the `ch` part of `Server-Timing` and the request's ledger row.
So a request whose label scope can leave such a row out holds its store figures back
(`request_work.withhold_store_parts`), decided by the scope and never by what the read
found, and a read of a key's head or versions whatever its caller reads (a write's head
read, the pair read under both names) holds them back in every request.

A defect these fail on: a read at keys or ids under a scope that reads a label set of the
shadow, that leaves rows of the namespace out by their removals, or that names a shadow,
or a write's own-writer read, whose request keeps its store figures, under either memory
authority; a write's head read or a read of a key's versions under both names that keeps
them; a read under the plain filter that holds them back; and a choice that follows
whether the read found a row.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.diagnostics import private_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.app import labels
from server.memory.store import pg_memory, records
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.memory_rows import projection_row

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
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
}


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
async def test_a_read_at_keys_under_the_plain_filter_keeps_its_figures(
    name: str, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(PLAIN)
    assert not await _withheld(READS[name])


@pytest.mark.usefixtures("clickhouse_authority")
async def test_a_read_under_a_shadows_own_name_holds_its_figures_back() -> None:
    """A scope of the shadow's own name reads every row there, whatever set it carries."""
    in_shadow = memory_repo.Identity(org=ORG, namespace=SHADOW, agent="a")
    assert await _withheld(
        lambda ch: memory_repo.get_by_key(in_shadow, "k", scope=WHOLE_NAMESPACE, ch=ch)
    )


@pytest.mark.usefixtures("clickhouse_authority")
async def test_a_writers_own_rows_read_by_id_hold_its_figures_back(
    scope_of: Callable[[LabelScope], None],
) -> None:
    """A write's own-writer clause reads every shadow row of its writer, of any set."""
    scope_of(PLAIN)
    assert await _withheld(
        lambda ch: memory_repo.get_by_id(
            MID, org=ORG, namespace=NS, scope=WHOLE_NAMESPACE, ch=ch, own_actor="human:ana"
        )
    )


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


@pytest.mark.parametrize("scope", [READS_A_SET, PLAIN], ids=["reads a set", "plain"])
async def test_the_postgres_authority_holds_them_back_as_clickhouse_does(
    scope: LabelScope, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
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
    for name in ("get_by_key", "get_by_id", "get_many_by_keys", "versions_by_ids"):
        assert await _withheld(READS[name]) is (scope is READS_A_SET), name


# The reads of a key's head or versions whatever the caller reads: a write's head read and
# the pair read under both names, whose statements, and the write's after them, follow a
# version the caller is not served.
WRITE_READS: dict[str, Read] = {
    "get_by_key_for_write": lambda ch: memory_repo.get_by_key_for_write(IDENTITY, "k", ch=ch),
    "live_heads_of_key": lambda ch: memory_repo.live_heads_of_key(
        IDENTITY, "k", scope=WHOLE_NAMESPACE, strong=True, ch=ch
    ),
    "active_records_of_key": lambda ch: records.active_records_of_key(
        ORG, NS, "schema", "k", ch=ch
    ),
}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(WRITE_READS))
async def test_a_read_whatever_the_caller_reads_holds_its_figures_back_under_any_scope(
    name: str, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(PLAIN)
    assert await _withheld(WRITE_READS[name])


async def test_a_bulk_writes_pair_read_holds_its_figures_back(
    scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(memory_repo, "label_heads_by_identity_keys", no_heads)
    scope_of(PLAIN)
    work = request_work.RequestWork()
    with request_work.bind(work):
        assert await labels.key_pairs(IDENTITY, ["k"]) == {}
    assert work.store_parts_withheld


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


def _insert(namespace: str, label_set: int, value: str, version: int) -> str:
    entries = "['team']" if label_set else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', 'k', '{MID}', '{value}', {version}, "
        f"{label_set}, {entries}, 'active')"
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
    shadow's version of another label set at the key, each insert a part of its own, and
    reads one more row with that version there."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    await READS["get_by_key"](ch)
    (call,) = ch.calls
    served = _insert(NS, 0, "shared", 1)
    hidden = _insert(SHADOW, 2, "hidden " + "h" * 4000, 2)
    read = {}
    for case, rows in {"alone": [served], "beside a hidden version": [served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *_OTHER_KEYS, *rows]
            read[case] = rows_read(call.sql, call.params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside a hidden version"]
    assert [r["value"] for r in alone] == [r["value"] for r in beside] != []
    assert n_beside > n_alone, read
