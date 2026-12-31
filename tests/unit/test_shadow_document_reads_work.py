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
carries, and `loom.documents` sorts by namespace name, so a granule at the edge of the
target's rows can hold rows of a derived shadow sorted beside it. So a request whose `source_claims.served_document`,
`served_heads` (sized or not) or `served_documents` reads under a scope whose condition
reads a label column (a removal entry its caller does not hold, removals it could not
read, a set of the shadow), or under the plain filter in an org that may hold a labelled
row, holds its store figures back (`request_work.withhold_store_parts_under`), decided by
the scope and the org before the read. The answer, `Server-Timing` and the ledger row's
`out_ch_*` and `out_pg_*` columns are then the same whether the target holds a row the
caller cannot read at an address or nothing there. A caller under the plain filter in an
org with no labelled row keeps them.

Under the Postgres authority the target's read counts its read of heads and its first
ClickHouse statement alone: every statement past them confirms a head or a row in its
state (`documents._confirm`, and the read again of `document_heads`), so inside a
request it is private work naming the op, whatever head it confirms. The reads of the
target that `knowledge.upsert`, `knowledge.delete` and `knowledge.get` send at their
address then count the same statements over a head their caller is not served, owed,
purged, unbacked or headless, as over an empty address; a worker pass counts them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime
from typing import Any, NamedTuple

import pytest

from server.core import ch, diagnostics, label_scope, naming, pg, request_work
from server.core.hashing import sha256_text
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


DOC_ID = "11111111-1111-1111-1111-111111111111"


