"""A read of a document address under a target and its derived shadow, judged by the
request's label scope after the read (`source_claims.served_document`, `served_heads`,
sized or not, `served_documents`, `documents.label_split`), counts the same work on the
request whether the shadow holds a row the scope hides at the address or holds nothing
there: the same ClickHouse and Postgres statements, rows and bytes, and so the same `ch`
and `pg` parts of `Server-Timing`. A row there is read under every label, and under the
Postgres authority a head found there that is owed, unbacked or headless takes more
statements (`documents._newest`), so inside a request the shadow's read is private work
whose statements still name the op in `log_comment` (`ch.uncounted_in_request`); a
worker pass, which reads for no caller, counts it. The statements are those the fakes
below note, one for each read the store sends, each ClickHouse one with the
`log_comment` the client would send (`ch.query_settings`).

The target's own read counts, and takes its row at an address whatever label columns it
carries. So a request whose `source_claims.served_document`, `served_heads` (sized or not)
or `served_documents` reads under a scope that leaves rows of the target itself out (a
removal entry its caller does not hold, or removals it could not read) holds its store
figures back (`request_work.withhold_store_parts_under`), decided by the scope before the
read, and the answer, `Server-Timing` and the ledger row's `out_ch_*` and `out_pg_*`
columns are the same whether the target holds such a row at an address or nothing there.
A caller whose scope reads every row of the target keeps them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime
from typing import Any, NamedTuple

import pytest

from server.core import ch, diagnostics, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import source_claims
from server.knowledge.store import document_removals, document_text, pg_documents
from server.knowledge.store import documents as documents_repo
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "kb://plan.md"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 8, 7  # the shadow's set the scope reads, and one it does not
AT = datetime(2030, 1, 1)
# The query tag of the request or the pass, and the op its first word names.
TAG, OP = "knowledge.get req-1", "knowledge.get"


def _row(namespace: str, version: int, label: int = 0, uri: str = URI) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": uri,
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Plan",
        "content": "text",
        "content_bytes": 4,  # the text's UTF-8 bytes, as a sized read selects them
        "tags": [],
        "metadata": "{}",
        "version": version,
        "revision": version,
        "superseded_at": None,
        "ingested_at": AT,
        "label_set_id": label,
        "input_namespaces": ["hr#0"] if label else [],
        "reach_removed": [],
    }


def _sent(comments: list[tuple[str, str]], name: str, rows: int) -> None:
    """Note one ClickHouse statement about `name` that found `rows` rows: its summary on the
    bound work (100 bytes a row), and the `log_comment` the client would send with it."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )
    comments.append((name, ch.query_settings().get("log_comment", "")))


class _CH:
    """`loom.documents` rows by (namespace, address), each statement noted (`_sent`)."""

    def __init__(
        self, rows: dict[tuple[str, str], dict[str, Any]], comments: list[tuple[str, str]]
    ) -> None:
        self.rows, self.comments = rows, comments

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.documents FINAL" in sql, sql
        found = [
            dict(self.rows[(params["ns"], u)])
            for u in params["uris"]
            if (params["ns"], u) in self.rows
        ]
        if "text_bytes" in sql:  # a head read without its text (`revision_heads`)
            for row in found:
                row["text_bytes"] = len(row["content"])
                row["deleted"] = row["superseded_at"] is not None
        _sent(self.comments, params["ns"], len(found))
        return found


