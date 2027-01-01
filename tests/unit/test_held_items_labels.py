"""`knowledge.source.held` judges the document of a held item by the caller's label scope,
on a namespace source and on a mirrored one, under both storage authorities. A release
or a purge of an item whose document carries a removal the caller does not hold, or
whose removals could not be read, answers as an unknown id does, with or without its
confirm: the same 404, no decision, rewrite, delete or audit row, and the same
`Server-Timing` and ledger store figures, which the request holds back from before the
item's read, decided by the scope and the org (`documents.judged_scope`).
A list holds them back the same way, so a page that holds a hidden document's rows
counts as one that holds none. A caller the scope admits to the document releases its
item, and a deleted document's item stays purgeable while its tombstone is one the
caller reads.

The statements are the fakes': the held row's read, and the document reads beneath
`documents` (ClickHouse rows, and under the Postgres authority the committed heads),
each noted on the bound work as the store notes it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import ch, label_scope, pg, request_work
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_held import KnowledgeSourceHeldInput
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import held_items as store
from server.knowledge.store import pg_documents
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.held_items_world import HELD_AT, MIRROR, URI, World, row, source

# The document read beneath `admitted_heads`, before the world stands in for it.
REAL_HEAD_COLUMNS = documents_repo.head_columns
REMOVED = "legal#0:r"
TAG = "knowledge.source.held req-1"


def _scopes(home: str) -> dict[str, LabelScope]:
    """Scopes whose condition hides a document of `home` that carries `REMOVED`: one of a
    reader who does not hold it, and one whose removals could not be read."""
    return {
        "leaves a removal out": LabelScope(targets=(home,), unheld={home: (REMOVED,)}),
        "removals unread": LabelScope(targets=(home,), summary_unread=True),
    }


def _document(home: str, *, removed: bool, deleted: bool = False) -> dict[str, Any]:
    """The document at `URI` as `loom.documents` holds it: its live head, or a tombstone."""
    return {
        "org": "acme",
        "namespace": home,
        "source_uri": URI,
        "title": "Runbook",
        "tags": [],
        "version": 50,
        "revision": 2,
        "superseded_at": HELD_AT if deleted else None,
        "ingested_at": HELD_AT,
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [REMOVED] if removed else [],
    }


class _Documents:
    """`loom.documents` rows by (namespace, address): each statement is noted on the bound
    work with 100 bytes for each row it finds."""

    def __init__(self, rows: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.documents FINAL" in sql, sql
        found = [
            dict(self.rows[(params["ns"], u)])
            for u in params["uris"]
            if (params["ns"], u) in self.rows
        ]
        if "superseded_at IS NULL" in sql:
            found = [r for r in found if r["superseded_at"] is None]
        _noted(len(found))
        return found


def _noted(rows: int) -> None:
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )


class _Store:
    """What the world holds beside the held rows: its documents, and the scope taken."""

    def __init__(self, world: World, home: str) -> None:
        self.world, self.home = world, home
        self.documents: dict[tuple[str, str], dict[str, Any]] = {}
        self.scope = LabelScope(targets=(home,))

    def store(self, document: dict[str, Any], held: dict[str, Any] | None = None) -> None:
        self.documents[(document["namespace"], document["source_uri"])] = document
        if held is not None:
            self.world.rows[held["item_id"]] = held


@pytest.fixture(params=["namespace", "mirrored"])
def held(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> _Store:
    """A source whose held rows live in its namespace, or in its mirror, with no document
    and no held row yet; the documents are read through the store's own readers."""
    world = World().install(monkeypatch)
    home = "docs"
    if request.param == "mirrored":
        world.src, world.mirror, home = source(access=MIRRORED_ACCESS), MIRROR, MIRROR
        world.readable = {URI}

        async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
            return world.plan

        async def admitted(plan: Any, namespace: str, copies: list[tuple[str, str]]) -> Any:
            document = {"version": 50, "revision": 2, "ingested_at": HELD_AT, "tags": []}
            return [
                Admitted(
                    m,
                    {"namespace": m, "source_uri": u},
                    {**document, "namespace": m, "source_uri": u},
                )
                for m, u in copies
                if u in world.readable
            ]

        monkeypatch.setattr(app.source_access, "prepare", prepare)
        monkeypatch.setattr(app.source_documents, "admitted_copies", admitted)
    state = _Store(world, home)

    async def item(org: str, ns: str, name: str, item_id: str, **_: Any) -> Any:
        world.log.append(("item", (ns, name, item_id)))
        found = world.rows.get(item_id)
        _noted(1 if found else 0)
        return dict(found) if found else None

    async def listed(org: str, ns: str, name: str, after: Any, *, limit: int, **_: Any) -> Any:
        world.log.append(("listed", (ns, after, limit)))
        rows = [r for r in world.rows.values() if r["source_name"] == name]
        _noted(len(rows))
        return rows

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        request_work.note_pg_statement(1.0)
        found = {u: state.documents.get((namespace, u)) for u in uris}
        return {u: pg_documents.Head(r, owed=False) for u, r in found.items() if r is not None}

    async def hidden(org: str, ns: str, uri: str, **_: Any) -> bool:
        return False

    async def served(org: str, ns: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [home]
        return state.scope

    monkeypatch.setattr(store, "item", item)
    monkeypatch.setattr(store, "listed", listed)
    monkeypatch.setattr(documents_repo, "head_columns", REAL_HEAD_COLUMNS)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: _Documents(state.documents))
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(app.copy_freshness, "hidden", hidden)
    monkeypatch.setattr(app.copy_freshness, "served", served)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    return state