def _row(namespace: str, version: int, label: int = 0, uri: str = URI) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": uri,
        "doc_id": DOC_ID,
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
        "content_sha256": "a" * 64,
        "user_id": "-",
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
        if "content_sha256, user_id" in sql:  # a head read without its title (`document_heads`)
            for row in found:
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
        # (namespace, address hash) of each `purged` privacy removal record.
        "purged": set(),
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
        found = [(o, n, a, DOC_ID, 0, AT) for o, n, a in addresses if (n, a) in state["purged"]]
        _sent(state["comments"], addresses[0][1], len(found))
        return found

    async def purged_heads(
        org: str, namespace: str, records: Any
    ) -> dict[str, tuple[int, bool, bool]]:
        """Every head a record names is the purged document's (`named`)."""
        request_work.note_pg_statement(1.0)
        found = {u: h for u, *_ in records if (h := state["heads"].get((namespace, u)))}
        return {u: (int(h.row["version"]), True, False) for u, h in found.items()}

    async def head_hashes(org: str, namespace: str, held: Any) -> dict[str, pg_documents.HeadHash]:
        request_work.note_pg_statement(1.0)
        found = {u: h for u in held if (h := state["heads"].get((namespace, u))) is not None}
        return {
            u: pg_documents.HeadHash(
                int(h.row["version"]),
                h.row["superseded_at"] is not None,
                str(h.row["content_sha256"]),
                str(h.row["user_id"]),
                int(h.row["revision"]),
                tuple(h.row["reach_removed"]),
            )
            for u, h in found.items()
        }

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
    monkeypatch.setattr(pg_documents, "head_hashes", head_hashes)
    monkeypatch.setattr(pg_documents, "purged_heads", purged_heads)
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
# Scopes whose condition reads a label column: one of a reader who does not hold
# `REMOVED`, which reads the shadow's set too, one whose removals could not be read, and one
# that reads every row of the target and a set of the shadow.
_READ_LABELS = {
    "leaves a removal out": LabelScope(
        targets=(NS,),
        unheld={NS: (REMOVED,)},
        shadows={SHADOW: (SHARED,)},
        loaded={SHADOW: frozenset({SHARED})},
    ),
    "removals unread": LabelScope(targets=(NS,), summary_unread=True),
    "reads a shadow's set": LabelScope(
        targets=(NS,), shadows={SHADOW: (SHARED,)}, loaded={SHADOW: frozenset({SHARED})}
    ),
}
PLAIN = LabelScope(targets=(NS,))
# A row at `URI` each of those scopes hides: a target's row that carries `REMOVED`, or a
# shadow's row of the set the scope does not read.
_HIDDEN_AT_URI = {
    "leaves a removal out": {**_row(NS, 2), "reach_removed": [REMOVED]},
    "removals unread": {**_row(NS, 2), "reach_removed": [REMOVED]},
    "reads a shadow's set": _row(SHADOW, 2, HIDDEN),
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
    """Store `row` under its namespace, published: its head and its ClickHouse row."""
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


def _org_labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> list[str]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    async def check(org: str) -> bool:
        asked.append(org)
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", check)
    return asked


@pytest.mark.parametrize("scope", list(_READ_LABELS))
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
    that carries a removal the caller does not hold, or shares a granule with a shadow's
    row of a set it does not read, and the request keeps its store figures: the rows and
    bytes on its ledger row would tell that row from none at the address. The answer is
    the same either way, and so are `Server-Timing` and the ledger row, which carry no
    store figures whether or not such a row is there."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _scope_is(monkeypatch, _READ_LABELS[scope])
    del world["heads"][(NS, URI)], world["rows"][(NS, URI)]
    _store(world, _row(NS, 1, uri=URI2))
    read = _ADDRESS_READERS[reader]
    missing = await _figures(read.read)
    _store(world, _HIDDEN_AT_URI[scope])
    assert await _figures(read.read) == missing
    assert missing == (read.hidden, "app;dur=5", {}, True)


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("reader", list(_ADDRESS_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_the_plain_filter_keeps_its_figures_only_where_no_labelled_row_may_be(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    reader: str,
    possible: bool,
) -> None:
    """Fails when a caller under the plain filter, which reads every row of the target and
    no shadow, keeps its store figures in an org that may hold a labelled row, or loses
    them in one that holds none. Its read names the target alone, but once the parts
    merge, a granule at the edge of the target's rows can hold rows of a derived shadow
    sorted beside it, and the read takes their bytes whatever address it asks. In an org
    with no label set and no removal entry no shadow holds a row. The answer is the
    document either way."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _scope_is(monkeypatch, PLAIN)
    asked = _org_labels(monkeypatch, possible)
    _store(world, _row(NS, 1, uri=URI2))
    read = _ADDRESS_READERS[reader]
    answer, timing, ledger, withheld = await _figures(read.read)
    assert answer == read.served
    assert withheld is possible and set(asked) == {ORG}
    if possible:
        assert (timing, ledger) == ("app;dur=5", {})
    else:
        assert "ch;" in timing and ledger["out_ch_statements"] == "1"
        assert ("pg;" in timing) is postgres


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("scope", [*_READ_LABELS, "plain"])
async def test_the_scope_and_the_org_decide_the_hold(
    monkeypatch: pytest.MonkeyPatch, scope: str, possible: bool
) -> None:
    """`request_work.withhold_store_parts_under` holds the figures back under a scope whose
    condition reads a label column, whatever the org, and under the plain filter exactly
    where the org may hold a labelled row; it asks the org only for the plain filter."""
    asked = _org_labels(monkeypatch, possible)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await request_work.withhold_store_parts_under(ORG, _READ_LABELS.get(scope, PLAIN))
    plain = scope == "plain"
    assert work.store_parts_withheld is (possible or not plain)
    assert asked == ([ORG] if plain else [])


# How the target holds a document its caller is not served at the address under the
# Postgres authority, `_HIDDEN_AT_URI`'s row of a removal the scope leaves out: its head
# and its ClickHouse row, and whether a `purged` privacy removal record names the address.
_TARGET_HIDDEN = {**_row(NS, 2), "reach_removed": [REMOVED]}
_TARGET_STATES = {
    "published": (pg_documents.Head(_TARGET_HIDDEN, owed=False), _TARGET_HIDDEN, False),
    "owed": (pg_documents.Head(_TARGET_HIDDEN, owed=True), None, False),
    "owed and purged": (pg_documents.Head(_TARGET_HIDDEN, owed=True), None, True),
    "unbacked": (pg_documents.Head(_TARGET_HIDDEN, owed=False), None, False),
    "headless": (None, _TARGET_HIDDEN, False),
}


async def _pair() -> Any:
    """The pair `knowledge.upsert` reads before its claim and `knowledge.delete` under it
    (`source_claims.document_pair`): the document the caller is served, None for none."""
    pair = await source_claims.document_pair(ORG, NS, URI)
    return None if pair.served is None else (pair.served.namespace, pair.served.version)


async def _write_prior() -> None:
    """A text write's read of the head it writes over (`writes.prepare_text`)."""
    await documents_repo.get_one(ORG, NS, URI, include_superseded=True)


async def _delete_head() -> None:
    """`knowledge.delete`'s read of the head it deletes (`writes._delete`)."""
    await documents_repo.get_one(ORG, NS, URI, include_superseded=True, own_write=True)


async def _claim_heads() -> None:
    """The versions a write reads under its claim (`source_claims.heads_under_claim`), and a
    delete's check for a head above the row it read (`writes.unpublished_head`)."""
    await documents_repo.document_heads(ORG, NS, [URI], deleted=True, own_write=True)


UPSERT, DELETE, GET = "knowledge.upsert", "knowledge.delete", "knowledge.get"
# Each read of the target an op sends at its address: the op, the read, whether it reads
# the derived shadow beside the target, and how it reads the target: rows as an own write
# (`row`), rows as no own write (`prior`), or heads alone as an own write (`heads`).
_OP_READS: dict[str, tuple[str, Callable[[], Awaitable[Any]], bool, str]] = {
    "upsert pair": (UPSERT, _pair, True, "row"),
    "upsert prior": (UPSERT, _write_prior, False, "prior"),
    "upsert claim heads": (UPSERT, _claim_heads, False, "heads"),
    "delete pair": (DELETE, _pair, True, "row"),
    "delete head": (DELETE, _delete_head, False, "row"),
    "delete head check": (DELETE, _claim_heads, False, "heads"),
    "get document": (GET, _document_at_uri, True, "row"),  # `source_claims.served_document`
}
# The confirm reads each kind of read sends over each state of the target's head, as
# (ClickHouse, Postgres) statements: the purge records and a read at sequential
# consistency, and the purge record's heads and the text. A read of rows confirms an owed
# head by the records and its text, a purged one by the records, their heads and a read
# at sequential consistency, and an unbacked one by that read; an own write also reads a
# headless row again. A read of heads alone reads a headless one again, and no other.
_CONFIRMS: dict[str, dict[str, tuple[int, int]]] = {
    "row": {"owed": (1, 1), "owed and purged": (2, 1), "unbacked": (1, 0), "headless": (1, 0)},
    "prior": {"owed": (1, 1), "owed and purged": (2, 1), "unbacked": (1, 0)},
    "heads": {"headless": (1, 0)},
}


async def _statements(
    world: dict[str, Any], op: str, read: Callable[[], Awaitable[Any]], *, request: bool = True
) -> tuple[Any, tuple[int, int], list[str], list[str]]:
    """One read in its own HTTP request under `op`'s query tag, or with `request` False in
    a worker pass's own work: its answer, the ClickHouse and Postgres statements its work
    counted, and the `log_comment` of each ClickHouse statement it sent that names the
    request (the whole tag) and of each that does not. `world["pg_sent"]` counts every
    Postgres statement sent, counted or not, where `_pg_sent` installed its count."""
    tag = f"{op} req-1"
    world["comments"].clear()
    world["pg_sent"] = 0
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(tag),
    ):
        answer = await read()
    sent = [c for _, c in world["comments"]]
    named = [c for c in sent if c == tag]
    apart = [c for c in sent if c != tag]
    return answer, (bag.ch_statements, bag.pg_statements), named, apart


def _pg_sent(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Count in `world["pg_sent"]` each Postgres statement the fakes send, in private work
    too, where the bound work notes none."""
    note = request_work.note_pg_statement

    def counted(*a: Any, **k: Any) -> Any:
        world["pg_sent"] += 1
        return note(*a, **k)

    monkeypatch.setattr(request_work, "note_pg_statement", counted)


def _target_holds(world: dict[str, Any], state: str) -> None:
    head, row, purged = _TARGET_STATES[state]
    if head is not None:
        world["heads"][(NS, URI)] = head
    if row is not None:
        world["rows"][(NS, URI)] = row
    if purged:
        world["purged"].add((NS, sha256_text(URI)))


@pytest.mark.parametrize("state", list(_TARGET_STATES))
@pytest.mark.parametrize("reader", list(_OP_READS))
async def test_an_ops_target_read_counts_the_same_statements_over_a_hidden_head(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reader: str, state: str
) -> None:
    """Fails when a read of the target that `knowledge.upsert`, `knowledge.delete` or
    `knowledge.get` sends at its address counts, under the Postgres authority, the
    statements that confirm a head or a row in its state (`documents._newest`,
    `document_heads`): the purge records and the text of a head still owed, the read at
    sequential consistency of a head ClickHouse does not hold at its version, of one a
    purge record names, or of a row no head answers for. The read takes the head under
    every label and its caller judges it after, so those statements would tell a head the
    caller is not served from an empty address, in the request's counted work and in the
    statements `system.query_log` holds under its request id and call tag, which
    `cost.summary`'s compute joins. Each is still sent, as private work naming the op alone
    (`_CONFIRMS`), and the case fails when one is not; the request counts the head read and
    ClickHouse's first statement, as at an empty address."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _scope_is(monkeypatch, _READ_LABELS["leaves a removal out"])
    _org_labels(monkeypatch, True)
    _pg_sent(world, monkeypatch)
    del world["heads"][(NS, URI)], world["rows"][(NS, URI)]
    op, read, both_names, kind = _OP_READS[reader]
    empty, empty_work, empty_named, empty_apart = await _statements(world, op, read)
    empty_pg = world["pg_sent"]
    _target_holds(world, state)
    hidden, hidden_work, hidden_named, hidden_apart = await _statements(world, op, read)
    if both_names:  # the caller is served neither document
        assert hidden == empty is None
    assert (hidden_work, hidden_named) == (empty_work, empty_named)
    assert empty_work == (1, 1) and empty_named == [f"{op} req-1"]
    # The shadow's read, and every confirm read, names the op alone: the confirm reads
    # are still sent, apart from the request.
    confirm_ch, confirm_pg = _CONFIRMS[kind].get(state, (0, 0))
    assert empty_apart == ([op] if both_names else [])
    assert hidden_apart == empty_apart + [op] * confirm_ch
    assert world["pg_sent"] == empty_pg + confirm_pg
    assert empty_pg == (2 if both_names else 1)  # the heads read of each name read


# What a worker pass's read of the head a delete reads counts over each state of the
# target's head: ClickHouse statements (the first read, the purge records, a read at
# sequential consistency) and Postgres ones (the heads, the purge record's heads, the text).
_PASS_WORK = {
    "owed": (2, 2),
    "owed and purged": (3, 2),
    "unbacked": (2, 1),
    "headless": (2, 1),
}


@pytest.mark.parametrize("state", list(_PASS_WORK))
async def test_a_worker_pass_counts_its_confirm_reads_of_a_target(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when a target read outside any request sends its confirm reads as private
    work: a worker pass reads for no caller, and every statement it sends, ClickHouse and
    Postgres, belongs in its counted work, each ClickHouse one under its whole tag."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    del world["heads"][(NS, URI)], world["rows"][(NS, URI)]
    _target_holds(world, state)
    _, work, named, apart = await _statements(world, DELETE, _delete_head, request=False)
    assert apart == []
    assert work == _PASS_WORK[state] and work[0] == len(named)