class _LabelSets:
    """`loom.label_sets` read by id under the ClickHouse authority
    (`namespace_labels._by_id`), each statement noted (`_sent`): every id holds a set of
    one entry."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.label_sets FINAL" in sql, sql
        self.state["sets_read"].append(sorted(params["ids"]))
        _sent(self.state["comments"], params["shadow"], len(params["ids"]))
        return [{"label_set_id": i, "input_namespaces": ["hr#0"]} for i in params["ids"]]


# How the shadow holds the hidden document at the address: its head and its ClickHouse row.
_STATES = {
    # Published: the head and ClickHouse's row at one version.
    "published": (pg_documents.Head(_row(SHADOW, 2, HIDDEN), owed=False), _row(SHADOW, 2, HIDDEN)),
    # Owed: committed, not yet in ClickHouse.
    "owed": (pg_documents.Head(_row(SHADOW, 2, HIDDEN), owed=True), None),
    # Unbacked: a head that owes nothing above any row ClickHouse shows.
    "unbacked": (pg_documents.Head(_row(SHADOW, 2, HIDDEN), owed=False), None),
    # Headless: a row no head answers for (a build that commits no heads wrote it).
    "headless": (None, _row(SHADOW, 2, HIDDEN)),
}
# Under the ClickHouse authority a shadow holds a row or none.
_CH_STATES = {"stored": _STATES["published"]}


def _cases() -> list[Any]:
    cases = [pytest.param(True, s, id=f"postgres {s}") for s in _STATES]
    return cases + [pytest.param(False, s, id=f"clickhouse {s}") for s in _CH_STATES]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The target holds a published document at the address, which the scope reads; the
    scope reads the shadow's set `SHARED` alone."""
    state: dict[str, Any] = {
        "heads": {(NS, URI): pg_documents.Head(_row(NS, 1), owed=False)},
        "rows": {(NS, URI): _row(NS, 1)},
        "sets_read": [],
        # (namespace, log_comment) of each ClickHouse statement, in order.
        "comments": [],
        # The names of each label scope taken, and whether it was taken in private work.
        "scopes": [],
    }
    scope = LabelScope(
        targets=(NS,),
        shadows={SHADOW: (SHARED,)},
        loaded={SHADOW: frozenset({SHARED})},
    )

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        request_work.note_pg_statement(1.0)
        return {u: h for u in uris if (h := state["heads"].get((namespace, u))) is not None}

    async def purges(addresses: Any, *, ch: Any = None) -> list[Any]:
        _sent(state["comments"], addresses[0][1], 0)
        return []

    async def text_at(
        org: str, namespace: str, at: Any, *, columns: Any = (), ch: Any = None
    ) -> dict[str, dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        return {u: {c: "text" for c in columns} for u in at}

    async def head_revisions(
        org: str, namespace: str, held: Any
    ) -> dict[str, pg_documents.HeadRevision]:
        request_work.note_pg_statement(1.0)
        found = {u: h for u in held if (h := state["heads"].get((namespace, u))) is not None}
        return {
            u: pg_documents.HeadRevision(
                int(h.row["version"]), int(h.row["revision"]), deleted=False, text_bytes=0
            )
            for u, h in found.items()
        }

    async def fetch_rows(sql: str, org: str, shadow: str, ids: list[int]) -> list[Any]:
        """`loom.label_sets` read by id under the Postgres authority: one statement."""
        assert "FROM loom.label_sets" in sql, sql
        request_work.note_pg_statement(1.0)
        state["sets_read"].append(sorted(ids))
        return [{"label_set_id": i, "input_namespaces": ["hr#0"]} for i in ids]

    async def scope_of(org: str, names: Any) -> LabelScope:
        state["scopes"].append((tuple(names), diagnostics.codes_only()))
        assert list(names) == [NS]
        return scope

    monkeypatch.setattr(
        documents_repo, "_default_client", lambda: _CH(state["rows"], state["comments"])
    )
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(pg_documents, "head_revisions", head_revisions)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(document_text, "text_at", text_at)
    monkeypatch.setattr(ch, "get_client", lambda: _LabelSets(state))
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    return state


async def _served_document() -> Any:
    row = await source_claims.served_document(ORG, NS, URI)
    return None if row is None else (row.namespace, row.version)


async def _served_heads() -> Any:
    heads = await source_claims.served_heads(ORG, NS, [URI])
    return {u: (h["namespace"], h["version"]) for u, h in heads.items()}


async def _sized_served_heads() -> Any:
    """The heads a citation check and a proposal's document source read
    (`source_claims.served_document_heads`), with the bytes of each head's text."""
    heads = await source_claims.served_heads(ORG, NS, [URI], deleted=False, sized=True)
    return {u: (h["namespace"], h["version"], h["content_bytes"]) for u, h in heads.items()}


async def _served_documents() -> Any:
    heads = await source_claims.served_documents(ORG, NS, [URI])
    return {u: (h["namespace"], h["version"]) for u, h in heads.items()}


async def _label_split() -> Any:
    kept, hidden = await documents_repo.label_split(ORG, NS, [URI], own_write=True)
    return {u: [(r["namespace"], r["version"]) for r in rows] for u, rows in kept.items()}, hidden


_READERS: dict[str, Callable[[], Awaitable[Any]]] = {
    "served_document": _served_document,
    "served_heads": _served_heads,
    "sized_served_heads": _sized_served_heads,
    "served_documents": _served_documents,
    "label_split": _label_split,
}


async def _counted(
    read: Callable[[], Awaitable[Any]], *, request: bool = True
) -> tuple[Any, tuple[int, ...], str]:
    """The answer, the counted work and the `Server-Timing` of one read in its own HTTP
    request under `TAG`, or with `request` False in a worker pass's own work."""
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements)
    return answer, work, timing


