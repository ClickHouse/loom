"""Reads whose rows and bytes grow with a row the caller is not served, so `Server-Timing`
and the request's ledger row would tell that row from no row if the request kept its store
figures. Each decides those figures before its first statement, whatever it finds.

By the scope it reads under (`request_work.withhold_store_parts_under`), for a read that
takes rows under a scope's names, its derived shadow's when the scope reads one, and applies
the label condition to the rows those names prune to, or for a caller that judges what it
reads by that scope:

- the knowledge plane's writers of a session (`session_lexical.session_writers`, which
  `conversation.delete` and every `deletable` flag read);
- the conflict check's first stage (`conflict_candidates.peer_candidates`) and its read of
  the pinned rows outside the writer's scope (`conflicts._foreign_pinned_rows`);
- `memory.bulk_set`'s read of the keepers an entry folds into (`bulk_set._bulk_identity_dupes`);
- a page of session digests (`summary_pages.verified_summary_page`);
- a report's citations and a stewardship item's heads (`reads.live_revisions`);
- the stewardship items a list derives (`stewardship.attention`), before its first read;
- the one target `stewardship.get`, `stewardship.assign` and `stewardship.review` address
  (`stewardship._target_events`), before its rows are read.

A scope whose condition reads a label column holds the figures back whatever this replica
knows yet of the org's labels; the plain filter holds them back where the org may hold a
labelled row, since a granule at the edge of a namespace's rows can hold a derived shadow's.

By the org check (`request_work.withhold_store_parts_in`), for a read that takes rows
whatever its caller is served, and whose caller keys what it reads next by what it found:

- the edges of the decisions mined from documents (`decision_sources.edges_of_documents`);
- a source's decision keys (`decision_moves.source_keys`);
- a belief-source repair's read of the capture's rows
  (`projection_failures._retry_belief_sources`);
- a person's erasure preview (`speaker_preview.speaker_preview`), before its first read;
- `memory.clear`'s read of every live head of its filter (`lifecycle.bulk_tombstone_scope`),
  on either authority.

A defect these fail on: a read whose `Server-Timing` differs between two worlds that differ
by one row the caller is not served; a read under a scope that reads a label set that keeps
its figures where the org check has seen none; a read under the plain filter that keeps
them in an org that may hold a labelled row, or holds them back in one that holds none; a
first stage that decides only when the index proposed keys; a read that decides only
after its first statement; a conflict check whose Postgres read of its candidates' heads
comes before any hold; and a caller that decides only after its first label-blind read.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput, SpeakerIdentifiersInput
from server.erasure.app import speaker_preview
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.store import session_lexical
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.app import bulk_set, conflicts, projection_failures, stewardship
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.domain.lineage import SUPPORTING_STATES
from server.memory.store import (
    conflict_candidates,
    decision_sources,
    lifecycle,
    pg_memory,
    protection_gate,
    reads,
    summary_pages,
)
from server.memory.store import decision_moves as decision_moves_store
from server.memory.store import stewardship as stewardship_store
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, ddl_less_vector_codec, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
VALUE = "The release branch is cut on Mondays."

# A scope that reads the shadow's label set 1, beside a row of set 2 it does not read.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
# A removal entry whose rule lapsed, which the caller holds: a write is judged beside no
# row that carries it (`label_scope.beside_write`).
LAPSED = "finance#0:default_label"
HOLDS_A_LAPSED_ENTRY = LabelScope(targets=(NS,), lapsed_held={NS: (LAPSED,)}, org=ORG)


class _FiguresCH:
    """A ClickHouse client whose every statement reads one row more in the world with the
    row the caller is not served, and answers no row: the label condition leaves that row
    out after reading it. Each statement's summary is folded into the request as the client
    folds it, and whether the request held its figures back when it was sent is noted."""

    def __init__(self, hidden: bool) -> None:
        self.hidden = hidden
        self.statements = 0
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.statements += 1
        self.held.append(request_work.store_parts_withheld())
        read = 1 + int(self.hidden)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await self.query_all(sql, params)
        return None


class _OneCandidateCH(_FiguresCH):
    """A `_FiguresCH` whose every statement answers one conflict candidate, inside the
    reach of `_peer_params`."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        await super().query_all(sql, params)
        return [
            {
                "namespace": NS,
                "agent": "a",
                "user_id": "-",
                "session_id": "-",
                "memory_key": "peer",
                "dist": 0.1,
            }
        ]


