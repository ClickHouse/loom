"""The decision filters of `decision.precedents` and `memory.list`: who owns or made a
decision, its origin and when it was said (`server/memory/domain/decision_filters.py`,
`server/memory/app/decision_filters.py`). A person filter takes a person address or an
email and refuses a name by its form alone; a person with no keys filters to no decision;
an origin is read from the decision's live and kept lineage edges, never from a tag."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.core.errors import DateRangeEmptyError, ValidationError
from server.knowledge.domain.date_range import DateRange
from server.memory.api.models_crud import MemoryListInput, MemoryListOutput
from server.memory.api.models_decision import DecisionPrecedentsInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import decision_filters as app_filters
from server.memory.domain.decision_filters import (
    RECORDED,
    DecisionFilter,
    edge_keys_sql,
    filter_of,
    filter_sql,
    person_form,
)
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.store import decision_filters as store_filters
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "team"
ADDRESS = "entity:person/ann-lee"
EMAIL = "ann@example.com"
SINCE = datetime(2026, 3, 1, tzinfo=UTC)
UNTIL = datetime(2026, 4, 1, tzinfo=UTC)


# ------------------------------------------------------------------ the value's form


@pytest.mark.parametrize(
    ("value", "form"),
    [
        (ADDRESS, "address"),
        ("Entity:Person/ann-lee", "address"),
        (EMAIL, "email"),
        (" ann@example.com ", "email"),
        ("Ann Lee", None),
        ("ann", None),
        ("entity:person/", None),
        ("ann@example", None),
    ],
)
def test_a_person_filter_is_an_address_or_an_email(value: str, form: str | None) -> None:
    assert person_form(value) == form


@pytest.mark.parametrize("field", ["owner", "decision_maker"])
def test_a_plain_name_is_refused_naming_both_forms(field: str) -> None:
    body = MemoryListInput(org=ORG, namespace=NS, agent="*", **{field: "Ann Lee"})
    with pytest.raises(ValidationError) as caught:
        app_filters.refuse_person_forms(body)
    assert caught.value.extra["reason"] == "person_filter_format"
    assert caught.value.extra["field"] == field
    message = str(caught.value)
    assert "entity:<kind>/<key>" in message and "email" in message
    assert "Ann Lee" not in message, "the refusal echoes no person"


@pytest.mark.parametrize("field", ["owner", "decision_maker"])
def test_an_empty_person_filter_fails_the_input_model(field: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        DecisionPrecedentsInput(org=ORG, namespace=NS, query="q", **{field: ""})


def test_an_origin_outside_the_known_ones_fails_the_input_model() -> None:
    with pytest.raises(pydantic.ValidationError):
        MemoryListInput(org=ORG, namespace=NS, agent="*", origin="fax")


# ------------------------------------------------------------------ the filter value


def test_each_person_is_one_group_of_prefixed_tags() -> None:
    f = filter_of({"owner": ["k2", "k1", "k1"], "decision_maker": ["k3"]}, "", None)
    assert f == DecisionFilter(
        tag_groups=(("decision:maker:k3",), ("decision:owner:k1", "decision:owner:k2")),
    )


def test_a_person_with_no_keys_is_a_group_no_row_carries() -> None:
    f = filter_of({"owner": []}, "", None)
    assert f is not None and f.tag_groups == ((),)
    params: dict[str, Any] = {}
    assert filter_sql(f, params, names="1") == ["hasAny(tags, {df_g0:Array(String)})"]
    assert params["df_g0"] == []


def test_no_field_sent_is_no_filter() -> None:
    assert filter_of({}, "", None) is None


def test_a_mined_origin_keeps_rows_among_its_live_and_kept_edges() -> None:
    params: dict[str, Any] = {}
    [clause] = filter_sql(DecisionFilter(origin="chat"), params, names="ns_cond", alias="e")
    assert clause.startswith(
        "(e.namespace, e.agent, e.user_id, e.session_id, e.memory_key) IN (SELECT namespace,"
    )
    assert "FROM loom.decision_sources FINAL" in clause
    assert "state IN ('live', 'kept')" in clause
    assert "agent = 'loom-decisions'" in clause and "ns_cond" in clause
    assert "origin = {df_origin:String}" in clause and params["df_origin"] == "chat"


def test_recorded_keeps_rows_with_no_live_or_kept_edge() -> None:
    params: dict[str, Any] = {}
    [clause] = filter_sql(DecisionFilter(origin=RECORDED), params, names="ns_cond")
    assert clause.startswith("(namespace, agent, user_id, session_id, memory_key) NOT IN (")
    assert "origin =" not in clause and "df_origin" not in params


def test_the_edges_are_the_extractors_rows_of_the_names_read() -> None:
    params: dict[str, Any] = {}
    sql = edge_keys_sql("", params, names="namespace IN {dfk_n:Array(String)}")
    assert "namespace IN {dfk_n:Array(String)}" in sql
    assert "user_id = '-'" in sql and "session_id = '-'" in sql
    assert params == {}


def test_the_window_bounds_valid_at_else_the_write_time() -> None:
    window = DateRange(datetime(2026, 3, 1), datetime(2026, 4, 1))
    params: dict[str, Any] = {}
    parts = filter_sql(DecisionFilter(window=window), params, names="1", alias="m")
    assert parts == [
        "ifNull(m.valid_at, m.created_at) >= {df_since:DateTime}",
        "ifNull(m.valid_at, m.created_at) <= {df_until:DateTime}",
    ]
    assert (params["df_since"], params["df_until"]) == (window.since, window.until)


# ------------------------------------------------------------------ resolving a request


@pytest.mark.asyncio
async def test_an_unidentified_person_filters_to_no_decision() -> None:
    f = await app_filters.resolve_filters(
        ORG, MemoryListInput(org=ORG, namespace=NS, agent="*", owner=EMAIL)
    )
    assert f == DecisionFilter(tag_groups=((),))


@pytest.mark.asyncio
async def test_resolved_keys_become_the_persons_group(monkeypatch: pytest.MonkeyPatch) -> None:
    async def keys(org: str, value: str) -> tuple[str, ...]:
        return {ADDRESS: ("p1",), EMAIL: ("p2", "p3")}[value]

    monkeypatch.setattr(app_filters, "person_keys", keys)
    body = MemoryListInput(
        org=ORG, namespace=NS, agent="*", owner=ADDRESS, decision_maker=EMAIL, origin="meeting"
    )
    f = await app_filters.resolve_filters(ORG, body)
    assert f == DecisionFilter(
        tag_groups=(("decision:maker:p2", "decision:maker:p3"), ("decision:owner:p1",)),
        origin="meeting",
    )


@pytest.mark.asyncio
async def test_until_before_since_is_refused_before_any_read() -> None:
    body = MemoryListInput(org=ORG, namespace=NS, agent="*", since=UNTIL, until=SINCE)
    with pytest.raises(DateRangeEmptyError):
        await app_filters.resolve_filters(ORG, body)


@pytest.mark.asyncio
async def test_a_request_with_no_filter_resolves_to_none() -> None:
    assert (
        await app_filters.resolve_filters(ORG, MemoryListInput(org=ORG, namespace=NS, agent="*"))
        is None
    )


# ------------------------------------------------------------------ memory.list


def test_a_filter_with_no_memory_type_narrows_the_list_to_decisions() -> None:
    applied = app_filters.decisions_only(
        MemoryListInput(org=ORG, namespace=NS, agent="*", origin="chat"), None
    )
    assert applied is not None
    assert applied.model_dump() == {
        "field": "memory_type",
        "requested": None,
        "served": "decision",
        "setting": None,
        "reason": "decision_filters",
    }


def test_a_filter_beside_another_memory_type_is_refused() -> None:
    body = MemoryListInput(org=ORG, namespace=NS, agent="*", memory_type="semantic", since=SINCE)
    with pytest.raises(ValidationError) as caught:
        app_filters.decisions_only(body, body.memory_type)
    assert caught.value.extra["reason"] == "decision_filters_need_decisions"


@pytest.mark.parametrize(
    ("over", "memory_type"), [({}, "semantic"), ({"origin": "chat"}, "decision")]
)
def test_nothing_to_narrow(over: dict[str, Any], memory_type: str) -> None:
    body = MemoryListInput(org=ORG, namespace=NS, agent="*", **over)
    assert app_filters.decisions_only(body, memory_type) is None


def test_applied_is_left_out_when_every_option_was_served_as_sent() -> None:
    assert "applied" not in MemoryListOutput(entries=[], truncated=False).model_dump()


@pytest.mark.asyncio
async def test_the_list_answer_names_the_narrowing(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import query as mq
    from server.memory.app.search import pg_validation

    seen: list[tuple[MemoryListInput, DecisionFilter | None]] = []

    async def listed(inp: MemoryListInput, f: DecisionFilter | None) -> MemoryListOutput:
        seen.append((inp, f))
        return MemoryListOutput(entries=[], truncated=False)

    async def admit(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(mq, "_handle_memory_list", listed)
    monkeypatch.setattr(mq, "_record_read_exposure", lambda *a, **k: None)
    monkeypatch.setattr(pg_validation, "admit", admit)
    out = await mq.handle_memory_list(
        MemoryListInput(org=ORG, namespace=NS, agent="*", origin="email")
    )
    [(inp, f)] = seen
    assert inp.memory_type == "decision" and f == DecisionFilter(origin="email")
    assert [a.model_dump(exclude_none=True) for a in out.applied] == [
        {"field": "memory_type", "served": "decision", "reason": "decision_filters"}
    ]


@pytest.mark.asyncio
async def test_a_list_with_a_plain_name_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import query as mq

    async def unread(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("read before the refusal")

    monkeypatch.setattr(mq, "_handle_memory_list", unread)
    with pytest.raises(ValidationError, match="person address"):
        await mq.handle_memory_list(
            MemoryListInput(org=ORG, namespace=NS, agent="*", owner="Ann Lee")
        )


def test_a_list_at_another_time_refuses_the_filters() -> None:
    from server.core.errors import PastTimeUnsupportedError
    from server.memory.app import past_time_list

    body = MemoryListInput(org=ORG, namespace=NS, agent="*", known_as_of=SINCE, origin="chat")
    with pytest.raises(PastTimeUnsupportedError, match="origin"):
        past_time_list.asked(body)


@pytest.fixture
def list_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    from server.memory import store as memory_repo
    from server.memory.app.query import reset_list_counts_cache

    reset_list_counts_cache()
    seen: dict[str, list[dict[str, Any]]] = {"list": [], "count": []}

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        seen["list"].append(kw)
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen["count"].append(kw)
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    return seen


@pytest.mark.asyncio
async def test_the_filter_reaches_the_page_and_both_counts(
    list_calls: dict[str, list[dict[str, Any]]],
) -> None:
    from server.memory.app.query import _handle_memory_list

    f = DecisionFilter(tag_groups=(("decision:owner:p1",),))
    await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert [c["decision_filter"] for c in list_calls["list"]] == [f]
    assert [c["decision_filter"] for c in list_calls["count"]] == [f, f], "total and today"


@pytest.mark.asyncio
@pytest.mark.parametrize(("origin", "reads"), [("", 2), ("chat", 4)])
async def test_counts_by_origin_are_never_remembered(
    list_calls: dict[str, list[dict[str, Any]]], origin: str, reads: int
) -> None:
    """An edge changes state with no memory write, so the namespace version that keys the
    remembered counts does not move with it."""
    from server.memory.app.query import _handle_memory_list

    f = DecisionFilter(tag_groups=(("decision:owner:p1",),), origin=origin)
    for _ in range(2):
        await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert len(list_calls["count"]) == reads


@pytest.mark.asyncio
async def test_two_filters_on_one_version_are_two_totals(
    list_calls: dict[str, list[dict[str, Any]]],
) -> None:
    from server.memory.app.query import _handle_memory_list

    for key in ("p1", "p2"):
        f = DecisionFilter(tag_groups=((f"decision:owner:{key}",),))
        await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert len(list_calls["count"]) == 4


@pytest.mark.asyncio
async def test_the_store_statement_carries_the_filter() -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    ch = RecordingCH().on("SELECT count() AS n", [{"n": 3}])
    f = DecisionFilter(tag_groups=(("decision:owner:p1",),), origin=RECORDED)
    identity = reads.Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    n = await reads.count_by_namespace(
        identity, scope=WHOLE_NAMESPACE, memory_type="decision", decision_filter=f, ch=ch
    )
    assert n == 3
    [stmt] = ch.statements("SELECT count() AS n")
    assert "hasAny(tags, {df_g0:Array(String)})" in stmt.sql
    assert "memory_key) NOT IN (SELECT namespace, agent" in stmt.sql
    assert "namespace IN {dfk_n:Array(String)}" in stmt.sql
    assert stmt.params["df_g0"] == ["decision:owner:p1"] and stmt.params["dfk_n"] == [NS]


@pytest.mark.asyncio
async def test_the_score_list_carries_the_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import query as mq

    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}]).on("ORDER BY (", [])
    monkeypatch.setattr(mq, "get_client", lambda: ch)
    f = DecisionFilter(origin="meeting")
    await mq._handle_memory_list(
        MemoryListInput(org=ORG, namespace=NS, agent="*", sort_by="score"), f
    )
    page, total = ch.statements("ORDER BY ("), ch.statements("SELECT count() AS n")
    for stmt in (*page, *total):
        assert "origin = {df_origin:String}" in stmt.sql and stmt.params["df_origin"] == "meeting"


# ------------------------------------------------------------------ memory.search legs


def _query(f: DecisionFilter | None) -> SearchQuery:
    return SearchQuery(
        org=ORG,
        namespace=NS,
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
        memory_type="decision",
        decision_filter=f,
    )


def test_the_fact_leg_applies_the_filter_with_the_other_filters() -> None:
    f = DecisionFilter(tag_groups=(("decision:owner:p1",),), origin="chat")
    where, params = _build_where(_query(f))
    assert "hasAny(e.tags, {df_g0:Array(String)})" in where
    assert any(w.startswith("(e.namespace, e.agent,") and " IN (" in w for w in where)
    assert params["dfk_n"] == [NS] and params["df_origin"] == "chat"
    plain, _ = _build_where(_query(None))
    assert not any("df_" in w for w in plain)


def test_the_filter_rides_the_search_input_privately() -> None:
    from server.memory.app.search.filters import read_filters

    body = MemorySearchInput(org=ORG, namespace=NS, query="q")
    assert read_filters(body)["decision_filter"] is None
    body._decision_filter = DecisionFilter(origin="email")
    assert read_filters(body)["decision_filter"] == DecisionFilter(origin="email")
    assert (
        "_decision_filter" not in body.model_dump() and "decision_filter" not in body.model_dump()
    )


def test_the_additive_arms_apply_the_filter() -> None:
    from server.core import label_scope
    from server.memory.app.search import sql

    body = MemorySearchInput(org=ORG, namespace=NS, query="q")
    body._decision_filter = DecisionFilter(tag_groups=(("decision:maker:p1",),))
    label = label_scope.plain([NS])
    for build, column in (
        (sql._anchor_pool_where, "e.tags"),
        (sql._key_match_where, "e.tags"),
        (sql._digest_descent_where, "tags"),
    ):
        params: dict[str, Any] = {}
        where = build(body, params, label)
        assert f"hasAny({column}, {{df_g0:Array(String)}})" in where, build.__name__
        assert params["df_g0"] == ["decision:maker:p1"]


# ------------------------------------------------------------------ decision.precedents


@pytest.fixture
def precedents(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A namespace with three recorded decisions the search finds in order; `passed` names
    the keys the filter's own statement keeps."""
    import server.memory.app.search as msearch
    from server.memory.app import decision as h
    from server.memory.app import kind_records

    state = SimpleNamespace(searches=[], judged=[], passed={"decision:a", "decision:c"})

    async def search(inp: MemorySearchInput) -> Any:
        state.searches.append(inp)
        hits = [
            SimpleNamespace(memory_key=k, similarity=s)
            for k, s in (("decision:a", 0.9), ("decision:b", 0.8), ("decision:c", 0.7))
        ]
        return SimpleNamespace(results=hits, embedding_model="fake")

    def records(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "rid": f"rid-{key}",
                "record_json": json.dumps({"category": "deploy", "scenario": key, "outcome": "o"}),
                "valid_at": None,
                "created_at": datetime(2026, 1, 1),
                "identity_agent": "a",
                "user_id": "-",
                "session_id": "-",
                "proposed": False,
            }
            for key in params["keys"]
        ]

    async def heads(idents: Any) -> dict[Any, Any]:
        return {
            ident: SimpleNamespace(
                memory_id=f"id-{ident[5]}",
                version=1,
                memory_type="decision",
                namespace=ident[1],
                agent=ident[2],
                user_id=ident[3],
                session_id=ident[4],
                memory_key=ident[5],
                value="o",
                source_resource_id="",
            )
            for ident in idents
        }

    async def passing(org: str, ns: str, f: DecisionFilter, keys: Any, **kw: Any) -> set[Any]:
        state.judged.append((ns, f, sorted(keys)))
        return {k for k in keys if k[3] in state.passed}

    async def keys(org: str, value: str) -> tuple[str, ...]:
        return ("p1",)

    monkeypatch.setattr(msearch, "handle_memory_search", search)
    monkeypatch.setattr(kind_records, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(store_filters, "passing", passing)
    monkeypatch.setattr(app_filters, "person_keys", keys)
    RecordingCH().on("FROM loom.memory_records FINAL", records).install(
        monkeypatch, "server.memory.app.decision"
    )
    state.handle = h.handle_decision_precedents
    return state


async def _precedents(state: SimpleNamespace, **over: Any) -> Any:
    body: dict[str, Any] = {"org": ORG, "namespace": NS, "query": "roll back the image"}
    return await state.handle(DecisionPrecedentsInput(**{**body, **over}))


@pytest.mark.asyncio
async def test_an_owner_keeps_only_the_decisions_that_pass(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents, owner=EMAIL, since=SINCE, until=UNTIL)
    assert [p.memory_key for p in out.precedents] == ["decision:a", "decision:c"]
    [search] = precedents.searches
    owner = DecisionFilter(tag_groups=(("decision:owner:p1",),))
    assert search._decision_filter == owner, "the window rides the search's own fields"
    assert (search.since, search.until) == (SINCE, UNTIL)
    [(ns, judged, keys)] = precedents.judged
    assert ns == NS and judged.tag_groups == owner.tag_groups and judged.window is not None
    assert [k[3] for k in keys] == ["decision:a", "decision:b", "decision:c"]


@pytest.mark.asyncio
async def test_top_k_counts_the_decisions_that_pass(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents, origin="meeting", top_k=1)
    assert [p.memory_key for p in out.precedents] == ["decision:a"]


@pytest.mark.asyncio
async def test_with_no_filter_nothing_is_judged(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents)
    assert len(out.precedents) == 3 and precedents.judged == []
    assert precedents.searches[0]._decision_filter is None


@pytest.mark.asyncio
async def test_a_plain_name_is_refused_before_any_search(precedents: SimpleNamespace) -> None:
    with pytest.raises(ValidationError) as caught:
        await _precedents(precedents, decision_maker="Ann Lee")
    assert caught.value.extra["reason"] == "person_filter_format"
    assert precedents.searches == []


# ------------------------------------------------------------------ the filter's own statement


@pytest.mark.asyncio
async def test_passing_reads_the_stored_rows_of_the_keys() -> None:
    ch = RecordingCH().on(
        "FROM loom.memory FINAL",
        [{"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "decision:a"}],
    )
    f = DecisionFilter(origin="chat", window=DateRange(datetime(2026, 3, 1), None))
    keys = [("a", "-", "-", "decision:a"), ("a", "-", "-", "decision:b")]
    got = await store_filters.passing(ORG, NS, f, keys, ch=ch)
    assert got == {("a", "-", "-", "decision:a")}
    [stmt] = ch.statements("FROM loom.memory FINAL")
    assert "namespace = {ns:String}" in stmt.sql and stmt.params["keys"] == sorted(keys)
    assert "ifNull(valid_at, created_at) >= {df_since:DateTime}" in stmt.sql
    assert "origin = {df_origin:String}" in stmt.sql


@pytest.mark.asyncio
async def test_passing_with_no_keys_reads_nothing() -> None:
    ch = RecordingCH()
    assert await store_filters.passing(ORG, NS, DecisionFilter(origin="chat"), [], ch=ch) == set()
    assert ch.statements() == []