def call(**over: Any) -> Any:
    body = {"org": "acme", "namespace": "docs", "name": "wiki", **over}
    return app.handle_knowledge_source_held(KnowledgeSourceHeldInput(**body))


async def _answered(
    state: _Store, run: Callable[[], Awaitable[Any]]
) -> tuple[Any, str, dict[str, str], bool, list[str]]:
    """One call in its own HTTP request: its answer (or its error's detail), its
    `Server-Timing`, the store figures of its ledger row (`out_ch_*`, `out_pg_*`), whether
    it held them back, and what it sent to the world's stores, in order."""
    state.world.log.clear()
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        try:
            answer: Any = (await run()).model_dump(mode="json")
        except LoomServerError as e:
            answer = (type(e).__name__, e.to_detail())
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    sent = [kind for kind, _ in state.world.log]
    return answer, timing, ledger, bag.store_parts_withheld, sent


def _unknown(item_id: str) -> tuple[str, dict[str, str]]:
    """The answer of an unknown id, as `_answered` records it."""
    message = f"No held item {item_id} in source 'wiki'."
    return "NotFoundError", {"code": "RESOURCE_NOT_FOUND", "message": message}


def _org_labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    async def check(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", check)


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "unconfirmed"])
@pytest.mark.parametrize("action", ["release", "purge"])
@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_an_item_of_a_document_the_callers_labels_hide_answers_as_an_unknown_id(
    held: _Store,
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    scope: str,
    action: str,
    confirmed: bool,
) -> None:
    """Fails when a release or a purge admits the item of a document its caller's labels
    hide: it then stores a decision, rewrites, deletes and audits, or answers
    `CONFIRM_REQUIRED` naming the document's address, where an unknown id answers 404.
    The answer, what the call sends to the stores, `Server-Timing` and the ledger row's
    store figures are those of a source that holds no such item."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    held.scope = _scopes(held.home)[scope]
    item = row(1, namespace=held.home)
    body = {"action": action, "item_id": item["item_id"]}
    if confirmed:
        body["confirm"] = item["item_id"]
    missing = await _answered(held, lambda: call(**body))
    held.store(_document(held.home, removed=True), item)
    assert await _answered(held, lambda: call(**body)) == missing
    answer, timing, ledger, withheld, sent = missing
    assert answer == _unknown(item["item_id"])
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)
    assert "item" in sent and not {"insert", "upsert", "audit", "holds", "removal"} & set(sent)


@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_list_holds_its_figures_back_where_a_hidden_document_can_count(
    held: _Store, monkeypatch: pytest.MonkeyPatch, postgres: bool, scope: str
) -> None:
    """Fails when a list keeps its store figures under a scope that hides a document: the
    rows its page of held rows reads, and the heads it reads for them, would tell a page
    that holds a hidden document's rows from one that holds none."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    held.scope = _scopes(held.home)[scope]
    missing = await _answered(held, call)
    held.store(_document(held.home, removed=True), row(1, namespace=held.home))
    assert await _answered(held, call) == missing
    answer, timing, ledger, withheld, _ = missing
    assert (answer["items"], answer["next_cursor"]) == ([], "")
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_caller_the_scope_admits_releases_and_holds_its_figures_back(
    held: _Store, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A scope whose condition reads a label column, here a shadow's set, and leaves no
    row of the source's namespace out: the item is released, and the figures are held
    back, decided by the scope before the item is read."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    shadow = held.home + "~derived"
    held.scope = LabelScope(
        targets=(held.home,), shadows={shadow: (8,)}, loaded={shadow: frozenset({8})}
    )
    item = row(1, namespace=held.home)
    held.store(_document(held.home, removed=True), item)
    answer, timing, ledger, withheld, sent = await _answered(
        held, lambda: call(action="release", item_id=item["item_id"], confirm=item["item_id"])
    )
    assert answer["state"] == "released" and "insert" in sent and "audit" in sent
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_plain_filter_keeps_its_figures_only_where_no_labelled_row_may_be(
    held: _Store, monkeypatch: pytest.MonkeyPatch, possible: bool
) -> None:
    """Under the plain filter every reader of the namespace reads the document, and the
    release goes through; the figures are held back in an org that may hold a labelled
    row and kept in one that holds none."""
    _org_labels(monkeypatch, possible)
    item = row(1, namespace=held.home)
    held.store(_document(held.home, removed=False), item)
    answer, timing, ledger, withheld, _ = await _answered(
        held, lambda: call(action="release", item_id=item["item_id"], confirm=item["item_id"])
    )
    assert answer["state"] == "released" and withheld is possible
    assert ("ch;" in timing) is not possible
    assert bool(ledger) is not possible


@pytest.mark.parametrize("removed", [True, False], ids=["hidden tombstone", "read tombstone"])
async def test_a_deleted_documents_item_is_judged_by_its_tombstone(
    held: _Store, removed: bool
) -> None:
    """A deleted document's held value stays purgeable, its sealed copy emptied, while the
    caller reads the tombstone; one whose tombstone carries a removal the caller does not
    hold answers as an unknown id."""
    held.scope = _scopes(held.home)["leaves a removal out"]
    item = row(1, namespace=held.home)
    held.store(_document(held.home, removed=removed, deleted=True), item)
    answer, *_, sent = await _answered(
        held, lambda: call(action="purge", item_id=item["item_id"], confirm=item["item_id"])
    )
    if removed:
        assert answer == _unknown(item["item_id"]) and "insert" not in sent
    else:
        assert isinstance(answer, dict) and answer["state"] == "purged" and "insert" in sent


@pytest.mark.parametrize("held", ["namespace"], indirect=True)
@pytest.mark.parametrize("action", ["release", "purge"])
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_an_item_of_a_document_a_labelled_write_moved_out_of_reach_answers_as_an_unknown_id(
    held: _Store, monkeypatch: pytest.MonkeyPatch, postgres: bool, action: str
) -> None:
    """Fails when the item of a document a labelled write moved into the derived shadow,
    under a set the caller does not read, is judged by the tombstone the move left under
    the namespace, which carries no label: the release or purge then goes through, where
    an unknown id answers 404. The live row in the shadow outranks the tombstone
    (`documents.label_hidden` with `deleted_heads`), so the answer, what the call sends
    and the store figures are those of a source that holds no such item. A shared
    document deleted beside another person's kept version stays purgeable."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _org_labels(monkeypatch, True)
    shadow = held.home + "~derived"
    held.scope = LabelScope(
        targets=(held.home,), shadows={shadow: (3,)}, loaded={shadow: frozenset({3})}
    )
    item = row(1, namespace=held.home)
    body = {"action": action, "item_id": item["item_id"], "confirm": item["item_id"]}
    missing = await _answered(held, lambda: call(**body))
    held.store(_document(held.home, removed=False, deleted=True), item)
    moved = {
        **_document(held.home, removed=False),
        "namespace": shadow,
        "version": 60,
        "label_set_id": 7,
        "input_namespaces": ["elsewhere"],
    }
    held.store(moved)
    assert await _answered(held, lambda: call(**body)) == missing
    assert missing[0] == _unknown(item["item_id"])
    held.store({**moved, "input_namespaces": [label_scope.kept_entry("someone")]})
    answer, *_, sent = await _answered(held, lambda: call(**body))
    assert isinstance(answer, dict) and "insert" in sent
