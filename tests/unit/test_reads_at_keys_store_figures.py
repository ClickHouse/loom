"""The keyed reads beside the point reads of `test_keyed_read_store_figures.py`: reads at
keys, ids or a block's identity that prune by the names alone and judge the rows after,
over memory (`reads.kind_heads`, `rows_at_keys`, `heads_at_keys`, `actors_by_key` and the
others below), its history at a past time (`past_time.scope_filled`, `holders_at`,
`key_of_id`), working memory (`working_memory._block_rows`, `_render_rows`, `_pg_write`)
and a knowledge write's pair (`source_claims.document_pair`). The rows and bytes such a
read takes grow with a row at the key its caller is not served, so a request whose label
scope can leave one out holds its store figures back (`reads._hold_figures_under`), and a
read that takes the rows whatever its caller reads holds them back in an org that may hold
a labelled row (`request_work.withhold_store_parts_in`).

A defect these fail on: any of these reads whose request keeps its `ch` or `pg` figures
under a scope that reads a label set of the shadow or leaves rows of the namespace out by
their removals, or, for a read whatever its caller reads, in an org that may hold a
labelled row; one that holds them back under the plain filter in an org that holds none;
and a `working_memory.get` whose `Server-Timing` tells a hidden block from no block.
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

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import source_claims
from server.memory import store as memory_repo
from server.memory.api.models_working_memory import WorkingMemoryGetInput
from server.memory.app import working_memory
from server.memory.store import past_time, pg_memory, pg_working_memory, reads
from server.memory.store.reads import WriterKey
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
KEY = ("a", "-", "-", "k")
IDENTITY = memory_repo.Identity(org=ORG, namespace=NS, agent="a")
HEAD_KEYS = [(ORG, NS, *KEY), (ORG, SHADOW, *KEY)]
BLOCK = SimpleNamespace(
    org=ORG,
    namespace=NS,
    agent="a",
    user_id="-",
    session_id="-",
    run_id="-",
    block_key="b",
    block_keys=["b"],
    limit=20,
)

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

Read = Callable[[RecordingCH], Awaitable[Any]]


async def _holds(ch: RecordingCH) -> Any:
    label = await label_scope.scope(ORG, [NS])
    return await reads.fetch_holds(ORG, label, [(SHADOW, *KEY)], ch=ch)


# Each read at keys under the request's label scope of NS, whose condition is tested after
# the rows at the keys are read.
SERVED: dict[str, Read] = {
    "kind_heads": lambda ch: reads.kind_heads(ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch),
    "heads_at_keys": lambda ch: reads.heads_at_keys(ORG, [NS], ["k"], ch=ch),
    "actors_by_key": lambda ch: reads.actors_by_key(
        ORG, [(NS, "k"), (SHADOW, "k")], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "served_heads_holding": lambda ch: reads.served_heads_holding(ORG, NS, [("k", "x")], ch=ch),
    "key_holds_established_fact": lambda ch: reads.key_holds_established_fact(ORG, NS, "k", ch=ch),
    "evidence_marks": lambda ch: reads.evidence_marks(ORG, NS, ["k"], ch=ch),
    "high_memory_ids": lambda ch: reads.high_memory_ids(ORG, NS, "k", [MID], ch=ch),
    "whole_rows": lambda ch: reads.whole_rows(ORG, NS, [{"memory_id": MID, "version": 1}], ch=ch),
    "guidance_heads": lambda ch: reads.guidance_heads(HEAD_KEYS),
    "row_dates": lambda ch: reads.row_dates(HEAD_KEYS),
    "fetch_holds": _holds,
    "past versions_at": lambda ch: past_time.versions_at(
        ORG, NS, [KEY], 10, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past versions_naming": lambda ch: past_time.versions_naming(
        ORG, NS, [(KEY, 1)], 10, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past version_rows": lambda ch: past_time.version_rows(
        ORG, NS, [(KEY, 1)], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past ladder": lambda ch: past_time.ladder(ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch),
    "past rows_today": lambda ch: past_time.rows_today(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past bounds_and_heads": lambda ch: past_time.bounds_and_heads(
        ORG, NS, [KEY], 10, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past holders_at": lambda ch: past_time.holders_at(
        ORG, NS, ["k"], 10, user_id=None, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past key_of_id": lambda ch: past_time.key_of_id(ORG, NS, MID, scope=WHOLE_NAMESPACE, ch=ch),
    "working memory render": lambda ch: working_memory._render_rows(BLOCK),
}

# Each read at keys that takes the rows whatever its caller reads, of one name or both.
WHATEVER: dict[str, Read] = {
    "served_key_rows": lambda ch: reads.served_key_rows(
        ORG, NS, "k", besides=("a", "-", "-"), scope=WHOLE_NAMESPACE, ch=ch
    ),
    "pending_heads_by_keys": lambda ch: reads.pending_heads_by_keys(ORG, NS, ["k"], cap=5, ch=ch),
    "fact_ids_by_keys": lambda ch: reads.fact_ids_by_keys(ORG, NS, ["k"], ch=ch),
    "key_heads_across_sessions": lambda ch: reads.key_heads_across_sessions(
        ORG, NS, "a", "-", ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "rows_at_keys, a write's plain filter": lambda ch: reads.rows_at_keys(
        ORG, NS, ["k"], label=label_scope.every_row(NS), ch=ch
    ),
    "rows_at_keys, both names": lambda ch: reads.rows_at_keys(
        ORG, NS, ["k"], label=label_scope.every_row(NS, SHADOW), ch=ch
    ),
    "hidden_keys": lambda ch: reads.hidden_keys(ORG, NS, ["k"], ch=ch),
    "keys_held_in_scope": lambda ch: reads.keys_held_in_scope(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "withheld_writer_keys": lambda ch: reads.withheld_writer_keys(
        ORG, NS, [WriterKey("a", "-", "k")], ch=ch
    ),
    "judged_heads": lambda ch: reads.judged_heads(HEAD_KEYS),
    "procedure_fields": lambda ch: reads.procedure_fields({HEAD_KEYS[1]: 1}),
    "working memory block": lambda ch: working_memory._block_rows(BLOCK),
    "knowledge document_pair": lambda ch: source_claims.document_pair(ORG, NS, "doc://a"),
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


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The ClickHouse authority, every client a recording one that answers no row."""

    def client() -> RecordingCH:
        return RecordingCH(strict=False)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(reads, "_default_client", client)
    monkeypatch.setattr(past_time, "_default_client", client)
    monkeypatch.setattr(working_memory, "get_client", client)
    monkeypatch.setattr("server.knowledge.store.documents._default_client", client)
    yield


