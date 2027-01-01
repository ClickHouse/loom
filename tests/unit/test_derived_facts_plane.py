"""Unit tests for the multi-hop derived-facts plane.

CH-free: a fake ClickHouse client captures the SQL/params (read leg) and the
insert rows (write leg), so these lock in the load-bearing behavior without
needing a running ClickHouse. The probation cases run the read leg's statements
on clickhouse-local, and skip without the binary.

Covers:
  * fetch_derived_aggregate (read leg) — canonical IN-list matching
    (incl. the canonicalized scalar fallback and the object substring→exact
    gate), aggregate result shaping, empty→None.
  * write_derived_facts (write leg) — per-occurrence row build:
    category canonicalization, subject default, numeric coercion, occurred_at
    fallback, the per-memory cap, the empty-derived no-op, and the content hash of
    the memory row each fact was stated beside.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.app import retrieval as ms
from server.memory.domain.search_parsing import expand_predicate_class
from server.memory.store.sql import probationary_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

# ----------------------------------------------------------------------
# Read leg — fetch_derived_aggregate
# ----------------------------------------------------------------------


class _GrabCH:
    """Captures query_all calls; returns a scripted list of result sets."""

    def __init__(self, returns: list[list[dict[str, Any]]]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._returns = list(returns)

    async def query_all(self, sql, params=None):
        self.calls.append((sql, params or {}))
        return self._returns.pop(0) if self._returns else []


async def _agg_where(**kw) -> tuple[str, dict[str, Any]]:
    """Run fetch_derived_aggregate with cnt=0 (short-circuits to None) and
    return the captured (agg_sql, params) so we can assert the WHERE shape.
    predicate is omitted so no verb-synonym LLM call fires."""
    ch = _GrabCH([[{"cnt": 0}]])
    every = {"agent": "*", "user_id": None, "session_id": None, "session_ids": [], "run_id": None}
    bound = {**every, **kw}
    out = await ms.fetch_derived_aggregate(ch, org="dev", namespace="ns", **bound)
    assert out is None  # cnt==0 path
    return ch.calls[0]


@pytest.mark.asyncio
async def test_scalar_category_fallback_is_canonicalized() -> None:
    """With no expansion supplied, the
    scalar category equality must compare the CANONICALIZED form, else an
    un-singularized query ('data breaches') misses the singularized write
    rows ('data breach')."""
    sql, params = await _agg_where(category="data breaches")
    assert "category = {category:String}" in sql
    assert params["category"] == "data breach"


@pytest.mark.asyncio
async def test_category_in_list_when_expanded() -> None:
    sql, params = await _agg_where(
        category="breach", category_canonical_expanded=["data breach", "breach"]
    )
    assert "category IN {categories_expanded:Array(String)}" in sql
    assert params["categories_expanded"] == ["data breach", "breach"]
    assert "category = {category:String}" not in sql


@pytest.mark.asyncio
async def test_object_self_form_only_keeps_substring() -> None:
    """Lookup always returns at least the
    self-form, so a len==1 object expansion must NOT flip the proven
    substring match to exact (which would drop multi-token objects)."""
    sql, _ = await _agg_where(object_like="helmet", object_canonical_expanded=["helmet"])
    assert "positionCaseInsensitive(object, {obj:String})" in sql
    assert "object IN" not in sql


@pytest.mark.asyncio
async def test_object_real_alias_uses_exact_in_list() -> None:
    sql, params = await _agg_where(
        object_like="helmet", object_canonical_expanded=["helmet", "bike helmet"]
    )
    assert "object IN {objects_expanded:Array(String)}" in sql
    assert params["objects_expanded"] == ["helmet", "bike helmet"]


@pytest.mark.asyncio
async def test_object_own_spelling_joins_the_substring_match() -> None:
    """Another spelling of the object term is no alias: "acme repos" still matches."""
    sql, params = await _agg_where(object_like="repos", object_canonical_expanded=["repos", "repo"])
    assert (
        "(positionCaseInsensitive(object, {obj:String}) > 0"
        " OR object IN {objects_expanded:Array(String)})"
    ) in sql
    assert params["obj"] == "repos"
    assert params["objects_expanded"] == ["repos", "repo"]


@pytest.mark.asyncio
async def test_subject_reads_every_spelling_the_namespace_holds() -> None:
    """A fact stored with subject "repo" counts for "repos", beside one stored "repos"."""
    sql, params = await _agg_where(subject="repos", subject_canonical_expanded=["repos", "repo"])
    assert "subject IN {subjects_expanded:Array(String)}" in sql
    assert params["subjects_expanded"] == ["repos", "repo"]


@pytest.mark.asyncio
async def test_subject_scalar_fallback_canonicalized() -> None:
    sql, params = await _agg_where(subject="user")
    assert "subject = {subject:String}" in sql
    assert params["subject"] == "user"


@pytest.mark.asyncio
async def test_aggregate_result_shaping_count_sum_and_span() -> None:
    """Populated path: count/sum/avg pass through, and span_days is derived
    from min/max occurred_at."""
    agg_row = {
        "cnt": 3,
        "s": 540.0,
        "a": 180.0,
        "first_at": datetime(2023, 1, 1),
        "last_at": datetime(2023, 3, 2),  # 60 days later
    }
    items = [
        {
            "object": "trek bike",
            "numeric_value": 540.0,
            "unit": "usd",
            "occurred_at": datetime(2023, 1, 1),
        },
    ]
    ch = _GrabCH([[agg_row], items])
    out = await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        subject="user",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert out is not None
    assert out["count"] == 3
    assert out["sum"] == 540.0
    assert out["avg"] == 180.0
    assert round(out["span_days"]) == 60
    assert out["items"][0]["object"] == "trek bike"


@pytest.mark.asyncio
async def test_empty_match_returns_none() -> None:
    ch = _GrabCH([[{"cnt": 0}]])
    out = await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert out is None


# ----------------------------------------------------------------------
# Predicate-class expansion — spend/buy/pay must reach stored `acquire`
# ----------------------------------------------------------------------


def test_predicate_class_spend_reaches_acquire() -> None:
    """'total spent on collectibles' must find stored rows that carry the stem
    'acquir'. The deterministic class
    must bridge the expenditure/acquisition verbs both ways."""
    from server.memory.domain.search_text import canonicalize_verb

    cls = expand_predicate_class(canonicalize_verb("spend"))
    assert canonicalize_verb("acquire") in cls  # "acquir"
    assert canonicalize_verb("buy") in cls
    assert canonicalize_verb("purchase") in cls
    assert canonicalize_verb("pay") in cls
    # Symmetric: stored-side stems reach the query-side verbs too.
    assert canonicalize_verb("spend") in expand_predicate_class(canonicalize_verb("acquire"))


def test_predicate_class_visit_reaches_attend() -> None:
    """'how many times did I visit X' must find stored visit rows that carry
    'attend'. The
    visitation class must bridge query-side 'visit'/'go' to stored
    'attend'/'consult' without an LLM synonym round-trip."""
    from server.memory.domain.search_text import canonicalize_verb

    cls = expand_predicate_class(canonicalize_verb("visit"))
    assert canonicalize_verb("attend") in cls
    assert canonicalize_verb("consult") in cls
    assert canonicalize_verb("went") in cls  # irregular -> "go"
    # Symmetric: stored-side 'attend' reaches query-side 'visit'.
    assert canonicalize_verb("visit") in expand_predicate_class(canonicalize_verb("attend"))
    # The classes stay disjoint: visitation never bleeds into spend.
    assert canonicalize_verb("spend") not in cls


def test_predicate_class_unrelated_verb_expands_to_nothing() -> None:
    from server.memory.domain.search_text import canonicalize_verb

    assert expand_predicate_class(canonicalize_verb("dance")) == set()
    assert expand_predicate_class("") == set()


@pytest.mark.asyncio
async def test_aggregate_predicate_in_list_includes_class_verbs() -> None:
    """With no synonym set given, the IN-list must still carry the
    full predicate class, so a 'spend' query matches 'acquir' rows."""
    from server.memory.domain.search_text import canonicalize_verb

    ch = _GrabCH([[{"cnt": 0}]])
    out = await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        predicate="spent",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert out is None
    sql, params = ch.calls[0]
    assert "predicate IN {verbs:Array(String)}" in sql
    assert set(params["verbs"]) == {canonicalize_verb("spend")} | expand_predicate_class(
        canonicalize_verb("spend")
    )
    verbs = set(params["verbs"])
    assert canonicalize_verb("acquire") in verbs
    assert canonicalize_verb("buy") in verbs


@pytest.mark.asyncio
async def test_aggregate_predicate_in_list_is_the_given_verbs_and_the_class() -> None:
    """The caller's synonym set is bound with the predicate class beside it."""
    from server.memory.domain.search_text import canonicalize_verb

    spend = canonicalize_verb("spend")
    ch = _GrabCH([[{"cnt": 0}]])
    await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        predicate="spent",
        verbs=[spend, "splurg"],
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    _sql, params = ch.calls[0]
    assert set(params["verbs"]) == {spend, "splurg"} | expand_predicate_class(spend)