def _peer_params() -> dict[str, Any]:
    """A conflict check's parameters for a write of key `k` of NS."""
    return {
        "org": ORG,
        "ns": NS,
        "mt": "semantic",
        "self_key": "k",
        "emb": [0.1, 0.2, 0.3],
        "max_dist": 0.5,
        "dim": 3,
    }


async def _session_writers(ch: Any) -> Any:
    """The writers of one session of NS, as `conversation.delete` reads them."""
    return await session_lexical.session_writers(ORG, [(NS, "s1")], ch=ch)


async def _first_stage(ch: Any) -> Any:
    """The conflict check's first stage for a write of label set 1, beside its own set."""
    label = label_scope.beside_write(await label_scope.scope(ORG, [NS]), 1)
    return await conflict_candidates.peer_candidates(
        ch, _peer_params(), "", 10, label=label, method="exact"
    )


async def _foreign_pinned(ch: Any) -> Any:
    """The conflict check's pinned rows outside a writer's scope it cannot resolve, for a
    write of label set 1."""
    return await conflicts._foreign_pinned_rows(
        ch, _peer_params(), None, write_scope=EVERYWHERE_KEY, label_set_id=1
    )


def _batch() -> MemoryBulkSetInput:
    return MemoryBulkSetInput(
        org=ORG,
        namespace=NS,
        agent="a",
        user_id="u",
        session_id="s-new",
        entries=[_BulkSetEntry(memory_key="k", memory_type="semantic", value=VALUE)],
    )


async def _keepers(ch: Any) -> Any:
    """`memory.bulk_set`'s read of the keepers of its one entry's bytes."""
    return await bulk_set._bulk_identity_dupes(ch, _batch())


async def _digest_page(ch: Any) -> Any:
    """A page of NS's session digests, as `memory.digests` and `memory.outline` read it."""
    return await summary_pages.verified_summary_page(
        ch, org=ORG, namespace=NS, where="org = {org:String}", params={"org": ORG}, limit=1
    )


async def _revisions(ch: Any) -> Any:
    """The live revision of one key of NS, as a stewardship item or a report's sample cites
    it."""
    return await reads.live_revisions(
        ORG,
        NS,
        scope=WHOLE_NAMESPACE,
        memory_ids=[],
        identities=[("a", "-", "-", "k")],
        hash_max_bytes=1024,
        ch=ch,
    )


Read = Callable[[Any], Awaitable[Any]]

# The scope under which each read leaves out a row it reads: one that reads a label set,
# and for the keeper read, which reads only the namespace's own rows, one that holds a
# lapsed removal entry.
LEAVES_OUT: dict[str, LabelScope] = {"bulk_set._bulk_identity_dupes": HOLDS_A_LAPSED_ENTRY}