def _target_work(postgres: bool) -> tuple[int, int, int, int]:
    """The target's own read, counted: one ClickHouse statement finding its row, and under
    the Postgres authority one read of its heads."""
    return (1, 1, 100, 1) if postgres else (1, 1, 100, 0)


@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize(("postgres", "held"), _cases())
async def test_a_hidden_shadow_row_counts_no_work_on_the_request(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    held: str,
    reader: str,
) -> None:
    """Fails when the read of a shadow row the caller's labels hide shows in the request's
    counted work: its bytes, or the statements a head owed, unbacked or headless takes
    under the Postgres authority (the purge records, the text, a read with sequential
    consistency) would tell the caller what the shadow holds at an address it may not
    read. The answer is the target's document either way, and the work counted is the
    target's own read alone, which stays counted."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    read = _READERS[reader]
    missing = await _counted(read)
    head, row = {**_STATES, **_CH_STATES}[held]
    if head is not None:
        world["heads"][(SHADOW, URI)] = head
    if row is not None:
        world["rows"][(SHADOW, URI)] = row
    hidden = await _counted(read)
    assert hidden == missing
    assert missing[1] == _target_work(postgres)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_heads_unknown_set_counts_no_work_on_the_request(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the read by id of a label set the scope's loader did not read, which a
    hidden shadow head carries, counts on the request (`labels.with_capped_kept`): whether
    that set is a person's kept one decides which document is served, so it is read, but
    it is read for a head the caller may not read as for none."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    missing = await _counted(_served_documents)
    world["heads"][(SHADOW, URI)], world["rows"][(SHADOW, URI)] = _STATES["published"]
    hidden = await _counted(_served_documents)
    assert world["sets_read"] == [[HIDDEN]]
    assert hidden == missing
    assert missing[1] == _target_work(postgres)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_shadow_reads_statements_name_the_tags_first_word(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a ClickHouse statement of the shadow's uncounted read reaches
    `system.query_log` with no `log_comment`, where an operator groups statements by op
    (`ch.op_named`), or with the request id, which would join it to the request's ledger
    row: each sends the first word of the query tag it runs under, the op for the shadow's
    reads and `labels.sets_by_id` for the read by id of the hidden head's set, which sets
    its own tag, while the target's statement sends the whole tag with its step
    (`documents.head_reach`). The hidden head is owed under the Postgres authority, so the
    purge records are read too, and the set is read by id in Postgres, which sends no
    `log_comment` and is counted nowhere either."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    head, row = _STATES["owed"] if postgres else _CH_STATES["stored"]
    world["heads"][(SHADOW, URI)] = head
    if row is not None:
        world["rows"][(SHADOW, URI)] = row
    _, work, _ = await _counted(_served_documents)
    comments = world["comments"]
    assert [c for n, c in comments if n == NS] == [f"{TAG} label_heads"]
    shadow = [c for n, c in comments if n == SHADOW]
    # The first read, then the purge records under the Postgres authority, or the set by id.
    assert shadow == ([OP, OP] if postgres else [OP, "labels.sets_by_id"])
    assert world["sets_read"] == [[HIDDEN]]
    assert work == _target_work(postgres)


async def test_a_read_inside_private_work_sends_the_comment_that_work_chose() -> None:
    """Fails when a shadow's read nested in private work that names no op (a label scope's
    build apart from the request) turns `ch.op_named` on: its statements would carry the
    op where the work around them chose an empty `log_comment`."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        with ch.uncounted_in_request():
            assert ch.query_settings().get("log_comment") == OP
        with diagnostics.private_work(), ch.uncounted_in_request():
            assert ch.query_settings().get("log_comment", "") == ""