# ----------------------------------------------------------------------
# Write leg — write_derived_facts
# ----------------------------------------------------------------------

# The ids of two memory rows the entries of a write wrote.
_ROW_ID = "00000000-0000-0000-0000-0000000000e1"
_OTHER_ROW_ID = "00000000-0000-0000-0000-0000000000e2"


class _InsertCH:
    """Captures insert(table, rows, settings)."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def insert(self, table, rows, settings=None):
        self.inserts.append((table, rows, settings or {}))


def _input_with_derived(derived: list[dict[str, Any]]) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(
        org="dev",
        namespace="ns",
        agent="a",
        user_id="alice",
        session_id="s1",
        entries=[_BulkSetEntry(memory_key="k1", value="v", derived=derived)],
    )


async def _write_rows(derived: list[dict[str, Any]], **entry_over) -> list[dict[str, Any]]:
    from server.memory.app.triple_projections import write_derived_facts

    inp = _input_with_derived(derived)
    if entry_over:
        inp.entries[0] = inp.entries[0].model_copy(update=entry_over)
    ch = _InsertCH()
    await write_derived_facts(inp, [_BulkSetResult(memory_key="k1", version=0)], ch=ch)
    if not ch.inserts:
        return []
    table, rows, _ = ch.inserts[0]
    assert table == "loom.derived_facts"
    return rows


@pytest.mark.asyncio
async def test_write_canonicalizes_category_and_predicate() -> None:
    rows = await _write_rows(
        [
            {
                "predicate": "bought",
                "object": "trek bike",
                "category": "Bikes",
                "numeric_value": "540",
                "unit": "USD",
                "occurred_at": "2023-05-01",
            },
        ]
    )
    assert len(rows) == 1
    r = rows[0]
    assert r["category"] == "bike"  # canonical_entity_text singularizes
    assert r["predicate"] == "buy"  # canonicalize_verb (irregular)
    assert r["subject"] == "user"  # default
    assert r["numeric_value"] == 540.0  # str coerced to float
    assert r["memory_key"] == "k1"
    assert r["user_id"] == "alice"


@pytest.mark.asyncio
async def test_write_stamps_each_fact_with_the_hash_of_the_row_its_entry_wrote() -> None:
    """Each fact carries the content hash of the memory row its entry wrote, which a
    redaction of that text deletes it by. An entry's facts share its hash, and a result
    that names no row (no id, no version or neither) stamps none: an operand stated
    beside no stored text."""
    from server.memory.app.triple_projections import write_derived_facts

    operands = [{"predicate": "buy", "object": o} for o in ("bike", "helmet")]
    inp = _input_with_derived(operands)
    for key in ("k2", "k3", "k4", "k5"):
        value = {"text": key}  # an object, hashed as its row is
        inp.entries.append(_BulkSetEntry(memory_key=key, value=value, derived=operands[:1]))
    results = [
        _BulkSetResult(memory_key="k1", version=11, memory_id=_ROW_ID),
        _BulkSetResult(memory_key="k2", version=12, memory_id=_OTHER_ROW_ID),
        _BulkSetResult(memory_key="k3", version=0),
        _BulkSetResult(memory_key="k4", version=0, memory_id=_ROW_ID),
        _BulkSetResult(memory_key="k5", version=13),
    ]
    ch = _InsertCH()
    await write_derived_facts(inp, results, ch=ch)
    [(_table, rows, _settings)] = ch.inserts
    assert [(r["memory_key"], r["object"], r["content_sha256"]) for r in rows] == [
        ("k1", "bike", sha256_value("v")),
        ("k1", "helmet", sha256_value("v")),
        ("k2", "bike", sha256_value({"text": "k2"})),
        ("k3", "bike", ""),
        ("k4", "bike", ""),
        ("k5", "bike", ""),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_written_fact_reads_back_with_every_column(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row the writer inserts is stored whole in `loom.derived_facts`, under the
    content hash of its memory row. Fails when the insert names a column the table lacks
    or leaves one of the table's columns to its default."""
    from server.memory.app import triple_projections

    monkeypatch.setattr(triple_projections, "naive_utc_now", lambda: datetime(2024, 3, 4, 5, 6, 7))
    ch = KeptCH(tmp_path, ddl("derived_facts"))
    operand = {
        "subject": "Alice",
        "predicate": "bought",
        "object": "trek bike",
        "category": "Bikes",
        "numeric_value": "540",
        "unit": "USD",
        "occurred_at": "2023-05-01",
    }
    inp = _input_with_derived([operand])
    inp.entries[0] = inp.entries[0].model_copy(update={"confidence": 0.5})
    await triple_projections.write_derived_facts(
        inp, [_BulkSetResult(memory_key="k1", version=7, memory_id=_ROW_ID)], ch=ch
    )
    [stored] = await ch.query_all("SELECT * FROM loom.derived_facts")
    assert stored == {
        "org": "dev",
        "namespace": "ns",
        "agent": "a",
        "user_id": "alice",
        "memory_key": "k1",
        "subject": "alice",
        "predicate": "buy",
        "object": "trek bike",
        "category": "bike",
        "numeric_value": 540.0,
        "unit": "USD",
        "occurred_at": datetime(2023, 5, 1),
        "session_id": "s1",
        "confidence": 0.5,
        "created_at": datetime(2024, 3, 4, 5, 6, 7),
        "content_sha256": sha256_value("v"),
    }


