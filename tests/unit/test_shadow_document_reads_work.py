"""A read of a document address under a target and its derived shadow, judged by the
request's label scope after the read (`source_claims.served_document`, `served_heads`,
`served_documents`, `documents.label_split`), counts the same work on the request
whether the shadow holds a row the scope hides at the address or holds nothing there:
the same ClickHouse and Postgres statements, rows and bytes, and so the same
`Server-Timing`. A row there is read under every label, and under the Postgres authority
a head found there that is owed, unbacked or headless takes more statements
(`documents._newest`), so the shadow's read is private work. The statements are those
the fakes below note, one for each read the store sends."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import source_claims
from server.knowledge.store import document_removals, document_text, pg_documents
from server.knowledge.store import documents as documents_repo
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "kb://plan.md"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 8, 7  # the shadow's set the scope reads, and one it does not
AT = datetime(2030, 1, 1)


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


class _CH:
    """`loom.documents` rows by (namespace, address); each statement notes one summary,
    100 bytes for each row it finds."""

    def __init__(self, rows: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.documents FINAL" in sql, sql
        found = [
            dict(self.rows[(params["ns"], u)])
            for u in params["uris"]
            if (params["ns"], u) in self.rows
        ]
        request_work.note_ch_summary(
            {"read_rows": len(found), "read_bytes": 100 * len(found), "elapsed_ns": 1_000_000}
        )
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
        request_work.note_ch_summary({"read_rows": 0, "read_bytes": 0, "elapsed_ns": 1_000_000})
        return []

    async def text_at(
        org: str, namespace: str, at: Any, *, columns: Any = (), ch: Any = None
    ) -> dict[str, dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        return {u: {c: "text" for c in columns} for u in at}

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        state["sets_read"].append(sorted(ids))
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1_000_000})
        return {i: ("hr#0",) for i in ids}

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        return scope

    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH(state["rows"]))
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


async def _counted(read: Callable[[], Awaitable[Any]]) -> tuple[Any, tuple[int, ...], str]:
    """The answer, the counted work and the `Server-Timing` of one read in its own request."""
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements)
    return answer, work, timing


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
    read. The answer is the target's document either way."""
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