@pytest.mark.parametrize("label", [SHARED, HIDDEN], ids=["readable", "hidden"])
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_shadows_revision_heads_in_a_request_count_no_work(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool, label: int
) -> None:
    """Fails when `documents.revision_heads` of a shadow inside a request, read uncounted as
    every read of a shadow's heads by address in the store is, counts its statements on the
    request, builds its label scope inside the uncounted read, or judges a head by any
    scope but its target's: a scope is built only for a live head found, so its build
    there would fill the request's memo of scopes, and note what it lets in, only where
    the shadow holds a head. The scope of the target is taken before the read, outside
    private work, whatever the shadow holds; a head of a set it reads is served, and one
    of a set it does not answers as missing."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)

    async def read() -> Any:
        return await documents_repo.revision_heads(ORG, SHADOW, [URI])

    empty, empty_work, empty_timing = await _counted(read)
    empty_scopes = list(world["scopes"])
    world["scopes"].clear()
    row = _row(SHADOW, 2, label)
    world["heads"][(SHADOW, URI)] = pg_documents.Head(row, owed=False)
    world["rows"][(SHADOW, URI)] = row
    held, held_work, held_timing = await _counted(read)
    served = {URI: documents_repo.RevisionHead(2, 2, 4)} if label == SHARED else {}
    assert (empty, held) == ({}, served)
    assert held_work == empty_work == (0, 0, 0, 0)
    assert held_timing == empty_timing
    assert world["scopes"] == empty_scopes == [((NS,), False)]


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_worker_pass_counts_its_read_of_a_shadow(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a shadow's read outside any request is private: a worker pass reads for
    no caller whose labels could hide a row there (the ingestion worker's read of a
    labelled document), and its statements belong in the pass's counted work under its
    whole tag."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world["heads"][(SHADOW, URI)], world["rows"][(SHADOW, URI)] = _STATES["published"]

    async def read() -> Any:
        row = await documents_repo.get_one(ORG, SHADOW, URI)
        return None if row is None else (row.namespace, row.version)

    answer, work, _ = await _counted(read, request=False)
    assert answer == (SHADOW, 2)
    assert work == _target_work(postgres)
    assert world["comments"] == [(SHADOW, TAG)]


# A removal entry a document of the target carries, and a second address of the target
# that holds a document every scope below reads.
REMOVED, URI2 = "legal#0:r", "kb://notes.md"
# Scopes that leave rows of the target itself out: one of a reader who does not hold
# `REMOVED`, which reads the shadow's set too, and one whose removals could not be read.
_LEAVE_TARGET_ROWS_OUT = {
    "leaves a removal out": LabelScope(
        targets=(NS,),
        unheld={NS: (REMOVED,)},
        shadows={SHADOW: (SHARED,)},
        loaded={SHADOW: frozenset({SHARED})},
    ),
    "removals unread": LabelScope(targets=(NS,), summary_unread=True),
}
# Scopes that read every row of the target: the plain filter, and one that reads a set of
# the shadow, whose read runs uncounted.
_READ_EVERY_TARGET_ROW = {
    "plain": LabelScope(targets=(NS,)),
    "reads a shadow's set": LabelScope(
        targets=(NS,), shadows={SHADOW: (SHARED,)}, loaded={SHADOW: frozenset({SHARED})}
    ),
}


async def _document_at_uri() -> Any:
    row = await source_claims.served_document(ORG, NS, URI)
    return None if row is None else (row.namespace, row.version)


async def _heads_at_both() -> Any:
    heads = await source_claims.served_heads(ORG, NS, [URI, URI2])
    return {u: (h["namespace"], h["version"]) for u, h in heads.items()}


async def _sized_heads_at_both() -> Any:
    heads = await source_claims.served_heads(ORG, NS, [URI, URI2], deleted=False, sized=True)
    return {u: (h["namespace"], h["version"], h["content_bytes"]) for u, h in heads.items()}


async def _documents_at_both() -> Any:
    heads = await source_claims.served_documents(ORG, NS, [URI, URI2])
    return {u: (h["namespace"], h["version"]) for u, h in heads.items()}


class _AddressRead(NamedTuple):
    read: Callable[[], Awaitable[Any]]
    # The answer while the target's document at `URI` is hidden or absent, and while it is
    # served; `URI2` holds a document every scope below reads.
    hidden: Any
    served: Any


_BOTH = {URI: (NS, 1), URI2: (NS, 1)}
_BOTH_SIZED = {URI: (NS, 1, 4), URI2: (NS, 1, 4)}
# The readers of the target's heads at addresses, judged by the request's scope after the
# read: `served_document` at `URI`, the others at `URI` and `URI2`.
_ADDRESS_READERS: dict[str, _AddressRead] = {
    "served_document": _AddressRead(_document_at_uri, None, (NS, 1)),
    "served_heads": _AddressRead(_heads_at_both, {URI2: (NS, 1)}, _BOTH),
    "sized_served_heads": _AddressRead(_sized_heads_at_both, {URI2: (NS, 1, 4)}, _BOTH_SIZED),
    "served_documents": _AddressRead(_documents_at_both, {URI2: (NS, 1)}, _BOTH),
}


def _store(world: dict[str, Any], row: dict[str, Any]) -> None:
    """Store `row` in the target, published: its head and its ClickHouse row."""
    key = (row["namespace"], row["source_uri"])
    world["heads"][key] = pg_documents.Head(row, owed=False)
    world["rows"][key] = row


def _scope_is(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        return scope

    monkeypatch.setattr(label_scope, "scope", scope_of)


async def _figures(read: Callable[[], Awaitable[Any]]) -> tuple[Any, str, dict[str, str], bool]:
    """The answer of one read in its own HTTP request, its `Server-Timing`, the store
    figures of its ledger row (`out_ch_*`, `out_pg_*`) and whether it holds them back."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger, bag.store_parts_withheld


