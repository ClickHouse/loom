"""The selection of a declassification: one decision statement per rewritten table under
each selector's predicate, read with sequential consistency, the rewritten tables and the
others together the labelled tables, ids that never name a row's content, a title cut by
characters, a filter field a table lacks leaving it out, every head read from Postgres
under its authority, a declared write's head read by the id its audit row names, a cap
that refuses, a row whose label carries items left out, a lapsed rule that narrows the
entries a row must carry, a lapsed page that holds each row to the entries paired with its
own namespace, a review read to the newest write it marked, the orgs whose namespaces ask
for review but those a pass refuses, and a filter whose tags name a people tag of a
decision selecting no `high` memory under either authority, its answer leaving out what its
statements read."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch, label_scope, pg, set_ids
from server.core.errors import ScopeTooLargeError
from server.core.label_scope import SummaryEntry
from server.core.request_work import RequestWork, bind
from server.memory.api.models_declassify import GovernanceDeclassifyInput
from server.memory.app import declassify
from server.memory.domain.labels import TITLE_MAX
from server.memory.store import declassify as store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


def test_the_rewritten_tables_and_the_others_are_the_labelled_tables() -> None:
    assert set(store.TABLES).isdisjoint(store.NOT_REWRITTEN)
    assert set(store.TABLES) | set(store.NOT_REWRITTEN) == set(label_scope.LABELLED_TABLES)
    assert {t.kind for t in store.TABLES.values()} == {"memory", "working_memory", "document"}
    # Each statement over a table reads its merged rows.
    for t in store.TABLES.values():
        for sql in (store.select_sql(t, "1"), store._page_sql(t, "1")):
            assert f"FROM {t.table} FINAL" in sql


def _sql(table: str, sel: store.Selector) -> tuple[str | None, dict[str, Any]]:
    params: dict[str, Any] = {}
    return store.selector_sql(store.TABLES[table], sel, params), params


def test_each_selector_renders_its_predicate() -> None:
    sql, params = _sql("loom.memory", store.Selector(items=(("memory", "m1"), ("document", "d"))))
    assert sql == "toString(memory_id) IN {sel_ids:Array(String)}"
    assert params["sel_ids"] == ["m1"]
    sql, params = _sql("loom.documents", store.Selector(run="r 1"))
    assert sql == "derived_from_run = {sel_run:String}" and params["sel_run"] == "r 1"
    since = datetime(2026, 1, 1, tzinfo=UTC)
    sql, params = _sql(
        "loom.memory",
        store.Selector(
            tags=("x",), source_class="derived", writer="ana", since=since, lapsed=("n#0:public",)
        ),
    )
    assert sql is not None
    for term in (
        "hasAll(tags, {sel_tags:Array(String)})",
        "source_class = {sel_source_class:String}",
        "actor = {sel_writer:String}",
        "updated_at >= {sel_since:DateTime64(3)}",
        "hasAny(reach_removed, {sel_lapsed:Array(String)})",
    ):
        assert term in sql
    assert params["sel_since"] == datetime(2026, 1, 1)


def test_a_block_and_a_document_are_matched_by_ids_that_name_no_content() -> None:
    block = store.Selector(items=(("working_memory", "b" * 64),))
    sql, params = _sql("loom.working_memory", block)
    assert sql == f"{store.BLOCK_ID_SQL} IN {{sel_ids:Array(String)}}"
    for part in ("agent", "user_id", "session_id", "run_id", "block_key"):
        assert (
            f"SHA256({part})" in store.BLOCK_ID_SQL and f"convert_to({part}," in store.BLOCK_ID_PG
        )
    doc = store.Selector(items=(("document", "d" * 64),))
    assert (
        _sql("loom.documents", doc)[0]
        == "lower(hex(SHA256(source_uri))) IN {sel_ids:Array(String)}"
    )
    for table in ("loom.working_memory", "loom.documents"):
        t = store.TABLES[table]
        for sql in (store.select_sql(t, "1"), store._page_sql(t, "1")):
            assert f"{t.id_column} AS item_id" in sql
            assert "block_key AS item_id" not in sql and "source_uri AS item_id" not in sql


def test_every_statement_cuts_a_title_by_characters() -> None:
    """Fails when a ClickHouse statement that answers a title does not cut it by
    characters, or when a document with no title is not titled by its address."""
    for t in store.TABLES.values():
        for sql in (store.select_sql(t, "1"), store._page_sql(t, "1")):
            assert f"substringUTF8({t.title_sql}, 1, {TITLE_MAX}) AS title" in sql
    for h in store._HEAD_OF.values():
        assert h.columns.count(f", 1, {TITLE_MAX}) AS title") == 1
        assert "substringUTF8(" in h.columns and " substring(" not in h.columns
    # A document with no title is titled by its address, in the title's own column.
    address = "if(title != '', title, source_uri)"
    assert store.TABLES["loom.documents"].title_sql == address
    assert f"substringUTF8({address}, " in store._HEAD_OF["knowledge"].columns


def test_a_run_of_no_run_selects_the_rows_written_in_none() -> None:
    sql, params = _sql("loom.memory", store.Selector(run=""))
    assert sql == "derived_from_run = {sel_run:String}" and params["sel_run"] == ""


def test_a_filter_field_a_table_lacks_leaves_it_out() -> None:
    assert _sql("loom.working_memory", store.Selector(tags=("x",)))[0] is None
    assert _sql("loom.working_memory", store.Selector(writer="ana"))[0] is None
    assert _sql("loom.documents", store.Selector(items=(("memory", "m1"),)))[0] is None


OWNER = "decision:owner:ka"
MAKER = "decision:maker:kb"
TAGGED = "hasAll(tags, {sel_tags:Array(String)})"


@pytest.mark.parametrize("tags", [(OWNER,), ("deploy", "Decision:Maker:KB")])
def test_a_filter_whose_tags_name_a_person_selects_no_high_memory(tags: tuple[str, ...]) -> None:
    """Fails when the statement over `loom.memory` of a filter whose tags name a people
    tag keeps a row whose sensitivity is `high`. A document holds no sensitivity class and
    is no decision, so its statement tests the tags alone."""
    assert (
        _sql("loom.memory", store.Selector(tags=tags))[0] == f"{TAGGED} AND sensitivity != 'high'"
    )
    assert _sql("loom.documents", store.Selector(tags=tags))[0] == TAGGED


def test_a_selector_that_names_no_person_reads_no_sensitivity() -> None:
    """Fails when a filter whose tags name no people tag, or a selection by item or by
    run, leaves `high` rows out: a declassification rewrites them as any other row."""
    for sel in (
        store.Selector(tags=("deploy", "decision", "decision:outcome-known")),
        store.Selector(items=(("memory", "m1"),)),
        store.Selector(run="r1", writer="ana"),
    ):
        sql = _sql("loom.memory", sel)[0]
        assert sql is not None and "sensitivity" not in sql


def test_the_statement_reads_live_rows_of_the_target_and_its_shadow() -> None:
    sql = store.select_sql(store.TABLES["loom.memory"], "1")
    assert "namespace IN ({target:String}, {shadow:String})" in sql
    assert "hasAny(input_namespaces, {entries:Array(String)})" in sql
    assert "tombstoned_at IS NULL" in sql and "LIMIT {cap:UInt32}" in sql


class _Client:
    """Answers `rows` to every statement and records each with its settings and whether
    it read with sequential consistency."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.sent: list[tuple[dict[str, Any] | None, bool]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.statements.append((sql, params))
        self.sent.append((kw.get("settings"), ch.sequential_reads_active()))
        return self.rows