async def _withheld(read: Read) -> bool:
    """Whether the request bag holds its store figures back once `read` ran in it."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        await read(RecordingCH(strict=False))
    return work.store_parts_withheld


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(SERVED))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_read_at_keys_under_a_scope_that_leaves_rows_out_holds_its_figures_back(
    name: str, scope: LabelScope, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(scope)
    assert await _withheld(SERVED[name])


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(SERVED))
async def test_a_read_at_keys_under_the_plain_filter_keeps_its_figures(
    name: str, scope_of: Callable[[LabelScope], None], org_labels: Callable[[bool], list[str]]
) -> None:
    """The scope decides, in an org that may hold labelled rows too: the plain filter of
    the target reads no shadow and leaves no row of it out."""
    scope_of(PLAIN)
    org_labels(True)
    assert not await _withheld(SERVED[name])


@pytest.mark.usefixtures("clickhouse")
async def test_a_read_at_keys_under_the_request_plain_filter_holds_them_where_labels_may_be(
    scope_of: Callable[[LabelScope], None], org_labels: Callable[[bool], list[str]]
) -> None:
    """`rows_at_keys` cannot tell the request's plain filter from the one a write passes
    whatever its caller reads, so a plain one holds the figures back where labels may be,
    and keeps them in an org that holds none."""
    scope_of(PLAIN)
    for possible in (True, False):
        org_labels(possible)
        label = await label_scope.scope(ORG, [NS])
        assert (
            await _withheld(lambda ch, label=label: reads.rows_at_keys(ORG, NS, ["k"], label=label))
            is possible
        )
    org_labels(False)
    assert await _withheld(lambda ch: reads.rows_at_keys(ORG, NS, ["k"], label=READS_A_SET))


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(WHATEVER))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_whatever_the_caller_reads_holds_its_figures_back_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Under the plain scope too, which reads no shadow: the org decides. In an org that
    holds no label set and no removal entry, no row is hidden from any reader."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert await _withheld(WHATEVER[name]) is possible
    assert set(asked) == {ORG}


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_postgres_authority_holds_them_back_as_clickhouse_does(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    async def no_write(*_: Any, **__: Any) -> Any:
        return pg_working_memory.Decided(None, False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_key_heads", nothing)
    monkeypatch.setattr(pg_memory, "live_sibling_heads", nothing)
    monkeypatch.setattr(pg_memory, "key_heads_across_sessions", nothing)
    monkeypatch.setattr(pg_working_memory, "heads", nothing)
    monkeypatch.setattr(pg_working_memory, "write", no_write)
    scope_of(PLAIN)
    org_labels(possible)
    for name in ("served_key_rows", "pending_heads_by_keys", "fact_ids_by_keys"):
        assert await _withheld(WHATEVER[name]) is possible, name
    assert await _withheld(WHATEVER["working memory block"]) is possible

    async def write(ch: RecordingCH) -> Any:
        return await working_memory._pg_write({"org": ORG}, BLOCK, lambda rows: None)

    assert await _withheld(write) is possible


class _BlockCH:
    """A ClickHouse client over the block's rows in `rows`, each (namespace, label set),
    whose statement reads 4 kB a row it answers and 4 kB more, folded into the request as
    the client folds a statement's summary."""

    def __init__(self, rows: list[tuple[str, int]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        names = (params or {}).get("names") or ()
        rows = [
            {
                "namespace": ns,
                "block_key": "b",
                "content": f"text of set {label}",
                "char_limit": 100,
                "version": 1 + label,
                "created_at": None,
                "updated_at": None,
                "tombstoned_at": None,
                "input_namespaces": [NS] if label else [],
                "label_set_id": label,
                "reach_removed": [],
                "derived_from_run": "",
            }
            for ns, label in self.rows
            if ns in names
        ]
        read = len(rows) + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return rows


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_working_memory_get_beside_a_hidden_block_tells_none(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block's read takes its rows under both names, a row of a set its caller does not
    read too: in an org that may hold one, `Server-Timing` is the same with and without
    it; in one that holds none, where no row is hidden, the answer keeps its `ch` part."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(working_memory, "note_served_blocks", lambda rows: None)
    # The loader read both of the shadow's sets, so the pair's split reads none by id.
    scope_of(dataclasses.replace(READS_A_SET, loaded={SHADOW: frozenset({1, 2})}))
    org_labels(possible)
    asked = WorkingMemoryGetInput(org=ORG, namespace=NS, agent="a", block_key="b")
    timing = {}
    for case, rows in {"alone": [(NS, 0)], "beside a hidden block": [(NS, 0), (SHADOW, 2)]}.items():
        ch = _BlockCH(rows)
        monkeypatch.setattr(working_memory, "get_client", lambda ch=ch: ch)
        with _request():
            out = await working_memory.handle_working_memory_get(asked)
            timing[case] = server_timing_header(1, narrowed=False)
        assert out.found and out.content == "text of set 0"
    if possible:
        assert timing["alone"] == timing["beside a hidden block"] == "app;dur=1"
    else:
        assert "ch;" in timing["alone"]


def _memory(table: str, namespace: str, label_set: int, value: str, version: int) -> str:
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', 'k', '{MID}', '{value}', {version}, "
        f"{label_set}, {entries}, 'active')"
    )


def _block(namespace: str, label_set: int, content: str, version: int) -> str:
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        "INSERT INTO loom.working_memory (org, namespace, agent, user_id, session_id, run_id, "
        "block_key, content, version, label_set_id, input_namespaces) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', '-', 'b', '{content}', {version}, "
        f"{label_set}, {entries})"
    )


HIDDEN = "hidden " + "h" * 4000
# Each statement, the table it reads, and the row its caller is served beside the shadow's
# row of another label set at the same key.
STATEMENTS: dict[str, tuple[Read, str, Callable[[str, int, str, int], str]]] = {
    "kind_heads": (
        SERVED["kind_heads"],
        "memory",
        lambda *a: _memory("memory", *a),
    ),
    "past versions_at": (
        SERVED["past versions_at"],
        "memory_versions",
        lambda *a: _memory("memory_versions", *a),
    ),
    "working memory block": (WHATEVER["working memory block"], "working_memory", _block),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(STATEMENTS))
async def test_a_hidden_row_at_the_key_grows_the_rows_the_read_reads(
    name: str,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the figures are held back: each statement, run on clickhouse-local over the
    production table, reads one more row with the shadow's row of another label set at the
    key, each insert a part of its own, than with the served row alone."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(READS_A_SET)
    read, table, row = STATEMENTS[name]
    ch = RecordingCH(strict=False)
    monkeypatch.setattr(working_memory, "get_client", lambda: ch)
    await read(ch)
    (call,) = ch.calls
    served, hidden = row(NS, 0, "shared", 1), row(SHADOW, 2, HIDDEN, 2)
    read_rows = {}
    for case, rows in {"alone": [served], "beside a hidden row": [served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read_rows[case] = rows_read(
                call.sql, call.params, path=Path(path), setup=[ddl(table), *rows]
            )
        assert answer, case
    assert read_rows["beside a hidden row"] > read_rows["alone"], read_rows