@pytest.mark.asyncio
async def test_a_bulk_write_stamps_each_fact_with_the_hash_its_memory_row_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.bulk_set` builds an entry's memory row and its facts from the same entry.
    Each fact carries the `content_sha256` its row is stored with, for a text value and
    for an object, and an entry that restates the stored row unchanged writes neither.
    Fails when the fact writer hashes a value another way than the row builder: a
    redaction of the row's text then finds none of the facts stated beside it."""
    from server.memory.app import bulk_set, triple_projections
    from server.memory.app.extract import handler
    from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs

    repeated = "The pump cost 25."
    held = {"memory_key": "pump", "memory_id": _ROW_ID, "content_sha256": sha256_value(repeated)}
    ch = StubCH(lookup_rows=[held])
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    monkeypatch.setattr(bulk_set, "write_derived_facts", triple_projections.write_derived_facts)

    def entry(key: str, value: Any, bought: str) -> _BulkSetEntry:
        operand = {"predicate": "bought", "object": bought, "category": "gear"}
        return _BulkSetEntry(memory_key=key, value=value, derived=[operand])

    await handler.handle_memory_bulk_set(
        MemoryBulkSetInput(
            org="test",
            namespace="personal",
            agent="cursor",
            user_id="u",
            session_id="s",
            entries=[
                entry("bike", "I bought a Trek bike.", "trek bike"),
                entry("trip", {"by": "ferry", "cost": 30}, "ferry ticket"),
                entry("pump", repeated, "pump"),
            ],
        )
    )

    rows = {r["memory_key"]: r["content_sha256"] for r in ch.rows_for("loom.memory")}
    assert sorted(rows) == ["bike", "trip"]
    facts = ch.rows_for("loom.derived_facts")
    assert [(f["memory_key"], f["object"]) for f in facts] == [
        ("bike", "trek bike"),
        ("trip", "ferry ticket"),
    ]
    assert [f["content_sha256"] for f in facts] == [rows["bike"], rows["trip"]]
    assert all(len(sha) == 64 for sha in rows.values())


@pytest.mark.asyncio
async def test_write_bad_numeric_coerces_to_none() -> None:
    rows = await _write_rows(
        [
            {"predicate": "spend", "object": "gear", "numeric_value": "not-a-number"},
        ]
    )
    assert rows[0]["numeric_value"] is None


@pytest.mark.asyncio
async def test_write_occurred_at_falls_back_to_temporal_anchor() -> None:
    rows = await _write_rows(
        [{"predicate": "visit", "object": "clinic"}],  # no occurred_at on the operand
        temporal_anchor="2024-02-10",
    )
    assert rows[0]["occurred_at"] is not None
    assert str(rows[0]["occurred_at"]).startswith("2024-02-10")


@pytest.mark.asyncio
async def test_write_empty_derived_inserts_nothing() -> None:
    from server.memory.app.triple_projections import write_derived_facts

    inp = _input_with_derived([])
    ch = _InsertCH()
    await write_derived_facts(inp, [_BulkSetResult(memory_key="k1", version=0)], ch=ch)
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_write_caps_at_the_extractor_cap_per_memory() -> None:
    from server.memory.app.extract import MAX_DERIVED_PER_FACT

    derived = [{"predicate": "buy", "object": f"item{i}", "numeric_value": i} for i in range(20)]
    rows = await _write_rows(derived)
    assert len(rows) == MAX_DERIVED_PER_FACT  # writer cap == extractor cap (12)


@pytest.mark.asyncio
async def test_write_drops_rows_with_too_short_predicate() -> None:
    # predicate canonicalizes to <2 chars or object empty → skipped
    rows = await _write_rows(
        [
            {"predicate": "a", "object": "x"},  # predicate too short
            {"predicate": "buy", "object": ""},  # object empty
            {"predicate": "buy", "object": "valid"},  # kept
        ]
    )
    assert len(rows) == 1
    assert rows[0]["object"] == "valid"


@pytest.mark.asyncio
async def test_write_keeps_every_operand_the_extractor_can_emit() -> None:
    """The extractor emits up to MAX_DERIVED_PER_FACT operands; the writer
    kept 8, so operands 9-12 of every fact vanished without a trace."""
    from server.memory.app.extract import MAX_DERIVED_PER_FACT

    assert MAX_DERIVED_PER_FACT == 12
    derived = [
        {"predicate": "buy", "object": f"item{i}", "numeric_value": i}
        for i in range(MAX_DERIVED_PER_FACT)
    ]
    rows = await _write_rows(derived)
    assert len(rows) == MAX_DERIVED_PER_FACT
    assert {r["object"] for r in rows} == {f"item{i}" for i in range(MAX_DERIVED_PER_FACT)}


@pytest.mark.asyncio
async def test_aggregate_is_bounded_by_the_read_identity() -> None:
    """A read-scoped caller's COUNT/SUM spans only its own rows: the same
    agent / user / session bounds the fact leg's `_build_where` applies."""
    sql, params = await _agg_where(
        agent="bot", user_id="u1", session_id="s1", session_ids=["s1", "s2"]
    )
    for clause in (
        "agent = {agent:String}",
        "user_id = {user_id:String}",
        "session_id = {session_id:String}",
        "session_id IN {session_ids:Array(String)}",
    ):
        assert clause in sql
    assert (params["agent"], params["user_id"], params["session_id"]) == ("bot", "u1", "s1")
    assert params["session_ids"] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_aggregate_without_identity_reads_the_namespace() -> None:
    sql, params = await _agg_where(agent="*")
    assert "agent =" not in sql and "user_id =" not in sql and "session_id =" not in sql
    assert "session_id IN {" not in sql
    # `ls_t0`: the liveness test's namespace condition over loom.memory (`label_scope`)
    assert set(params) == {"org", "ns", "subject", "ls_t0"}


@pytest.mark.asyncio
async def test_both_statements_keep_only_operands_of_a_memory_that_holds_facts() -> None:
    """Fails when the scalars or the item list read loom.derived_facts without the
    liveness test, when that test reads another org or namespace, or when it reads
    loom.memory beyond the matched operands' keys."""
    from server.memory.domain.temporal_sql import GRAPH_HOLDER_SQL

    ch = _GrabCH([[{"cnt": 1, "s": 2.0, "a": 2.0}], [{"object": "tea", "numeric_value": 2.0}]])
    out = await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        category="drinks",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert out is not None and out["count"] == 1
    matched = (
        "org = {org:String} AND namespace = {ns:String} AND subject = {subject:String} "
        "AND (category = {category:String} OR "
        "hasAny(splitByChar(' ', category), {cat_tokens:Array(String)}))"
    )
    live = (
        " AND (agent, user_id, session_id, memory_key) IN ("
        "SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL "
        "WHERE org = {org:String} AND (namespace = {ls_t0:String}) "
        "AND (agent, user_id, session_id, memory_key) IN ("
        "SELECT agent, user_id, session_id, memory_key "
        f"FROM loom.derived_facts WHERE {matched}) AND {GRAPH_HOLDER_SQL})"
    )
    assert len(ch.calls) == 2
    for sql, params in ch.calls:
        assert f"FROM loom.derived_facts WHERE {matched}{live}" in sql
        assert sql.endswith(" SETTINGS use_skip_indexes = 0")
        assert (params["org"], params["ns"], params["ls_t0"]) == ("dev", "ns", "ns")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("classes", "served"),
    [
        (["asserted", "extracted"], ""),
        (["asserted", "external"], "external"),
        (["external", "imported"], "imported"),
        (["asserted", ""], "imported"),
    ],
)
async def test_the_aggregate_names_the_strictest_class_of_the_memories_it_counts(
    classes: list[str], served: str
) -> None:
    """The scalars' statement reads the classes of the live memories whose operands it
    counts, under the same test as the operands, so the items' text takes the strictest;
    a memory that names no class counts as copied."""
    ch = _GrabCH([[{"cnt": 1, "s": 2.0, "source_classes": classes}], [{"object": "tea"}]])
    out = await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        category="drinks",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert out is not None and out["source_class"] == served
    sql, _ = ch.calls[0]
    live = sql.removesuffix(") SETTINGS use_skip_indexes = 0").split(
        " AND (agent, user_id, session_id, memory_key) IN (SELECT agent, user_id, session_id, "
        "memory_key FROM loom.memory FINAL "
    )[-1]
    assert f"(SELECT groupUniqArray(source_class) FROM loom.memory FINAL {live}) AS " in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("probation", [True, False])
async def test_only_a_read_for_memory_ask_leaves_out_a_memory_on_probation(
    probation: bool,
) -> None:
    """Fails when a read for memory.ask's pool counts the operands of an external memory
    nobody attested, or names its class, or when any other read leaves them out."""
    ch = _GrabCH([[{"cnt": 1, "s": 2.0, "source_classes": ["asserted"]}], [{"object": "tea"}]])
    await ms.fetch_derived_aggregate(
        ch,
        org="dev",
        namespace="ns",
        category="drinks",
        probation=probation,
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    held = f" AND NOT {probationary_sql()})"
    scalars, items = (sql for sql, _ in ch.calls)
    # The operands' test and the classes' scalar, then the items' operands.
    assert (scalars.count(held), items.count(held)) == ((2, 1) if probation else (0, 0))


def _memory(key: str, source_class: str, attested_sha: str = "") -> list[str]:
    """A live memory of `source_class` whose text hashes to 'abc', attested to bind
    `attested_sha` ('' for nobody), and one operand of it: a drink, of 2."""
    by = "reviewer" if attested_sha else ""
    return [
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, status, version, source_class, content_sha256, verified_by, "
        f"verified_sha256) VALUES ('o', 'n', 'a', '-', '-', '{key}', 'semantic', 'v', "
        f"'active', 1, '{source_class}', 'abc', '{by}', '{attested_sha}')",
        "INSERT INTO loom.derived_facts (org, namespace, agent, user_id, session_id, "
        "memory_key, subject, predicate, object, category, numeric_value) VALUES ('o', 'n', "
        f"'a', '-', '-', '{key}', 'user', 'drink', 'tea of {key}', 'drink', 2)",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attested_sha", "probation", "count", "served"),
    [
        ("", True, 1, ""),  # memory.ask's read: the external memory is on probation
        ("old", True, 1, ""),  # attested, but not its text as it is now
        ("abc", True, 2, "external"),
        ("", False, 2, "external"),  # a memory.search read counts it, and names it
    ],
)
async def test_an_aggregate_for_memory_ask_counts_no_memory_on_probation(
    attested_sha: str, probation: bool, count: int, served: str
) -> None:
    """An asserted memory and an external one, each with one operand. Fails when the read
    for memory.ask's pool counts the external one's operand, or lists it, while nobody
    attested its text, or leaves it out once somebody did or for another read, or when a
    listed item does not name the memory its operand was read from."""
    ch = LocalCH(
        ddl("memory"),
        ddl("derived_facts"),
        *_memory("tea", "asserted"),
        *_memory("fetched_tea", "external", attested_sha),
    )
    out = await ms.fetch_derived_aggregate(
        ch,
        org="o",
        namespace="n",
        agent="a",
        category="drinks",
        probation=probation,
        session_id=None,
        session_ids=[],
        run_id=None,
        user_id=None,
    )
    assert out is not None
    assert (out["count"], out["sum"], out["source_class"]) == (count, 2.0 * count, served)
    assert sorted(i["memory_key"] for i in out["items"]) == sorted(["tea", "fetched_tea"][:count])