@pytest.mark.parametrize("scope", list(_LEAVE_TARGET_ROWS_OUT))
@pytest.mark.parametrize("reader", list(_ADDRESS_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_target_row_the_caller_cannot_read_tells_nothing_by_the_figures(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    reader: str,
    scope: str,
) -> None:
    """Fails when the target's read, which counts in the request, takes a document there
    that carries a removal the caller does not hold and the request keeps its store
    figures: the rows and bytes on its ledger row would tell that document from none at
    the address. The answer is the same either way, and so are `Server-Timing` and the
    ledger row, which carry no store figures whether or not the target holds one there."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _scope_is(monkeypatch, _LEAVE_TARGET_ROWS_OUT[scope])
    del world["heads"][(NS, URI)], world["rows"][(NS, URI)]
    _store(world, _row(NS, 1, uri=URI2))
    read = _ADDRESS_READERS[reader]
    missing = await _figures(read.read)
    _store(world, {**_row(NS, 2), "reach_removed": [REMOVED]})
    hidden = await _figures(read.read)
    assert hidden == missing
    assert missing == (read.hidden, "app;dur=5", {}, True)


@pytest.mark.parametrize("scope", list(_READ_EVERY_TARGET_ROW))
@pytest.mark.parametrize("reader", list(_ADDRESS_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_caller_who_reads_every_target_row_keeps_its_figures(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    reader: str,
    scope: str,
) -> None:
    """Fails when a caller whose scope leaves no row of the target out, here one who holds
    the removal the document carries, loses its store figures: every row the target's read
    counts is one it is served, and a shadow's read runs uncounted."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _scope_is(monkeypatch, _READ_EVERY_TARGET_ROW[scope])
    _store(world, {**_row(NS, 1), "reach_removed": [REMOVED]})
    _store(world, _row(NS, 1, uri=URI2))
    read = _ADDRESS_READERS[reader]
    answer, timing, ledger, withheld = await _figures(read.read)
    assert answer == read.served
    assert not withheld
    assert "ch;" in timing and ledger["out_ch_statements"] == "1"
    assert ("pg;" in timing) is postgres


@pytest.mark.parametrize(
    ("scope", "held"),
    [
        *((scope, True) for scope in _LEAVE_TARGET_ROWS_OUT.values()),
        *((scope, False) for scope in _READ_EVERY_TARGET_ROW.values()),
    ],
    ids=[*_LEAVE_TARGET_ROWS_OUT, *_READ_EVERY_TARGET_ROW],
)
def test_the_scope_of_the_target_alone_decides_the_hold(scope: LabelScope, held: bool) -> None:
    """`request_work.withhold_store_parts_under` holds the figures back exactly where the
    scope leaves rows of the target out, whatever it reads of the shadow."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        request_work.withhold_store_parts_under(scope, NS)
    assert work.store_parts_withheld is held
