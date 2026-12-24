"""The selection of a declassification: one decision statement per rewritten table under
each selector's predicate, read with sequential consistency, the rewritten tables and the
others together the labelled tables, ids that never name a row's content, a filter field a
table lacks leaving it out, Postgres's memory heads read from their own table, a cap that
refuses, and a lapsed rule that narrows the entries a row must carry."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch, label_scope, pg
from server.core.errors import ScopeTooLargeError
from server.core.label_scope import SummaryEntry
from server.memory.api.models_declassify import GovernanceDeclassifyInput
from server.memory.app import declassify
from server.memory.store import declassify as store
from server.settings import settings


def test_the_rewritten_tables_and_the_others_are_the_labelled_tables() -> None:
    assert set(store.TABLES).isdisjoint(store.NOT_REWRITTEN)
    assert set(store.TABLES) | set(store.NOT_REWRITTEN) == set(label_scope.LABELLED_TABLES)
    assert {t.kind for t in store.TABLES.values()} == {"memory", "working_memory", "document"}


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
        "created_at >= {sel_since:DateTime64(3)}",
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


def test_a_run_of_no_run_selects_the_rows_written_in_none() -> None:
    sql, params = _sql("loom.memory", store.Selector(run=""))
    assert sql == "derived_from_run = {sel_run:String}" and params["sel_run"] == ""


def test_a_filter_field_a_table_lacks_leaves_it_out() -> None:
    assert _sql("loom.working_memory", store.Selector(tags=("x",)))[0] is None
    assert _sql("loom.working_memory", store.Selector(writer="ana"))[0] is None
    assert _sql("loom.documents", store.Selector(items=(("memory", "m1"),)))[0] is None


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
async def test_postgres_reads_memory_heads_from_their_current_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, sent = _Client(), []

    async def fetch_rows(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    await store.select(
        "acme",
        "team",
        store.Selector(items=(("memory", "m1"), ("working_memory", "b1"), ("document", "d1"))),
        entries=["legal#0"],
        removals=["legal#0:public"],
        cap=11,
    )
    (memory, memory_args), (block, block_args) = sent
    assert " FROM loom.memory_current WHERE " in memory and "row->'input_namespaces'" in memory
    assert "memory_id::text = ANY(" in memory and ["m1"] in memory_args
    assert " FROM loom.working_memory WHERE " in block
    assert f"{store.BLOCK_ID_PG} = ANY(" in block and ["b1"] in block_args
    ((documents, params),) = client.statements
    assert "FROM loom.documents FINAL" in documents and params["sel_ids"] == ["d1"]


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
    assert client.sent == [(None, False)] * len(store.TABLES)  # a list decides nothing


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
        assert client.statements[0][1]["run"] == "r1"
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
        label_set_id=7,
        run="r1",
        writer="ana",
        written_at=datetime(2026, 1, 1),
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

    async def grant_facts(org: str, target: str, names: Any) -> label_scope.GrantFacts:
        return label_scope.GrantFacts(target=target)  # nothing granted: every entry lapsed

    monkeypatch.setattr(declassify.namespace_labels, "entries_of", entries_of)
    monkeypatch.setattr(declassify.namespace_labels, "grant_facts", grant_facts)
    body = GovernanceDeclassifyInput(
        org="acme",
        namespace="team",
        filter={"lapsed": True, "lapsed_rule": "public"},
        drop_namespaces=["legal"],
    )
    await declassify.handle_governance_declassify.__wrapped__(body)  # type: ignore[attr-defined]
    assert held["sel"].lapsed == ("legal#0:public",)