DECISION = (ch.decision_settings(), True)


@pytest.mark.asyncio
async def test_one_decision_statement_per_table(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client()
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await store.select(
        "acme",
        "team",
        store.Selector(run="r1"),
        entries=["legal#0"],
        removals=["legal#0:public"],
        cap=11,
    )
    assert [p["shadow"] for _, p in client.statements] == ["team~derived"] * 3
    assert all(p["cap"] == 11 for _, p in client.statements)
    assert client.sent == [DECISION] * 3


@pytest.mark.asyncio
async def test_postgres_reads_every_head_from_the_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A document's head is read where a relabel reads it: a version ClickHouse has not
    # been sent yet is the one selected, and the one the rewrite holds the row to.
    client, sent = _Client(), []

    async def fetch_rows(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    since = datetime(2026, 1, 1, tzinfo=UTC)
    await store.select(
        "acme",
        "team",
        store.Selector(items=(("memory", "m1"), ("working_memory", "b1"), ("document", "d1"))),
        entries=["legal#0"],
        removals=["legal#0:public"],
        cap=11,
    )
    (memory, memory_args), (block, block_args), (document, document_args) = sent
    assert " FROM loom.memory_current WHERE " in memory and "row->'input_namespaces'" in memory
    assert "memory_id::text = ANY(" in memory and ["m1"] in memory_args
    assert " FROM loom.working_memory WHERE " in block
    assert f"{store.BLOCK_ID_PG} = ANY(" in block and ["b1"] in block_args
    assert " FROM loom.knowledge_heads WHERE " in document and "NOT deleted" in document
    assert "encode(sha256(convert_to(source_uri, 'UTF8')), 'hex') = ANY(" in document
    assert ["d1"] in document_args and "revision AS revision" in document
    assert client.statements == []
    sent.clear()
    await store.select(
        "acme",
        "team",
        store.Selector(tags=("x",), writer="ana", since=since),
        entries=["legal#0"],
        removals=[],
        cap=11,
    )
    # A block has no tags or writer; a document's are in its head's row.
    ((document, document_args),) = sent[1:]
    assert "coalesce(row->'tags', '[]'::jsonb) ?& " in document and "row->>'actor' = " in document
    assert "(row->>'ingested_at')::timestamp >= " in document
    assert datetime(2026, 1, 1) in document_args  # the naive UTC text the row holds


@pytest.mark.asyncio
async def test_postgres_selects_no_high_head_under_a_filter_whose_tags_name_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the statement over the memory heads of a filter whose tags name a people
    tag keeps a head whose sensitivity is `high`, when a document's statement reads a
    sensitivity its head does not hold, or when another filter leaves `high` heads out."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    not_high = "row->>'sensitivity' IS DISTINCT FROM 'high'"
    for tags, kept_out in (((OWNER,), True), (("deploy", MAKER), True), (("deploy",), False)):
        sent.clear()
        await store.select(
            "acme", "team", store.Selector(tags=tags), entries=["legal#0"], removals=[], cap=11
        )
        # A block has no tags, so no statement reads it.
        (memory, memory_args), (document, _) = sent
        assert " FROM loom.memory_current WHERE " in memory and list(tags) in memory_args
        assert "coalesce(row->'tags', '[]'::jsonb) ?& " in memory
        assert (f" AND {not_high}" in memory) is kept_out
        assert " FROM loom.knowledge_heads WHERE " in document and "sensitivity" not in document


@pytest.mark.asyncio
async def test_a_declared_writes_heads_are_read_by_the_ids_its_audit_rows_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A memory by its own id, which names one row whatever other agents, users or sessions
    # hold at its key; one row an id, in a fixed order, at most one an id.
    memory_id = "6f1c3a52-0b6e-4f63-9d7e-2b8a2f0c4d11"
    answer = {
        "namespace": "team~derived",
        "item_key": "k1",
        "item_id": memory_id,
        "title": "k1",
        "version": 3,
        "revision": 0,
        "label_set_id": 7,
        "input_namespaces": ["legal#0"],
        "reach_removed": [],
    }
    client = _Client([answer])
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    heads = await store.write_heads(
        "acme", "team", memory_ids={memory_id.upper(), "not-an-id"}, uris={"kb://acme/a.md"}
    )
    (memory, memory_params), (document, document_params) = client.statements
    assert "memory_id IN {ids:Array(UUID)}" in memory and memory_params["ids"] == [memory_id]
    assert "namespace IN {names:Array(String)}" in memory
    assert memory_params["names"] == ["team", "team~derived"] and memory_params["cap"] == 1
    # At one version of the target's row of an id and its shadow's, the target's own, whose
    # name sorts first: ordered by version alone, either could be the row listed.
    tie = "ORDER BY item_id, version DESC, namespace LIMIT 1 BY item_id LIMIT {cap:UInt32}"
    assert memory.endswith(tie) and document.endswith(tie)
    assert "source_uri IN {ids:Array(String)}" in document
    assert document_params["ids"] == ["kb://acme/a.md"]
    assert heads[memory_id.upper()].label_set_id == 7
    assert client.sent == [(None, False)] * 2  # a list decides nothing


@pytest.mark.asyncio
async def test_a_cited_document_is_read_by_its_target_and_its_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two targets may each hold a document at one address: each keeps its own citations. A
    # write that cited nothing answers so, telling it from a write not read.
    refs = {"target": "ops", "mid": "", "uri": "kb://acme/a.md", "refs": ["memory:c/k"]}
    none = {"target": "team", "mid": "", "uri": "kb://acme/a.md", "refs": []}
    client = _Client([refs, none])
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    found = await store.cited(
        "acme",
        ["team", "ops"],
        memory_ids=set(),
        uris={("team", "kb://acme/a.md"), ("ops", "kb://acme/a.md")},
        oldest=datetime(2026, 1, 1),
    )
    ((sql, params),) = client.statements
    assert "(namespace, JSONExtractString(subject, 'source_uri'))" in sql
    assert "IN {uris:Array(Tuple(String, String))}" in sql
    assert "GROUP BY target, mid, uri" in sql and params["cap"] == 2
    assert params["uris"] == [("ops", "kb://acme/a.md"), ("team", "kb://acme/a.md")]
    assert found == {
        ("ops", "", "kb://acme/a.md"): ("memory:c/k",),
        ("team", "", "kb://acme/a.md"): (),
    }


def test_a_lapsed_page_holds_each_row_to_the_entries_of_its_own_namespace() -> None:
    rows = store.Rows(
        names=("eng", "ops"), lapsed=(("eng", "n#0:everyone"), ("ops", "n#0:default_label"))
    )
    params: dict[str, Any] = {}
    sql = rows.where(params)
    assert (
        "arrayExists(e -> has({r_lapsed:Array(Tuple(String, String))}, (namespace, e)),"
        " reach_removed)" in sql
    )
    assert params["r_lapsed"] == [("eng", "n#0:everyone"), ("ops", "n#0:default_label")]
    args: list[Any] = ["acme"]
    sql = rows.where_pg(args)
    assert "FROM unnest($3::text[], $4::text[]) AS l(ns, entry)" in sql
    assert "l.ns = namespace AND l.entry = ANY(reach_removed)" in sql
    assert args[2:] == [["eng", "ops"], ["n#0:everyone", "n#0:default_label"]]


@pytest.mark.asyncio
async def test_a_cited_items_head_is_one_row_a_key_in_a_fixed_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    await store.heads("acme", [("memory", "cited", "known")], "scoped", {"s": 1})
    ((sql, params),) = client.statements
    assert "(namespace, memory_key) IN {pairs:Array(Tuple(String, String))}" in sql
    assert "AND scoped ORDER BY namespace, item_key, version DESC" in sql
    assert "LIMIT 1 BY namespace, item_key LIMIT {cap:UInt32}" in sql
    assert params["pairs"] == [("cited", "known"), ("cited~derived", "known")]
    assert (params["cap"], params["s"]) == (2, 1)


@pytest.mark.asyncio
async def test_the_target_counts_add_up_every_clickhouse_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client([{"unreadable": 2, "lapsed": 1}])
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    counts = await store.target_counts("acme", "team", readable=[7], unheld=["legal#0"])
    assert counts == (2 * len(store.TABLES), len(store.TABLES))
    assert {p["shadow"] for _, p in client.statements} == {"team~derived"}
    assert {tuple(p["names"]) for _, p in client.statements} == {("team", "team~derived")}
    assert client.sent == [(None, False)] * len(store.TABLES)  # a list decides nothing
    # With no entry unheld, only the shadow's rows can count: the target is not read.
    client.statements.clear()
    await store.target_counts("acme", "team", readable=[7], unheld=[])
    assert {tuple(p["names"]) for _, p in client.statements} == {("team~derived",)}


@pytest.mark.asyncio
async def test_a_run_never_reviewed_answers_the_epoch(monkeypatch: pytest.MonkeyPatch) -> None:
    since = datetime(2026, 1, 1, tzinfo=UTC)
    for rows, want in (
        ([], datetime(1970, 1, 1)),
        ([{"reviewed": datetime(2026, 2, 1)}], datetime(2026, 2, 1)),
    ):
        client = _Client(rows)
        monkeypatch.setattr(store.ch, "get_client", lambda c=client: c)
        assert await store.last_review("acme", "team", "r1", bound=since) == want
        sql, params = client.statements[0]
        # The newest write the review marked, never the review's own time.
        assert "max(parseDateTime64BestEffortOrZero(JSONExtractString(subject," in sql
        assert "'reviewed_through')" in sql and "max(ts)" not in sql
        assert params["run"] == "r1"
        assert client.sent == [DECISION]


def _row(i: int) -> store.Selected:
    return store.Selected(
        table="loom.memory",
        key=("team~derived", "-", "-", "-", f"k{i}"),
        version=i,
        id=f"m{i}",
        title=f"k{i}",
        input_namespaces=("legal#0",),
        reach_removed=(),
        label_set_id=set_ids.set_id(("legal#0",)),
        run="r1",
        writer="ana",
        written_at=datetime(2026, 1, 1),
        first_written_at=datetime(2026, 1, 1),
    )


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A caller who reads and holds the role of every namespace; the selection's rows."""
    state: dict[str, Any] = {"rows": [], "sel": None}

    async def allowed(*a: Any, **kw: Any) -> None:
        return None

    async def facts(org: str, names: Any) -> dict[str, Any]:
        from server.auth.namespace_labels import NamespaceLabelFacts

        return {n: NamespaceLabelFacts() for n in names}

    async def select(org: str, target: str, sel: store.Selector, **kw: Any) -> list[Any]:
        state["sel"], state["cap"] = sel, kw["cap"]
        return state["rows"][: kw["cap"]]

    monkeypatch.setattr(declassify, "refuse_bots", lambda: None)
    monkeypatch.setattr(declassify, "authorize_drop", allowed)
    monkeypatch.setattr(declassify.namespace_labels, "facts", facts)
    monkeypatch.setattr(store, "select", select)
    return state


@pytest.mark.asyncio
async def test_a_selection_past_the_cap_is_refused(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "declassify_rows_max", 2)
    held["rows"] = [_row(i) for i in range(3)]
    body = GovernanceDeclassifyInput(
        org="acme", namespace="team", run="r1", drop_namespaces=["legal"]
    )
    with pytest.raises(ScopeTooLargeError) as e:
        await declassify.handle_governance_declassify.__wrapped__(body)  # type: ignore[attr-defined]
    assert "more than 2 rows (declassify_rows_max)" in e.value.message
    assert held["cap"] == 3


@pytest.mark.asyncio
async def test_a_row_whose_label_carries_items_is_never_selected(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its label's id covers an item set beside its entries: a narrowed label of entries
    # alone would serve the row to readers its items refuse.
    carrying = replace(_row(1), label_set_id=label_scope.label_identity(("legal#0",), 9))
    held["rows"] = [carrying, _row(2)]
    viewed: list[store.Selected] = []

    async def view(org: str, rows: list[store.Selected]) -> tuple[list[Any], bool, list[Any]]:
        viewed.extend(rows)
        return [], False, []

    monkeypatch.setattr(declassify, "_view", view)
    body = GovernanceDeclassifyInput(
        org="acme", namespace="team", run="r1", drop_namespaces=["legal"]
    )
    out = await declassify.handle_governance_declassify.__wrapped__(body)  # type: ignore[attr-defined]
    assert out.count == 1 and viewed == [_row(2)]
    alone = declassify.preview_hash(body, ["legal#0"], [_row(2).hashed])
    assert out.preview_sha256 == alone


@pytest.mark.asyncio
async def test_a_lapsed_rule_narrows_the_entries(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = (
        SummaryEntry(target="team", namespace="legal", incarnation=0, rule="public"),
        SummaryEntry(target="team", namespace="legal", incarnation=0, rule="everyone"),
        SummaryEntry(target="team", namespace="hr", incarnation=0, rule="public"),
    )

    async def entries_of(org: str, targets: Any) -> tuple[SummaryEntry, ...]:
        return entries

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives()  # nothing granted: every entry lapsed

    monkeypatch.setattr(declassify.namespace_labels, "entries_of", entries_of)
    monkeypatch.setattr(declassify.namespace_labels, "primitives", primitives)
    body = GovernanceDeclassifyInput(
        org="acme",
        namespace="team",
        filter={"lapsed": True, "lapsed_rule": "public"},
        drop_namespaces=["legal"],
    )
    await declassify.handle_governance_declassify.__wrapped__(body)  # type: ignore[attr-defined]
    assert held["sel"].lapsed == ("legal#0:public",)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("selector", "withheld"),
    [
        ({"filter": {"tags": ["deploy", OWNER]}}, True),
        ({"filter": {"tags": ["Decision:Maker:kb"]}}, True),
        ({"filter": {"tags": ["deploy", "decision"]}}, False),
        ({"filter": {"writer": "ana"}}, False),
        ({"run": "r1"}, False),
    ],
)
async def test_a_filter_whose_tags_name_a_person_withholds_its_store_parts(
    held: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    selector: dict[str, Any],
    withheld: bool,
    dry_run: bool,
) -> None:
    """The selection refuses a `high` memory its tag filter found, so a call whose filter
    names a people tag leaves the statements counted and the bytes read out of
    `Server-Timing`, on the dry run and on the confirm alike, whatever it selected. Fails
    when such a call answers them, or when a call that names no person withholds them."""

    async def view(org: str, rows: list[store.Selected]) -> tuple[list[Any], bool, list[Any]]:
        return [], False, []

    monkeypatch.setattr(declassify, "_view", view)
    asked = GovernanceDeclassifyInput(
        org="acme", namespace="team", drop_namespaces=["legal"], **selector
    )
    body = asked.model_copy(
        update={
            "dry_run": dry_run,
            "preview_sha256": declassify.preview_hash(asked, ["legal#0"], []),
        }
    )
    bag = RequestWork()
    with bind(bag):
        out = await declassify.handle_governance_declassify.__wrapped__(body)  # type: ignore[attr-defined]
    assert out.count == 0 and bag.store_parts_withheld is withheld
    selected = held["sel"].tags
    assert selected == tuple(selector.get("filter", {}).get("tags", ()))


# Four writes into eng declared complete, a day apart: three of run r1, one a document.
_DECLARED_WRITES = (
    "INSERT INTO loom.audit_log (ts, org, namespace, event_type, actor, subject, request_id)"
    " SELECT toDateTime64('2026-11-01 00:00:00', 3) + toIntervalDay(number), 'acme', 'eng',"
    " if(number = 2, 'knowledge.upsert', 'memory.set'), 'sa:bot',"
    " toJSONString(map('declaration', 'complete', 'derived_from_run', ['r1', 'r2', 'r1', 'r1'][number + 1],"
    " 'memory_id', if(number = 2, '', concat('m', toString(number + 1))),"
    " 'source_uri', if(number = 2, 'kb://acme/a.md', ''))), '' FROM numbers(4)"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_declared_writes_of_a_run_page_on_the_fields_their_audit_rows_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run filter and the cursor compare the audit subject's fields, never the SELECT's
    aliases: one run's writes, newest first, a second page past the first's last, and the
    oldest first, as a reviewed confirm reads them."""
    local = LocalCH(ddl("audit_log"), _DECLARED_WRITES)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    since = datetime(2026, 10, 1, tzinfo=UTC)
    first = await store.declared("acme", "eng", "complete", since=since, cap=2, run="r1")
    assert [(w.memory_id, w.source_uri, w.run) for w in first] == [
        ("m4", "", "r1"),
        ("", "kb://acme/a.md", "r1"),
    ]
    last = first[-1]
    rest = await store.declared(
        "acme",
        "eng",
        "complete",
        since=since,
        cap=2,
        run="r1",
        before=(last.ts, last.memory_id, last.address),
    )
    assert [w.memory_id for w in rest] == ["m1"]
    oldest = await store.declared(
        "acme",
        "eng",
        "complete",
        since=since,
        cap=2,
        run="r1",
        oldest_first=True,
    )
    assert [w.memory_id or w.source_uri for w in oldest] == ["m1", "kb://acme/a.md"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_review_orgs_leave_out_those_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A suspended or deleting org's backlog is not counted: nobody can clear its items."""
    local = LocalCH(
        ddl("namespace_label_settings"),
        "INSERT INTO loom.namespace_label_settings (org, namespace, declassify_review) VALUES"
        " ('acme', 'eng', 1), ('acme', 'hr', 1), ('globex', 'ops', 1), ('initech', 'hr', 0)",
    )
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    assert await store.review_orgs(refused=[]) == ["acme", "globex"]
    assert await store.review_orgs(refused=["globex"]) == ["acme"]


def _memory(key: str, sensitivity: str) -> str:
    """A decision labelled with `legal`, owned by one person and decided by another."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, tags, sensitivity, input_namespaces) VALUES"
        f" ('acme', 'team~derived', 'bot', '-', '-', '{key}', 'decision', '\"v\"', 1, 'active',"
        f" ['decision', 'deploy', '{OWNER}', '{MAKER}'], '{sensitivity}', ['legal#0'])"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_person_filter_selects_the_decisions_that_are_not_high(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two labelled decisions of one owner and one decision maker, one of them `high`,
    over the production tables. Fails when a filter whose tags name a people tag selects
    the `high` one, which a dry run would then count and a confirm rewrite, or when a
    filter that names no person, or a run, leaves it out."""
    local = LocalCH(
        ddl("memory"),
        ddl("working_memory"),
        ddl("documents"),
        _memory("plain", ""),
        _memory("secret", "high"),
    )
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def selected(sel: store.Selector) -> list[str]:
        rows = await store.select("acme", "team", sel, entries=["legal#0"], removals=[], cap=10)
        return [r.item_key for r in rows]

    assert await selected(store.Selector(tags=(OWNER,))) == ["plain"]
    assert await selected(store.Selector(tags=("deploy", MAKER))) == ["plain"]
    assert await selected(store.Selector(tags=("deploy",))) == ["plain", "secret"]
    assert await selected(store.Selector(run="")) == ["plain", "secret"]
