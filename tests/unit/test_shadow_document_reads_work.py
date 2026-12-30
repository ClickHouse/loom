"""A read of a document address under a target and its derived shadow, judged by the
request's label scope after the read (`source_claims.served_document`, `served_heads`,
`served_documents`, `documents.label_split`), counts the same work on the request
whether the shadow holds a row the scope hides at the address or holds nothing there:
the same ClickHouse and Postgres statements, rows and bytes, and so the same `ch` and
`pg` parts of `Server-Timing`. A row there is read under every label, and under the
Postgres authority a head found there that is owed, unbacked or headless takes more
statements (`documents._newest`), so inside a request the shadow's read is private work
whose statements still name the op in `log_comment` (`ch.apart_from_request`); a worker
pass, which reads for no caller, counts it. The statements are those the fakes below
note, one for each read the store sends, each with the `log_comment` the client would
send (`ch.query_settings`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import ch, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import source_claims
from server.knowledge.store import document_removals, document_text, pg_documents
from server.knowledge.store import documents as documents_repo
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "kb://plan.md"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 8, 7  # the shadow's set the scope reads, and one it does not
AT = datetime(2030, 1, 1)
# The query tag of the request or the pass, and the op its first word names.
TAG, OP = "knowledge.get req-1", "knowledge.get"


def _row(namespace: str, version: int, label: int = 0) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": URI,
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Plan",
        "content": "text",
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
        _sent(self.comments, params["ns"], len(found))
        return found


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

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        state["sets_read"].append(sorted(ids))
        _sent(state["comments"], shadow, 1)
        return {i: ("hr#0",) for i in ids}

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        return scope

    monkeypatch.setattr(
        documents_repo, "_default_client", lambda: _CH(state["rows"], state["comments"])
    )
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(document_text, "text_at", text_at)
    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    return state


async def _served_document() -> Any:
    row = await source_claims.served_document(ORG, NS, URI)
    return None if row is None else (row.namespace, row.version)


async def _served_heads() -> Any:
    heads = await source_claims.served_heads(ORG, NS, [URI])
    return {u: (h["namespace"], h["version"]) for u, h in heads.items()}


async def _served_documents() -> Any:
    heads = await source_claims.served_documents(ORG, NS, [URI])
    return {u: (h["namespace"], h["version"]) for u, h in heads.items()}


async def _label_split() -> Any:
    kept, hidden = await documents_repo.label_split(ORG, NS, [URI], own_write=True)
    return {u: [(r["namespace"], r["version"]) for r in rows] for u, rows in kept.items()}, hidden


_READERS: dict[str, Callable[[], Awaitable[Any]]] = {
    "served_document": _served_document,
    "served_heads": _served_heads,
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
async def test_a_shadow_reads_statements_name_the_op_alone(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a statement of the shadow's private read reaches `system.query_log` with
    no `log_comment`, where an operator groups statements by op (`ch.op_named`), or with
    the request id, which would join it to the request's ledger row: each names the op
    alone, the read by id of the hidden head's set included, and the target's statement
    the whole tag with its step (`documents.head_reach`). The hidden head is owed under
    the Postgres authority, so the purge records are read too."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    head, row = _STATES["owed"] if postgres else _CH_STATES["stored"]
    world["heads"][(SHADOW, URI)] = head
    if row is not None:
        world["rows"][(SHADOW, URI)] = row
    await _counted(_served_documents)
    comments = world["comments"]
    assert [c for n, c in comments if n == NS] == [f"{TAG} label_heads"]
    shadow = [c for n, c in comments if n == SHADOW]
    # Its first read, the purge records under the Postgres authority, and the set by id.
    assert shadow == [OP] * (3 if postgres else 2)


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
