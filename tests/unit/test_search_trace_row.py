"""Unit: the loom.search_trace_log row builder (recall telemetry).

The write path is fire-and-forget against ClickHouse; the interesting logic is
building the row from the search input/output, which is pure and tested here.

The `query` column carries text a person typed, so it is gated on the same
per-namespace consent that decides whether prompt text reaches Langfuse. Tests
that expect a query in the row therefore have to declare that consent, exactly
as a real request does.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.telemetry import (
    _build_query_node_row,
    _build_trace_row,
    _schedule_exposure,
)
from server.observability import genai


@pytest.fixture
def _consented():
    """A request whose namespace has opted into text capture."""
    genai.set_identity(org="o", namespace="ns", capture_level="all")
    yield
    genai.set_identity()


def test_build_trace_row_captures_query_keys_scores_and_signals(_consented):
    inp = MemorySearchInput(
        org="o",
        namespace="ns",
        agent="a",
        query="how to X",
        top_k=3,
        run_id="r1",
    )
    out = SimpleNamespace(
        results=[
            SimpleNamespace(memory_key="k1", rank_score=0.9),
            SimpleNamespace(memory_key="k2", rank_score=0.4),
        ],
        abstain=True,
        retrieval_risk="high",
    )
    emb = SimpleNamespace(model_name="text-embedding-3-large")

    row = _build_trace_row(inp, out, emb, 123)

    assert row["org"] == "o"
    assert row["namespace"] == "ns"
    assert row["agent"] == "a"
    assert row["query"] == "how to X"
    assert row["returned_keys"] == ["k1", "k2"]
    assert row["returned_scores"] == [0.9, 0.4]
    assert row["returned_rows"] == [("", ""), ("", "")]
    assert row["top_k"] == 3
    assert row["result_count"] == 2
    assert row["abstain"] == 1
    assert row["retrieval_risk"] == "high"
    assert row["embedding_model"] == "text-embedding-3-large"
    assert row["latency_ms"] == 123
    assert row["run_id"] == "r1"
    # Outside a transport request the op falls back to the
    # handler's own name; a stamped request labels the row with its op.
    assert row["operation"] == "memory.search"


def test_no_row_filed_in_the_team_names_a_private_note(monkeypatch, _consented):
    """An `all_mine` search ranks the caller's own notes among the team's rows."""
    from server.memory.app import exposure_ledger

    exposed: list[list[str]] = []
    monkeypatch.setattr(exposure_ledger, "record_exposure", lambda **kw: exposed.append(kw["keys"]))
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="how to X", top_k=3)
    rule = SimpleNamespace(memory_key="rule", rank_score=0.9)
    note = SimpleNamespace(memory_key="note", rank_score=0.8, private=True, namespace="personal-a")
    out = SimpleNamespace(results=[rule, note], abstain=False, retrieval_risk="low")
    emb = SimpleNamespace(model_name="m")

    row = _build_trace_row(inp, out, emb, 1)
    assert (row["returned_keys"], row["returned_scores"], row["result_count"]) == (
        ["rule"],
        [0.9],
        1,
    )
    node = _build_query_node_row(inp, out, emb, [0.1])
    assert node is not None and "note" not in str(node)
    _schedule_exposure(inp, out.results)
    assert exposed == [["rule"]]
    # A search of the caller's own namespace names it: the row is filed there.
    at_home = inp.model_copy(update={"namespace": "personal-a"})
    assert _build_trace_row(at_home, out, emb, 1)["returned_keys"] == ["rule", "note"]


def test_the_trace_row_names_the_row_each_key_came_from():
    """Fails when a key's entry in `returned_rows` names another row than the one its hit
    came from, or sits at another place than the key: the memory id the head read found,
    with the namespace the row is stored in (a labelled row's derived shadow); the
    namespace alone where the search read no id; another target's name for a hit of a row
    stored there; nothing where the leg read no namespace."""
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=5)
    hits = [
        SimpleNamespace(
            memory_key="k1", rank_score=0.9, row_namespace="ns~derived", _memory_id="id-1"
        ),
        SimpleNamespace(memory_key="k1", rank_score=0.8, namespace="ns", _memory_id="id-2"),
        SimpleNamespace(memory_key="k2", rank_score=0.7, row_namespace="ns~derived"),
        SimpleNamespace(memory_key="k3", rank_score=0.6, namespace="other"),
        SimpleNamespace(memory_key="chunk:s1:3", rank_score=0.5, namespace="ns"),
    ]
    out = SimpleNamespace(results=hits, abstain=False, retrieval_risk="low")

    row = _build_trace_row(inp, out, SimpleNamespace(model_name="m"), 1)

    assert row["returned_keys"] == ["k1", "k1", "k2", "k3", "chunk:s1:3"]
    assert row["returned_rows"] == [
        ("ns~derived", "id-1"),
        ("ns", "id-2"),
        ("ns~derived", ""),
        ("other", ""),
        ("", ""),
    ]


def _current_state(key: str, namespace: str, identity: tuple[str, str, str]) -> Any:
    """A current-state hit as the leg serves it (`derived.fetch_current_state_observation`:
    no id, the identity, stored namespace and key of the row it quotes) and the summary
    converter puts it on the wire (`assemble._summary_hit_to_wire`)."""
    from server.memory.app.search.assemble import _summary_hit_to_wire
    from server.memory.domain.search_types import SearchHit

    leg = SearchHit(
        memory_key=f"observation:{key}",
        memory_type="semantic",
        content_excerpt=f"current {key} = x",
        distance=0.5,
        rank_score=0.5,
        source="observation",
        derived_from=[key],
        identity=identity,
        row_namespace=namespace,
    )
    return _summary_hit_to_wire("ns", leg)


@pytest.mark.asyncio
async def test_a_current_state_hit_names_the_row_it_quotes_before_the_insert(monkeypatch):
    """Fails when a current-state hit's `returned_rows` entry names no id: the leg reads
    `loom.memory_embeddings`, which holds none, so every read of the trace would judge the
    hit as naming no row, and a labelled reader would lose it. The ids of the live heads of
    every such hit of the search are read by identity in one statement after the answer,
    before the insert; a hit whose head is not found stays unnamed, and so does every hit
    when the read fails."""
    import asyncio

    from server.memory.app.search import telemetry
    from server.memory.store import reads
    from server.settings import settings

    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=5)
    hits = [
        _current_state("city", "ns~derived", ("a", "u1", "-")),
        SimpleNamespace(memory_key="k1", rank_score=0.9, namespace="ns", _memory_id="id-1"),
        _current_state("gone", "ns", ("a", "-", "-")),
    ]
    out = SimpleNamespace(results=hits, abstain=False, retrieval_risk="low")
    asked: list[list[tuple[str, ...]]] = []
    fail = False

    async def live_ids(keys):
        asked.append(list(keys))
        if fail:
            raise RuntimeError("down")
        return {("o", "ns~derived", "a", "u1", "-", "city"): "id-city"}

    inserted: list[dict] = []

    class _CH:
        async def insert(self, table, rows, **_kw):
            inserted.extend(rows)

    monkeypatch.setattr(reads, "live_ids_by_identity_keys", live_ids)
    monkeypatch.setattr(telemetry, "get_client", lambda: _CH())
    monkeypatch.setattr(settings, "search_trace_log_enabled", True)
    monkeypatch.setattr(settings, "memory_query_nodes_enabled", False)
    for fail in (False, True):
        inserted.clear()
        telemetry._schedule_trace_log(inp, out, SimpleNamespace(model_name="m"), 1)
        for _ in range(10):
            await asyncio.sleep(0)
        (row,) = inserted
        named = "" if fail else "id-city"
        assert row["returned_rows"] == [("ns~derived", named), ("ns", "id-1"), ("ns", "")]
    quoted = [("o", "ns", "a", "-", "-", "gone"), ("o", "ns~derived", "a", "u1", "-", "city")]
    assert asked == [quoted, quoted]


def test_build_trace_row_defaults_on_empty():
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=5)
    out = SimpleNamespace(results=[], abstain=False, retrieval_risk="low")
    emb = SimpleNamespace(model_name="m")

    row = _build_trace_row(inp, out, emb, 0)

    assert row["returned_keys"] == []
    assert row["returned_scores"] == []
    assert row["returned_rows"] == []
    assert row["result_count"] == 0
    assert row["abstain"] == 0
    assert row["run_id"] == "-"  # run_id defaults to sentinel when unset


def _row(query: str = "what did I say about postgres"):
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query=query, top_k=2)
    out = SimpleNamespace(
        results=[SimpleNamespace(memory_key="k1", rank_score=0.7)],
        abstain=False,
        retrieval_risk="low",
    )
    return _build_trace_row(inp, out, SimpleNamespace(model_name="m"), 42)


@pytest.mark.parametrize("level", ["query", "all"])
def test_query_is_logged_when_the_namespace_consented(level):
    genai.set_identity(org="o", namespace="ns", capture_level=level)
    try:
        assert _row()["query"] == "what did I say about postgres"
    finally:
        genai.set_identity()


def test_query_is_blanked_when_consent_is_off():
    """`off` must reach loom's own trace log, not only Langfuse.

    With `LOOM_SEARCH_TRACE_LOG_ENABLED` as the only check, a namespace that
    explicitly declined text capture would still have every search phrase
    written to loom.search_trace_log: two sinks for the same text, one consent
    answer, and only one of them honouring it.
    """
    genai.set_identity(org="o", namespace="ns", capture_level="off")
    try:
        assert _row()["query"] == ""
    finally:
        genai.set_identity()


def test_declining_text_still_keeps_the_quality_signal():
    """Consent must cost text, not observability.

    Recall, abstain rate and latency carry no user content. Dropping them along
    with the query would make declining also mean "no quality data", which is
    what pressures an operator into refusing the privacy setting.
    """
    genai.set_identity(org="o", namespace="ns", capture_level="off")
    try:
        row = _row()
    finally:
        genai.set_identity()
    assert row["returned_keys"] == ["k1"]
    assert row["returned_scores"] == [0.7]
    assert row["result_count"] == 1
    assert row["latency_ms"] == 42
    assert row["retrieval_risk"] == "low"


def test_no_identity_at_all_fails_closed():
    """A worker or CLI path with no resolved consent must not log the query."""
    genai.set_identity()
    assert _row()["query"] == ""


def test_server_default_is_off():
    """The operator default is no text capture; 'query' is a deliberate opt-in.

    A "query" default would record a phrase a person typed for every
    namespace that had never been asked the question.
    """
    from server.settings import Settings

    assert Settings().langfuse_capture_io_level == "off"


def test_build_trace_row_carries_the_request_shape_digest(_consented):
    """Same query + same shape = same request;
    the digest covers modes, limits, flags and filters, never the text."""
    from server.memory.app.search.telemetry import search_shape_sha256

    base = MemorySearchInput(org="o", namespace="ns", agent="a", query="how to X", top_k=3)
    same_text_other_shape = MemorySearchInput(
        org="o",
        namespace="ns",
        agent="a",
        query="how to X",
        top_k=7,
        tags=["ci"],
    )
    other_text_same_shape = MemorySearchInput(
        org="o", namespace="ns", agent="a", query="Y", top_k=3
    )
    other_identity = MemorySearchInput(
        org="o2", namespace="ns2", agent="b", query="how to X", top_k=3
    )
    row = _build_trace_row(base, SimpleNamespace(results=[]), SimpleNamespace(model_name="m"), 1)
    assert len(row["shape_sha256"]) == 64
    assert row["shape_sha256"] == search_shape_sha256(base)
    assert search_shape_sha256(base) != search_shape_sha256(same_text_other_shape)
    assert search_shape_sha256(base) == search_shape_sha256(other_text_same_shape)
    assert search_shape_sha256(base) == search_shape_sha256(
        other_identity
    )  # identity has its own columns


def test_shape_digest_ignores_defaults_and_field_order():
    from server.memory.app.search.telemetry import search_shape_sha256

    explicit_default = MemorySearchInput(
        org="o",
        namespace="ns",
        agent="a",
        query="q",
        top_k=5,
        scope="private",
        alpha=0.5,
    )
    implicit = MemorySearchInput(org="o", namespace="ns", agent="a", query="q")
    assert search_shape_sha256(explicit_default) == search_shape_sha256(implicit)
    tagged_a = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", tags=["x", "y"])
    tagged_b = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", tags=["y", "x"])
    assert search_shape_sha256(tagged_a) != search_shape_sha256(
        tagged_b
    )  # tag order is a filter difference


def test_build_trace_row_persists_the_stage_partition_and_the_loop_lag(_consented):
    """`retrieval_work.stage_ms` lands as Map(String, UInt32)
    (whole milliseconds, `total` kept so the partition is checkable in SQL)
    and `loop_lag_ms` as a float, beside latency_ms."""
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=3)
    out = SimpleNamespace(
        results=[],
        abstain=False,
        retrieval_risk="low",
        retrieval_work={
            "loop_lag_ms": 0.03,
            "stage_ms": {"plan": 12.4, "embed": 130.6, "vector_legs": 79.5, "total": 222.5},
            "llm_calls_total": 1,
        },
    )
    row = _build_trace_row(inp, out, SimpleNamespace(model_name="m"), 223)
    assert row["stage_ms"] == {"plan": 12, "embed": 131, "vector_legs": 80, "total": 222}
    assert all(isinstance(v, int) for v in row["stage_ms"].values())
    assert row["loop_lag_ms"] == 0.03
    assert row["latency_ms"] == 223


def test_trace_row_without_attribution_writes_an_empty_map_and_zero_lag(_consented):
    """A fallback output with no retrieval_work, or one of an odd shape, must
    still produce a row: the columns default, the write never fails."""
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=3)
    emb = SimpleNamespace(model_name="m")
    bare = _build_trace_row(inp, SimpleNamespace(results=[]), emb, 1)
    assert bare["stage_ms"] == {} and bare["loop_lag_ms"] == 0.0
    odd = _build_trace_row(
        inp,
        SimpleNamespace(results=[], retrieval_work={"stage_ms": "nope", "loop_lag_ms": True}),
        emb,
        1,
    )
    assert odd["stage_ms"] == {} and odd["loop_lag_ms"] == 0.0
    negative = _build_trace_row(
        inp,
        SimpleNamespace(results=[], retrieval_work={"stage_ms": {"plan": -1, "embed": 2}}),
        emb,
        1,
    )
    assert negative["stage_ms"] == {"embed": 2}


def test_build_trace_row_labels_the_callers_operation():
    """Memory.ask / context.pack / the MCP search tool share
    this handler; the row names the op the caller actually invoked."""
    genai.set_identity(org="o", namespace="ns", capture_level="off", operation="memory.ask")
    try:
        inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=1)
        out = SimpleNamespace(results=[], abstain=False, retrieval_risk="low")
        row = _build_trace_row(inp, out, SimpleNamespace(model_name="m"), 1)
    finally:
        genai.set_identity()
    assert row["operation"] == "memory.ask"
    assert row["query"] == ""  # consent off: the wording stays out


def test_build_trace_row_takes_the_transport_bound_run_label():
    """A read labelled with a run through the transport
    (X-Loom-Run-Id / the SDK's ambient run) lands in the trace under that
    run; a body run_id still wins; neither → '-'."""
    from server.observability.run_context import reset_ledger_run, set_ledger_run

    out = SimpleNamespace(results=[], abstain=False, retrieval_risk="low")
    emb = SimpleNamespace(model_name="m")
    tok = set_ledger_run("run-from-header")
    try:
        row = _build_trace_row(
            MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=1), out, emb, 1
        )
        assert row["run_id"] == "run-from-header"
        row = _build_trace_row(
            MemorySearchInput(
                org="o", namespace="ns", agent="a", query="q", top_k=1, run_id="body"
            ),
            out,
            emb,
            1,
        )
        assert row["run_id"] == "body"
    finally:
        reset_ledger_run(tok)
    row = _build_trace_row(
        MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=1), out, emb, 1
    )
    assert row["run_id"] == "-"


@pytest.mark.parametrize(("composed", "stored"), [("", "asserted"), ("external", "external")])
def test_the_trace_row_stores_the_class_of_its_query(composed, stored):
    """A caller's query is its own; a query Loom composed from records names their class,
    which memory.search_trace_log fences when it is copied."""
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="q", top_k=2)
    if composed:
        inp = inp.model_copy(update={"_query_class": composed})
    out = SimpleNamespace(results=[], abstain=False, retrieval_risk="low")
    assert _build_trace_row(inp, out, SimpleNamespace(model_name="m"), 1)["source_class"] == stored


@pytest.mark.parametrize(
    ("composed", "storable", "kept"),
    [
        ("", False, True),
        ("derived", False, False),
        ("external", False, False),
        ("derived", True, True),
    ],
)
def test_a_composed_query_keeps_its_text_only_when_no_rolling_copy_lent_it(
    _consented, composed, storable, kept
):
    """A query Loom composed from records that may hold a rolling copy's words is stored
    as not captured: the trace row keeps its keys, scores and class with an empty query,
    and no query node is written, since both would keep the words past the copy's window.
    A caller's own query, and a composed one whose composer read its records as no copy
    that may be rolling, keep their text. Fails when a composed query is written whatever
    its records."""
    inp = MemorySearchInput(org="o", namespace="ns", agent="a", query="Robin Doe: where?", top_k=2)
    inp = inp.model_copy(update={"_query_class": composed, "_query_storable": storable})
    out = SimpleNamespace(
        results=[SimpleNamespace(memory_key="k1", rank_score=0.7)],
        abstain=False,
        retrieval_risk="low",
    )
    emb = SimpleNamespace(model_name="m")
    row = _build_trace_row(inp, out, emb, 1)
    assert row["query"] == ("Robin Doe: where?" if kept else "")
    assert (row["returned_keys"], row["returned_scores"], row["result_count"]) == (["k1"], [0.7], 1)
    assert row["source_class"] == (composed or "asserted")
    node = _build_query_node_row(inp, out, emb, [0.1])
    assert (node is not None) is kept


@pytest.mark.parametrize(
    ("composed", "storable", "stored"),
    [("", False, "asserted"), ("imported", False, "imported"), ("derived", True, "derived")],
)
async def test_a_composed_query_s_class_reaches_the_row_its_search_pass_logs(
    monkeypatch: pytest.MonkeyPatch, composed: str, storable: bool, stored: str
) -> None:
    """The class a composed search is sent with, and whether its records may hold a
    rolling copy's words, ride every copy the search pass makes of its input
    (`_resolve_search_input`, `_plan_retrieval`, `_resolve_rerank_endpoint`) into the row
    `_finish_search_output` logs. Fails when one of them builds the input again without
    its private attributes, which logs the query as the caller's own."""
    from server.memory.app.search import handle_memory_search, output
    from tests.unit.memory_search_fakes import install_search_fakes

    install_search_fakes(monkeypatch)
    logged: list[tuple[str, bool]] = []

    def schedule(input: MemorySearchInput, out: object, embedder: object, ms: int, **_: object):
        row = _build_trace_row(input, out, embedder, ms)
        logged.append((row["source_class"], input._query_storable))

    monkeypatch.setattr(output, "_schedule_trace_log", schedule)
    inp = MemorySearchInput(
        org="o",
        namespace="ns",
        agent="a",
        query="what is my favorite color",
        namespace_scope="this",
        top_k=5,
        auto_touch=False,
    )
    if composed:
        inp = inp.model_copy(update={"_query_class": composed, "_query_storable": storable})
    await handle_memory_search(inp)
    assert logged and set(logged) == {(stored, storable)}
