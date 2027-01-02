"""The stale list's stale_since page at an address whose document a labelled write moved
into the derived shadow. The write leaves a tombstone under the namespace that carries no
label, and until the delete's effects close the open marks the document held there (a
failed wave leaves that to the reconcile worker) those marks are still open. For a caller
who does not read the moved row's set, the page, its rows and its cursor are those of a
namespace whose address never held a document, with or without deleted documents and a
document filter; a reader of the set is served the moved document and no tombstone beside
it, as the list by time serves them (`documents._judged_sql`). A document deleted with no
labelled write is paged as before, and under the plain filter a marked address with no
document row keeps its place. The statements run on clickhouse-local against the real
tables, under a loader that answers as the real one does, in an org that may hold a
labelled row."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import list_living
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.store import document_marks
from server.knowledge.store import documents as documents_repo
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    FieldBoundCH,
    KeptCH,
    ddl,
    ddl_less_vector_codec,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
MOVED, OTHER = 7, 9  # the moved row's label set, and another set of the shadow

# A reader of no set of the shadow (the plain filter), a reader of another set only, and
# a reader of the moved row's set.
NO_SET = LabelScope(targets=(NS,))
OTHER_SET = LabelScope(targets=(NS,), shadows={SHADOW: (OTHER,)})
READER = LabelScope(targets=(NS,), shadows={SHADOW: (MOVED,)})


def _row(namespace: str, uri: str, version: int, *, label: int = 0, deleted: bool = False) -> str:
    gone = "toDateTime('2026-05-17 12:00:00', 'UTC')" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, superseded_at, ingested_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', 'text', {version}, 'h-{uri}', {label},"
        f" {gone}, toDateTime('2026-05-16 12:00:00', 'UTC'))"
    )


def _mark(n: int, namespace: str, uri: str, label: int = 0) -> list[str]:
    """An open mark on the document with its open episode, which carries the label of the
    document version it describes; every mark alarms at one time, so the page is in
    address order."""
    mark_id = f"00000000-0000-4000-8000-0000000000{n:02d}"
    at = "toDateTime64('2026-03-01 09:00:00', 3)"
    return [
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 's', 'code', '{mark_id}', ['Guide', 's'], ['r1'],"
        f" 'changed', 0, 0, {at}, {at}, {at}, 1)",
        "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, open, worst_state, opened_at, changed_at, version, label_set_id) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 's', 'code', '{mark_id}', 1, 'changed', {at},"
        f" {at}, 1, {label})",
    ]


# A document of the namespace that sorts after the moved address, with an open mark.
STAYS = [_row(NS, "z.md", 1), *_mark(3, NS, "z.md")]
# m.md: written under the namespace, then moved into the shadow under set 7 by a labelled
# write, whose tombstone under the namespace carries no label. Its open mark there is still
# open; the moved document holds one of its own in the shadow.
MOVED_ROWS = [
    _row(NS, "m.md", 1),
    _row(NS, "m.md", 2, deleted=True),
    _row(SHADOW, "m.md", 3, label=MOVED),
    *_mark(1, NS, "m.md"),
    *_mark(2, SHADOW, "m.md", MOVED),
]


async def _world(path: Path, *rows: str, client: type[KeptCH] = KeptCH) -> KeptCH:
    """A database of its own under `path` holding `rows`, read through `client`."""
    ch = client(
        path,
        *(ddl(t) for t in ("documents", "chunk_supersessions")),
        ddl_less_vector_codec("chunks"),
        *(ddl(t) for t in ("document_open_marks", "document_marks")),
    )
    for row in rows:
        await ch.execute(row)
    return ch


@pytest.fixture(autouse=True)
def org_may_hold_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    async def labels_possible(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)


def _scope_is(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == (NS,)
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


Answer = tuple[list[tuple[str, str, bool]], bool]


async def _stale_since(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    *,
    limit: int,
    include_superseded: bool,
    filtered: bool,
    addressed: bool = False,
) -> Answer:
    """A stale_since page as `knowledge.list` reads it (`document_reads._ordinary_rows`):
    its addresses and the key its cursor continues after (`list_living.stale_since_page`),
    then its rows at those addresses in page order. Each row's address and whether it is
    deleted, and whether a cursor follows. `filtered` sets a document filter and
    `addressed` an address filter (`uri_prefix` and `uri_contains`), each keeping every
    document here."""
    monkeypatch.setattr(document_marks, "_default_client", lambda: ch)
    input = KnowledgeListInput(
        org=ORG,
        namespace=NS,
        stale=True,
        order="stale_since",
        limit=limit,
        include_superseded=include_superseded,
        tags_none=["draft"] if filtered else [],
        uri_prefix=["m", "z"] if addressed else [],
        uri_contains=".md" if addressed else "",
    )
    selection = list_living.Selection(stale=True)
    addresses, last = await list_living.stale_since_page(
        input, [NS], selection, after=None, withheld=Withheld()
    )
    at = await documents_repo.list_rows_at(
        ORG, addresses, include_superseded=include_superseded, ch=ch
    )
    rows = list_living.in_order(at, addresses)
    served = [(r["namespace"], r["source_uri"], r["superseded_at"] is not None) for r in rows]
    return served, last is not None


@needs_clickhouse
@pytest.mark.parametrize(
    "filters",
    [(False, False), (True, False), (True, True)],
    ids=["no filter", "document filter", "document and address filter"],
)
@pytest.mark.parametrize("deleted", [False, True], ids=["live only", "include_superseded"])
@pytest.mark.parametrize("scope", [NO_SET, OTHER_SET], ids=["no set", "another set"])
async def test_a_moved_address_pages_as_one_that_never_held_a_document(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    deleted: bool,
    filters: tuple[bool, bool],
) -> None:
    """A caller who does not read set 7: fails when the page, a page of one or its rows
    differ between the world where a labelled write moved m.md into the shadow, leaving
    its open mark under the namespace, and the world where m.md never held a document:
    the tombstone listed as a deleted document, or its address taking a place on the
    page, so a short page with a cursor follows where the other world serves z.md. The
    address filter also bounds the document filter's judgement, which still finds the
    moved row."""
    _scope_is(monkeypatch, scope)
    moved = await _world(tmp_path_factory.mktemp("moved"), *STAYS, *MOVED_ROWS)
    empty = await _world(tmp_path_factory.mktemp("empty"), *STAYS)
    filtered, addressed = filters
    kw: dict[str, Any] = {
        "include_superseded": deleted,
        "filtered": filtered,
        "addressed": addressed,
    }
    assert await _stale_since(empty, monkeypatch, limit=1, **kw) == ([(NS, "z.md", False)], False)
    for limit in (1, 10):
        assert await _stale_since(moved, monkeypatch, limit=limit, **kw) == await _stale_since(
            empty, monkeypatch, limit=limit, **kw
        )


def _moved_row_waits(monkeypatch: pytest.MonkeyPatch, owed: Sequence[str] = ("m.md",)) -> list[str]:
    """Under the Postgres authority, the shadow's heads at `owed` wait on their publication
    to ClickHouse: the owed heads list them, and the committed heads there are the
    tombstone under the namespace and the moved row, of set 7 and live, under the shadow.
    Answers the addresses whose committed heads were read."""
    from datetime import datetime

    from server.core import pg

    judged: list[str] = []
    tombstone = {
        "version": 2,
        "superseded_at": datetime(2026, 5, 17, 12),
        "label_set_id": 0,
        "reach_removed": [],
        "input_namespaces": [],
    }
    moved = {**tombstone, "version": 3, "superseded_at": None, "label_set_id": MOVED}

    async def heads_owed_among(
        org: str, namespaces: Sequence[str], *, limit: int
    ) -> list[tuple[str, str, int, bool]]:
        return [(SHADOW, u, 3, False) for u in sorted(owed) if SHADOW in namespaces][:limit]

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        at = [u for u in uris if u in owed]
        judged.extend(at)
        row = tombstone if namespace == NS else moved
        return {u: {**row, "source_uri": u} for u in at}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents_repo, "heads_owed_among", heads_owed_among)
    monkeypatch.setattr(documents_repo, "_newest_rows", newest_rows)
    return judged


@needs_clickhouse
@pytest.mark.parametrize(
    "filters",
    [(False, False), (True, False), (True, True)],
    ids=["no filter", "document filter", "document and address filter"],
)
@pytest.mark.parametrize("deleted", [False, True], ids=["live only", "include_superseded"])
@pytest.mark.parametrize("scope", [NO_SET, OTHER_SET], ids=["no set", "another set"])
async def test_a_moved_address_pages_alike_while_the_moved_row_waits_on_its_publication(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    deleted: bool,
    filters: tuple[bool, bool],
) -> None:
    """Under the Postgres authority the row a labelled write moved into the shadow can
    wait on its publication to ClickHouse after the tombstone it left under the namespace
    landed there, its open mark still open. For a caller who does not read set 7, fails
    when the page, a page of one or its rows differ from the world where m.md never held
    a document: judged by ClickHouse's rows alone the tombstone is its address's only
    row, so it would be listed or take a place on the page until the moved row lands.
    The committed heads are read where the page judges a deleted document."""
    _scope_is(monkeypatch, scope)
    waiting = [r for r in MOVED_ROWS if f"'{SHADOW}'" not in r]
    moved = await _world(tmp_path_factory.mktemp("waiting"), *STAYS, *waiting)
    empty = await _world(tmp_path_factory.mktemp("empty"), *STAYS)
    judged = _moved_row_waits(monkeypatch)
    filtered, addressed = filters
    kw: dict[str, Any] = {
        "include_superseded": deleted,
        "filtered": filtered,
        "addressed": addressed,
    }
    for limit in (1, 10):
        assert await _stale_since(moved, monkeypatch, limit=limit, **kw) == await _stale_since(
            empty, monkeypatch, limit=limit, **kw
        )
    # A document filter without `include_superseded` keeps no deleted document, so it
    # judges none.
    assert bool(judged) == (deleted or not filtered)


@needs_clickhouse
@pytest.mark.parametrize("deleted", [False, True], ids=["live only", "include_superseded"])
@pytest.mark.parametrize("scope", [NO_SET, OTHER_SET], ids=["no set", "another set"])
async def test_a_backlog_at_the_cap_pages_alike_within_one_form_field_each(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    deleted: bool,
) -> None:
    """The shadow owes ClickHouse as many heads as the moved addresses are judged over
    (`MAX_SHADOW_OWED`), m.md among them, each about 100 bytes. Fails when the page binds
    them in one parameter longer than a form field carries, which ClickHouse refuses, in
    the plain filter's term (`outranked_and`) or a scope's (`judged_and`), or pages m.md's
    tombstone: the page is the one of the world where m.md never held a document."""
    _scope_is(monkeypatch, scope)
    waiting = [r for r in MOVED_ROWS if f"'{SHADOW}'" not in r]
    moved = await _world(tmp_path_factory.mktemp("waiting"), *STAYS, *waiting, client=FieldBoundCH)
    empty = await _world(tmp_path_factory.mktemp("empty"), *STAYS)
    owed = [
        "m.md",
        *(f"o/{n:05d}-{'x' * 80}.md" for n in range(documents_repo.MAX_SHADOW_OWED - 1)),
    ]
    _moved_row_waits(monkeypatch, owed)
    kw: dict[str, Any] = {"include_superseded": deleted, "filtered": False}
    for limit in (1, 10):
        assert await _stale_since(moved, monkeypatch, limit=limit, **kw) == await _stale_since(
            empty, monkeypatch, limit=limit, **kw
        )


@needs_clickhouse
@pytest.mark.parametrize(
    "cause", ["unavailable", "busy", "past the cap"], ids=["unavailable", "busy", "past the cap"]
)
@pytest.mark.parametrize("scope", [NO_SET, OTHER_SET], ids=["no set", "another set"])
async def test_the_page_fails_when_the_moved_addresses_cannot_be_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: LabelScope, cause: str
) -> None:
    """Under the Postgres authority, fails when the page answers from ClickHouse's rows
    alone while the shadow's owed heads could not be read (503 with the Postgres error's
    class) or number more than `MAX_SHADOW_OWED` (503 `BACKEND_UNAVAILABLE`, reason
    `shadow_owed_too_many`): it would page the tombstone of a move whose row waits."""
    from server.core import pg
    from server.core.errors import BackendUnavailableError, LoomServerError

    _scope_is(monkeypatch, scope)
    world = await _world(tmp_path, *STAYS, *[r for r in MOVED_ROWS if f"'{SHADOW}'" not in r])
    errors: dict[str, type[Exception]] = {
        "unavailable": pg.PostgresUnavailableError,
        "busy": pg.PgPoolBusyError,
    }
    if cause in errors:
        _moved_row_waits(monkeypatch)

        async def heads_owed_among(org: str, namespaces: Any, *, limit: int) -> Any:
            raise errors[cause]("Postgres did not answer")

        monkeypatch.setattr(documents_repo, "heads_owed_among", heads_owed_among)
        expected: type[Exception] = errors[cause]
    else:
        owed = [f"o/{n:05d}.md" for n in range(documents_repo.MAX_SHADOW_OWED + 1)]
        _moved_row_waits(monkeypatch, owed)
        expected = BackendUnavailableError
    with pytest.raises(expected) as refused:
        await _stale_since(world, monkeypatch, limit=10, include_superseded=True, filtered=False)
    assert isinstance(refused.value, LoomServerError) and refused.value.status_code == 503
    if expected is BackendUnavailableError:
        assert refused.value.extra["reason"] == "shadow_owed_too_many"


@needs_clickhouse
@pytest.mark.parametrize("filtered", [False, True], ids=["no filter", "document filter"])
@pytest.mark.parametrize("deleted", [False, True], ids=["live only", "include_superseded"])
async def test_a_reader_of_the_set_is_served_the_moved_document_and_no_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool, filtered: bool
) -> None:
    """A reader of set 7 is served the moved document at the shadow's address, beside
    z.md, as the list by time serves the address: fails when the tombstone the move left
    under the namespace, which the live row outranks, is listed as a deleted document or
    takes the first place of a page of one."""
    _scope_is(monkeypatch, READER)
    moved = await _world(tmp_path, *STAYS, *MOVED_ROWS)
    kw: dict[str, Any] = {"include_superseded": deleted, "filtered": filtered}
    assert await _stale_since(moved, monkeypatch, limit=10, **kw) == (
        [(NS, "z.md", False), (SHADOW, "m.md", False)],
        False,
    )
    assert await _stale_since(moved, monkeypatch, limit=1, **kw) == ([(NS, "z.md", False)], True)


@needs_clickhouse
@pytest.mark.parametrize("filtered", [False, True], ids=["no filter", "document filter"])
@pytest.mark.parametrize("scope", [NO_SET, READER], ids=["no set", "set 7"])
async def test_a_plainly_deleted_document_is_paged_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: LabelScope, filtered: bool
) -> None:
    """d.md was deleted under the namespace with no labelled write, its open mark still
    open, and the shadow holds no row there: the judgement keeps its tombstone, so with
    `include_superseded` it is listed as a deleted document, and without it, with no
    document filter, it takes the first place of a page of one, the page then ending short
    with a cursor; a document filter without `include_superseded` keeps live documents
    alone. Fails when the judgement drops a tombstone no shadow row outranks."""
    _scope_is(monkeypatch, scope)
    world = await _world(tmp_path, *STAYS, _row(NS, "d.md", 1, deleted=True), *_mark(4, NS, "d.md"))
    kw: dict[str, Any] = {"filtered": filtered}
    assert await _stale_since(world, monkeypatch, limit=10, include_superseded=True, **kw) == (
        [(NS, "d.md", True), (NS, "z.md", False)],
        False,
    )
    short = ([(NS, "z.md", False)], False) if filtered else ([], True)
    assert await _stale_since(world, monkeypatch, limit=1, include_superseded=False, **kw) == short


@needs_clickhouse
@pytest.mark.parametrize("deleted", [False, True], ids=["live only", "include_superseded"])
async def test_a_marked_address_with_no_document_row_keeps_its_place_under_the_plain_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """Under the plain filter the page reads no document row: e.md holds an open mark and
    no document row, and takes the first place of a page of one, as in an org that holds
    no labelled row. Fails when judging a moved address makes the page read every marked
    address's document row, which drops e.md."""
    _scope_is(monkeypatch, NO_SET)
    world = await _world(tmp_path, *STAYS, *_mark(5, NS, "e.md"))
    assert await _stale_since(
        world, monkeypatch, limit=1, include_superseded=deleted, filtered=False
    ) == ([], True)


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("scope", [NO_SET, READER], ids=["plain scope", "scope reads labels"])
async def test_the_page_judges_a_moved_address_where_a_labelled_write_may_have_moved_one(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, possible: bool
) -> None:
    """In an org that may hold a labelled row the page judges each marked address across
    the namespace and its shadow: fails when the statement leaves that judgement out. In
    an org that holds no labelled row no shadow row can outrank a tombstone: fails when
    the statement carries it."""
    _scope_is(monkeypatch, scope)

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    seen: list[bool] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            seen.append("jd_shadows" in sql)
            return []

    await document_marks.stale_page(
        ORG, [NS], repo_id="", after=document_marks.STALE_START, limit=10, ch=_Client()
    )
    assert seen == [possible]