READS: dict[str, Read] = {
    "session_lexical.session_writers": _session_writers,
    "conflict_candidates.peer_candidates": _first_stage,
    "conflicts._foreign_pinned_rows": _foreign_pinned,
    "bulk_set._bulk_identity_dupes": _keepers,
    "summary_pages.verified_summary_page": _digest_page,
    "reads.live_revisions": _revisions,
}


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
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _timing(read: Read, *, hidden: bool) -> tuple[str, list[bool]]:
    """`Server-Timing` of a request that ran `read` in the world with or without the row
    the caller is not served, and whether the request held its figures back when each
    statement was sent."""
    ch = _FiguresCH(hidden)
    with _request():
        await read(ch)
        timing = server_timing_header(1, narrowed=False)
    return timing, ch.held


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READS))
async def test_a_row_the_scope_leaves_out_leaves_the_figures_as_no_row(
    name: str,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Under a scope that leaves out a row the read reads (`LEAVES_OUT`), the figures are
    held back before the read's first statement, and the request's `Server-Timing` is the
    same with and without that row, even where this replica's check of the org has seen no
    labelled row yet."""
    asked = org_labels(False)
    scope_of(LEAVES_OUT.get(name, READS_A_SET))
    alone, held = await _timing(READS[name], hidden=False)
    beside, held_beside = await _timing(READS[name], hidden=True)
    assert alone == beside == "app;dur=1"
    held += held_beside
    assert held and all(held), held
    assert asked == []


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize(
    ("possible", "withheld"),
    [(True, True), (False, False)],
    ids=["an org that may hold a labelled row", "an org that holds none"],
)
async def test_the_plain_filter_decides_by_the_org_check(
    name: str,
    possible: bool,
    withheld: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """The plain filter names no shadow, but a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it: the figures are held back where the
    org may hold a labelled row, and kept where it holds none."""
    asked = org_labels(possible)
    scope_of(PLAIN)
    ch = _FiguresCH(True)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await READS[name](ch)
    assert work.store_parts_withheld is withheld
    assert ch.held and set(ch.held) == {withheld}, ch.held
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse_authority")
async def test_a_first_stage_on_no_proposed_key_decides_all_the_same(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """A stage that ranks the keys the scope's index proposed sends no statement for none,
    and still decides: the check's later reads, the pinned rows past the candidates among
    them, read under the same scope, whatever the index proposed."""
    org_labels(False)
    scope_of(READS_A_SET)
    ch = _FiguresCH(True)
    label = label_scope.beside_write(await label_scope.scope(ORG, [NS]), 1)
    work = request_work.RequestWork()
    with request_work.bind(work):
        rows = await conflict_candidates.peer_candidates(
            ch, _peer_params(), "", 10, label=label, method="exact", keys=[]
        )
    assert rows == [] and ch.statements == 0
    assert work.store_parts_withheld


async def test_the_candidates_heads_on_postgres_are_read_after_the_first_stage_decides(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conflict check's second stage from the Postgres heads (`conflicts._peer_heads`)
    reads the heads of the candidates the first stage found whatever the scope admits,
    and judges them after: the first stage's scope has decided before either read, even
    where this replica's check of the org has seen no labelled row yet."""
    org_labels(False)
    scope_of(READS_A_SET)
    heads_held: list[bool] = []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        heads_held.append(request_work.store_parts_withheld())
        return {}

    async def exact(*_: Any) -> str:
        return "exact"

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(conflicts, "_serving_method", exact)
    ch = _OneCandidateCH(False)
    work = request_work.RequestWork()
    with request_work.bind(work):
        rows = await conflicts.nearest_peer_rows(
            ch, _peer_params(), write_scope=EVERYWHERE_KEY, from_heads=True, label_set_id=1
        )
    assert rows == []
    assert heads_held == [True]
    assert ch.held == [True]


@pytest.mark.usefixtures("clickhouse_authority")
async def test_outside_a_request_and_in_private_work_nothing_is_held_or_asked(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    from server.core.diagnostics import private_work

    asked = org_labels(True)
    scope_of(PLAIN)
    for name in sorted(READS):
        await READS[name](_FiguresCH(True))
    work = request_work.RequestWork()
    with request_work.bind(work), private_work():
        for name in sorted(READS):
            await READS[name](_FiguresCH(True))
    assert not work.store_parts_withheld
    assert asked == []


async def test_under_postgres_the_keeper_read_holds_before_the_undelivered_revisions_read(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the keeper read reads the authority's undelivered
    revisions first, and checks the keepers found against their heads there
    (`_keepers_on_the_authority`): the scope decides before the first of those reads,
    whatever they find."""
    heads_read: list[Any] = []
    held: list[bool] = []

    async def no_unpublished(*_: Any, **__: Any) -> list[Any]:
        held.append(request_work.store_parts_withheld())
        request_work.note_pg_statement(1.0)
        return []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        heads_read.append(list(keys))
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "unpublished_keepers", no_unpublished)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    org_labels(False)
    scope_of(HOLDS_A_LAPSED_ENTRY)
    for hidden in (False, True):
        work = request_work.RequestWork()
        with request_work.bind(work):
            await _keepers(_FiguresCH(hidden))
        assert work.store_parts_withheld
    assert held == [True, True]
    assert heads_read == [[], []]


# Rows of other keys of the namespace under the batch's identity, a part each, as a
# namespace written over time holds them: 8,000 rows, so its last granule of 128 is half
# full once the parts merge.
_OTHER_ROWS = [
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, content_sha256, version, status, actor) SELECT "
    f"'{ORG}', '{NS}', 'a', 'u', '-', concat('f', toString(number * 4 + {part})), "
    "generateUUIDv4(), repeat('x', 300), hex(SHA256(toString(number))), 1, 'active', "
    "'human:bo' FROM numbers(2000)"
    for part in range(4)
]
# The shadow's row of label set 2 under the batch's identity, holding the entry's bytes.
_HIDDEN = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, content_sha256, version, label_set_id, input_namespaces, status, "
    "actor) VALUES "
    f"('{ORG}', '{SHADOW}', 'a', 'u', 's-old', 'kept', generateUUIDv4(), '{VALUE}', "
    f"'{sha256_value(VALUE)}', 2, 2, ['{NS}'], 'active', 'human:ana')"
)
# The namespace's row under the batch's identity holding the entry's bytes and carrying
# the lapsed entry.
_LAPSED_ROW = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, content_sha256, version, reach_removed, status, actor) VALUES "
    f"('{ORG}', '{NS}', 'a', 'u', 's-old', 'kept', generateUUIDv4(), '{VALUE}', "
    f"'{sha256_value(VALUE)}', 2, ['{LAPSED}'], 'active', 'human:ana')"
)
_MERGED = "OPTIMIZE TABLE loom.memory FINAL"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize(
    ("scope", "possible", "merged", "hidden"),
    [(HOLDS_A_LAPSED_ENTRY, False, False, _LAPSED_ROW), (PLAIN, True, True, _HIDDEN)],
    ids=["a scope that holds a lapsed entry", "the plain filter, the parts merged"],
)
async def test_the_keeper_read_reads_more_rows_beside_a_row_the_scope_leaves_out(
    scope: LabelScope,
    possible: bool,
    merged: bool,
    hidden: str,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Why the figures are held back: run on clickhouse-local over the production table,
    the keeper read reads more rows with a row holding the entry's bytes it leaves out
    than without it, and answers no keeper either way. Under a scope that holds a lapsed
    entry the names take the namespace's row carrying it, in a part of its own; under the
    plain filter, once the parts merge, the shadow's first rows, its row of set 2 among
    them, share the namespace's last granule."""
    org_labels(possible)
    scope_of(scope)
    ch = RecordingCH(strict=False)
    await _keepers(ch)
    (call,) = ch.calls
    read = {}
    for case, rows in {"no row": [], "a hidden row": [hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *_OTHER_ROWS, *rows, *([_MERGED] if merged else [])]
            answer, read[case] = rows_read(call.sql, call.params, path=Path(path), setup=setup)
        assert answer == [], case
    assert read["a hidden row"] > read["no row"], read


# Turns of other sessions of the namespace, a part each, and one turn of the session asked.
_OTHER_TURNS = [
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content, "
    "writer) SELECT "
    f"'{ORG}', '{NS}', 'a', concat('t', toString(number % 400 + {part} * 400)), "
    "toString(number), 'user', repeat('x', 300), 'human:bo' FROM numbers(2000)"
    for part in range(4)
] + [
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content, "
    f"writer) VALUES ('{ORG}', '{NS}', 'a', 's1', 'm1', 'user', 'hello', 'human:bo')"
]
# The session's turn in the shadow, drawn from a per-item read of label set 2.
_HIDDEN_TURN = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content, "
    "writer, label_set_id, input_namespaces) VALUES "
    f"('{ORG}', '{SHADOW}', 'a', 's1', 'm2', 'user', 'hidden', 'human:ana', 2, ['{NS}'])"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.usefixtures("clickhouse_authority")
async def test_the_session_writers_read_reads_more_rows_beside_a_turn_the_scope_leaves_out(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Why `conversation.delete`'s writer check holds them back: run on clickhouse-local
    over the production tables, it reads more rows with the session's shadow turn of set 2,
    a part of its own, than without it, and answers the same writers either way."""
    org_labels(False)
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    await _session_writers(ch)
    (call,) = ch.calls
    tables = [
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        ddl("memory_evidence"),
    ]
    read, answers = {}, {}
    for case, rows in {"no turn": [], "a hidden turn": [_HIDDEN_TURN]}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [*tables, *_OTHER_TURNS, *rows]
            answers[case], read[case] = rows_read(
                call.sql, call.params, path=Path(path), setup=setup
            )
    assert answers["no turn"] == answers["a hidden turn"] != []
    assert read["a hidden turn"] > read["no turn"], read


# Reads that take rows whatever any label scope admits and whose callers key what they read
# next by what these found: in an org that may hold a labelled row they decide before they
# read, so neither their own figures nor whether the reads after them run tell a row the
# caller is not served from no row.


def _belief_sources_failure() -> projection_failures.ProjectionFailureRow:
    """A capture's failed belief-source links of its key `k`, under its session."""
    return projection_failures.ProjectionFailureRow(
        failure_id="f1",
        org=ORG,
        namespace=NS,
        agent="a",
        projection="memory_belief_sources",
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={"evidence_ids": ["ev-1"], "session_id": "s1"},
    )


ORG_DECIDED: dict[str, Read] = {
    "decision_sources.edges_of_documents": lambda ch: decision_sources.edges_of_documents(
        ORG, NS, ["doc"], ch=ch
    ),
    "decision_moves.source_keys": lambda ch: decision_moves_store.source_keys(
        ORG, NS, "src", SUPPORTING_STATES, ch=ch
    ),
    "projection_failures._retry_belief_sources": lambda ch: (
        projection_failures._retry_belief_sources(_belief_sources_failure(), ch=ch)
    ),
}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(ORG_DECIDED))
async def test_a_label_blind_read_whose_finds_key_the_next_reads_decides_first(
    name: str, org_labels: Callable[[bool], list[str]]
) -> None:
    """In an org that may hold a labelled row, the figures are held back before the read's
    first statement, and the request's `Server-Timing` is the same with and without a row
    the caller is not served among those the read takes; in one that holds none, the read
    keeps its figures."""
    asked = org_labels(True)
    alone, held = await _timing(ORG_DECIDED[name], hidden=False)
    beside, held_beside = await _timing(ORG_DECIDED[name], hidden=True)
    assert alone == beside == "app;dur=1"
    held += held_beside
    assert held and all(held), held
    assert set(asked) == {ORG}
    org_labels(False)
    timing, held = await _timing(ORG_DECIDED[name], hidden=True)
    assert held and not any(held) and "ch;" in timing


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_clear_decides_before_it_reads_the_heads_of_its_filter(
    authority: str, org_labels: Callable[[bool], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`memory.clear` reads every live head of its filter whatever the caller is served, on
    either authority, so the bytes and the time its reads take follow a row the caller is
    not served, which no count in its answer gives. In an org that may hold a labelled row
    the figures are held back before its first statement, since a clear that stops on a
    contended page files its ledger row then, and the request's `Server-Timing` is the same
    with and without such a row; in one that holds none, the clear keeps its figures."""
    postgres = authority == "postgres"
    world: list[bool] = []
    pg_held: list[bool] = []

    async def no_rule(*_: Any, **__: Any) -> Callable[[Any], bool]:
        return lambda _head: False

    async def heads_in(*_: Any, **__: Any) -> list[Any]:
        pg_held.append(request_work.store_parts_withheld())
        request_work.note_pg_statement(1.0 + world[-1])
        return []

    async def clear(ch: _FiguresCH) -> Any:
        world.append(ch.hidden)
        return await lifecycle.bulk_tombstone_scope(org=ORG, namespace=NS, user_id="u", ch=ch)

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(protection_gate, "skipper", no_rule)
    monkeypatch.setattr(pg_memory, "live_heads_in", heads_in)
    asked = org_labels(True)
    alone, ch_held = await _timing(clear, hidden=False)
    beside, ch_held_beside = await _timing(clear, hidden=True)
    held = pg_held + ch_held + ch_held_beside
    assert held and all(held), held
    assert alone == beside == "app;dur=1"
    assert set(asked) == {ORG}
    org_labels(False)
    timing, _ = await _timing(clear, hidden=True)
    assert ("pg;" if postgres else "ch;") in timing


class _Stop(Exception):
    """Ends a call at its first read."""


@pytest.fixture
def first_read(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any, str], list[bool]]:
    """Patch `name` of `module`, a caller's first read, to note whether the request held
    its figures back when it was called, and end the call there."""

    def install(module: Any, name: str) -> list[bool]:
        held: list[bool] = []

        async def read(*_: Any, **__: Any) -> Any:
            held.append(request_work.store_parts_withheld())
            raise _Stop

        monkeypatch.setattr(module, name, read)
        return held

    return install


async def _attention() -> Any:
    """`stewardship.list`'s derivation of NS's items."""
    from datetime import datetime

    return await stewardship.attention(ORG, NS, datetime(2026, 1, 5))


async def _target_read() -> Any:
    """`stewardship.get`'s read of one target's rows of NS."""
    return await stewardship._target_events(ORG, NS, ("memory", "k", "a"), 1)


def _preview_input(**kw: Any) -> ErasureSpeakerPreviewInput:
    return ErasureSpeakerPreviewInput(
        org=ORG, namespaces=[NS], identifiers=SpeakerIdentifiersInput(emails=["p@x.io"]), **kw
    )


# Each caller whose first read takes rows whatever its caller is served, the module and
# name of that read, and whether it judges what it serves by the request's scope.
FIRST_READS: dict[str, tuple[Callable[[], Awaitable[Any]], Any, str, bool]] = {
    "stewardship.attention": (_attention, stewardship.store, "namespace_state", True),
    "stewardship._target_events": (_target_read, stewardship_store, "target_events", True),
    "speaker_preview, a first page": (
        lambda: speaker_preview.speaker_preview(_preview_input(), caller=None),
        speaker_preview,
        "_authorized_namespaces",
        False,
    ),
    "speaker_preview, a later page": (
        lambda: speaker_preview.speaker_preview(
            _preview_input(preview_id="00000000-0000-0000-0000-0000000000a1"), caller=None
        ),
        speaker_preview,
        "_continue",
        False,
    ),
}


@pytest.mark.usefixtures("clickhouse_authority")
@pytest.mark.parametrize("name", sorted(FIRST_READS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(PLAIN, True), (PLAIN, False), (READS_A_SET, False)],
    ids=["plain, org may hold labels", "plain, org holds none", "reads a set, org holds none"],
)
async def test_a_caller_decides_before_its_first_label_blind_read(
    name: str,
    scope: LabelScope,
    possible: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    first_read: Callable[[Any, str], list[bool]],
) -> None:
    """Decided before the read, whatever it finds: by the org check, and for a caller
    that judges its rows by the request's scope, by that scope too."""
    org_labels(possible)
    scope_of(scope)
    run, module, read, judged = FIRST_READS[name]
    held = first_read(module, read)
    work = request_work.RequestWork()
    with request_work.bind(work), pytest.raises(_Stop):
        await run()
    assert held == [possible or (judged and scope is READS_A_SET)]
