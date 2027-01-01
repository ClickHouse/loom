"""The decision filters of `decision.precedents` and `memory.list`: who owns or made a
decision, its origin and when it was said (`server/memory/domain/decision_filters.py`,
`server/memory/app/decision_filters.py`). A person is matched by the people tags of their
keys; an origin is read from the decision's live and kept lineage edges, never from a
tag."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.core.errors import DateRangeEmptyError, ValidationError
from server.core.label_scope import LabelScope
from server.core.tag_sql import TagFilter
from server.knowledge.domain.date_range import DateRange
from server.memory.api.models_crud import MemoryListInput, MemoryListOutput
from server.memory.api.models_decision import DecisionPrecedentsInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import decision_filters as app_filters
from server.memory.domain.decision_filters import (
    RECORDED,
    DecisionFilter,
    edge_rows_sql,
    filter_of,
    filter_sql,
    passes,
    people_origin_sql,
    person_form,
)
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.person_identity import PersonIdentity
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.store import decision_sources
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_rows import memory_head

ORG, NS = "acme", "team"
SINCE = datetime(2026, 3, 1, tzinfo=UTC)
UNTIL = datetime(2026, 4, 1, tzinfo=UTC)
MARCH = DateRange(datetime(2026, 3, 1), datetime(2026, 4, 1))
LABEL = LabelScope(targets=(NS,))
ANA = ("decision:owner:ka", "decision:owner:kb")


def test_an_origin_outside_the_known_ones_fails_the_input_model() -> None:
    with pytest.raises(pydantic.ValidationError):
        MemoryListInput(org=ORG, namespace=NS, agent="*", origin="fax")


# ------------------------------------------------------------------ the filter value


def test_no_field_sent_is_no_filter() -> None:
    assert filter_of((), "", None) is None
    assert filter_of((), "chat", None) == DecisionFilter(origin="chat")
    assert filter_of([[]], "", None) == DecisionFilter(tag_groups=((),)), "no key keeps none"


@pytest.mark.parametrize(
    ("value", "form"),
    [
        ("entity:person/ana-ruiz", "address"),
        ("ana@example.com", "email"),
        (" Ana@Example.com ", "email"),
        ("Ana Ruiz", None),
        ("entity:/x", None),
        ("", None),
    ],
)
def test_a_person_filter_is_an_address_or_an_email(value: str, form: str | None) -> None:
    assert person_form(value) == form


def test_each_person_is_one_tag_group_of_its_keys() -> None:
    """Fails when a person's keys are ANDed (a decision carries the tags of one owner), or
    two persons' groups are ORed (owner and decision maker narrow together)."""
    params: dict[str, Any] = {}
    f = DecisionFilter(tag_groups=(ANA, ("decision:maker:kc",)))
    assert people_origin_sql(f, LABEL, params, alias="e") == [
        "(e.sensitivity != 'high' AND hasAny(e.tags, {df_tags0:Array(String)}))",
        "(e.sensitivity != 'high' AND hasAny(e.tags, {df_tags1:Array(String)}))",
    ]
    assert params == {"df_tags0": list(ANA), "df_tags1": ["decision:maker:kc"]}


def test_a_person_filter_keeps_no_high_row() -> None:
    """A list serves a `high` decision without its value and so without its people tags,
    so each tag group's predicate keeps no `high` row. Fails when a group matches the tags
    alone over a table of memory rows, or when the origin or the window, which name no
    person, leave `high` rows out."""
    people: dict[str, Any] = {}
    [group] = filter_sql(DecisionFilter(tag_groups=(ANA,)), LABEL, people)
    assert group == "(sensitivity != 'high' AND hasAny(tags, {df_tags0:Array(String)}))"
    others = filter_sql(DecisionFilter(origin="chat", window=MARCH), LABEL, {}, alias="m")
    assert others and not any("sensitivity" in part for part in others)


def test_a_table_that_holds_no_high_row_takes_the_tag_groups_alone() -> None:
    """The search copies hold no `high` row and no `sensitivity` column. Fails when a
    statement over them names the column, which ClickHouse refuses."""
    params: dict[str, Any] = {}
    f = DecisionFilter(tag_groups=(ANA,))
    assert people_origin_sql(f, LABEL, params, alias="e", high_rows=False) == [
        "hasAny(e.tags, {df_tags0:Array(String)})"
    ]
    assert params == {"df_tags0": list(ANA)}


def test_a_person_no_one_identifies_keeps_no_row_in_the_same_statement() -> None:
    """Fails when an unidentified person changes the statement's shape (its plan would tell
    the two apart) rather than binding an empty group."""
    known: dict[str, Any] = {}
    unknown: dict[str, Any] = {}
    shape = people_origin_sql(DecisionFilter(tag_groups=(ANA,)), LABEL, known)
    assert people_origin_sql(DecisionFilter(tag_groups=((),)), LABEL, unknown) == shape
    assert unknown == {"df_tags0": []}


def test_a_mined_origin_keeps_rows_among_its_live_and_kept_edges() -> None:
    """The row's key is held in `identity()`, so the edges never go to the primary index:
    ClickHouse prepares a subquery's set for it at a cost that grows faster than the set."""
    params: dict[str, Any] = {}
    [clause] = filter_sql(DecisionFilter(origin="chat"), LABEL, params, alias="e")
    assert clause.startswith(
        "identity((e.namespace, e.agent, e.user_id, e.session_id, e.memory_key))"
        " IN (SELECT namespace,"
    )
    assert "FROM loom.decision_sources FINAL" in clause
    assert "state IN ('live', 'kept')" in clause
    assert "agent = 'loom-decisions'" in clause
    assert "namespace IN {dfk_n:Array(String)}" in clause and params["dfk_n"] == [NS]
    assert "origin = {df_origin:String}" in clause and params["df_origin"] == "chat"
    assert "FROM loom.decision_proposals WHERE org = {org:String} AND namespace IN" in clause


def test_recorded_keeps_rows_with_no_live_or_kept_edge() -> None:
    params: dict[str, Any] = {}
    [clause] = filter_sql(DecisionFilter(origin=RECORDED), LABEL, params)
    assert clause.startswith(
        "identity((namespace, agent, user_id, session_id, memory_key)) NOT IN ("
    )
    assert "origin =" not in clause and "df_origin" not in params


def test_the_edges_are_the_extractors_rows_of_the_names_read() -> None:
    params: dict[str, Any] = {}
    sql = edge_rows_sql("", params, where="namespace IN {dfk_n:Array(String)}")
    assert "namespace IN {dfk_n:Array(String)}" in sql
    assert "user_id = '-'" in sql and "session_id = '-'" in sql
    assert params == {}


def test_an_edge_that_names_a_proposal_is_no_source() -> None:
    """Fails when a pending change a later source proposed gives the decision its origin:
    its edge is live, but it supports the proposal, not the decision as it stands."""
    sql = edge_rows_sql("chat", {}, where="namespace = {ns:String}")
    assert (
        "NOT (length(record_ids) = 1 AND (namespace, memory_key, record_ids[1]) IN"
        " (SELECT namespace, memory_key, proposal_id FROM loom.decision_proposals"
        " WHERE org = {org:String} AND namespace = {ns:String}))"
    ) in sql


def test_the_window_bounds_valid_at_else_the_write_time() -> None:
    params: dict[str, Any] = {}
    parts = filter_sql(DecisionFilter(window=MARCH), LABEL, params, alias="m")
    assert parts == [
        "ifNull(m.valid_at, m.created_at) >= {df_since:DateTime}",
        "ifNull(m.valid_at, m.created_at) <= {df_until:DateTime}",
    ]
    assert params == {"df_since": MARCH.since, "df_until": MARCH.until}, "no edge is read"


@pytest.mark.parametrize(
    ("f", "dated_at", "of_origin", "tags", "kept"),
    [
        (DecisionFilter(window=MARCH), datetime(2026, 3, 10), False, (), True),
        (DecisionFilter(window=MARCH), datetime(2026, 4, 2), False, (), False),
        (DecisionFilter(origin="chat"), datetime(2026, 4, 2), True, (), True),
        (DecisionFilter(origin="chat"), datetime(2026, 4, 2), False, (), False),
        (DecisionFilter(origin=RECORDED), datetime(2026, 4, 2), False, (), True),
        (DecisionFilter(origin=RECORDED), datetime(2026, 4, 2), True, (), False),
        (DecisionFilter(origin="chat", window=MARCH), datetime(2026, 4, 2), True, (), False),
        (DecisionFilter(tag_groups=(ANA,)), datetime(2026, 4, 2), False, ANA[1:], True),
        (DecisionFilter(tag_groups=(ANA,)), datetime(2026, 4, 2), False, ("kind:x",), False),
        (DecisionFilter(tag_groups=(ANA, ("m",))), datetime(2026, 4, 2), False, ANA, False),
        (DecisionFilter(tag_groups=((),)), datetime(2026, 4, 2), False, ANA, False),
    ],
)
def test_a_row_read_passes_as_the_statement_decides(
    f: DecisionFilter, dated_at: datetime, of_origin: bool, tags: tuple[str, ...], kept: bool
) -> None:
    assert passes(f, dated_at, of_origin, tags, high=False) is kept


@pytest.mark.parametrize(
    ("f", "of_origin", "kept"),
    [
        (DecisionFilter(tag_groups=(ANA,)), False, False),
        (DecisionFilter(tag_groups=(ANA,), origin="chat"), True, False),
        # A filter that names no person judges a `high` row as any other.
        (DecisionFilter(window=MARCH), False, True),
        (DecisionFilter(origin="chat"), True, True),
        (DecisionFilter(origin=RECORDED), False, True),
    ],
)
def test_a_high_row_read_passes_no_person_filter(
    f: DecisionFilter, of_origin: bool, kept: bool
) -> None:
    """Fails when a `high` row that carries the person's tag passes a tag group, as the
    statement's predicate would not keep it, or when it fails a filter with no group."""
    assert passes(f, datetime(2026, 3, 10), of_origin, ANA, high=True) is kept


# ------------------------------------------------------------------ a raw tag filter


@pytest.mark.parametrize(
    ("tag_filter", "added"),
    [
        (TagFilter(("decision:owner:ka",), "folded_any"), ["sensitivity != 'high'"]),
        (TagFilter(("deploy", "Decision:Maker:KA"), "folded_all"), ["sensitivity != 'high'"]),
        (
            TagFilter(("deploy",), "exact_any", exclude=("decision:owner:ka",)),
            ["sensitivity != 'high'"],
        ),
        (TagFilter(("deploy", "decision"), "folded_any"), []),
        (None, []),
    ],
)
def test_a_tag_filter_that_names_a_people_tag_keeps_no_high_row(
    tag_filter: TagFilter | None, added: list[str]
) -> None:
    """Fails when a filter naming a people tag, among the tags it requires or those it
    leaves out and in any case, adds no condition on the row's sensitivity, or when a
    filter that names none leaves `high` rows out."""
    from server.memory.domain.decision_filters import keeps_high, people_tag_where

    assert people_tag_where(tag_filter) == added
    assert keeps_high(tag_filter) is (added == [])


@pytest.mark.parametrize(
    ("tag", "named", "exact"),
    [
        # U+0130 lowers to `i` under one case mapping and to `i` and a combining dot
        # under another, in either prefix.
        ("dec\u0130sion:owner:ka", True, False),
        ("decis\u0130on:maker:kb", True, False),
        ("DEC\u0130S\u0130ON:OWNER:ka", True, False),
        # U+212A, the Kelvin sign, lowers to `k`.
        ("decision:ma\u212aer:kb", True, True),
        # An accented letter reaches the prefix once its mark is dropped.
        ("d\u00e9cision:owner:ka", True, False),
        ("decision:owner:ka", True, True),
        ("Decision:Maker:kb", True, True),
        ("decision", False, False),
        ("deploy", False, False),
        ("decision:outcome-known", False, False),
        ("decision:owner", False, False),
        ("owner:ka", False, False),
        ("d\u00e9cision", False, False),
        ("\u0130stanbul:owner:ka", False, False),
    ],
)
def test_the_gate_names_a_tag_any_case_mapping_folds_onto_a_people_tag(
    tag: str, named: bool, exact: bool
) -> None:
    """The lists lower the asked tags in ClickHouse, whose mapping differs from Python's
    on a few letters. Fails when a tag that one mapping folds onto a people prefix is
    judged to name no person, among the tags a filter requires or leaves out, or when a
    plain tag is judged to name one. The test a write makes of a caller's own tag
    (`is_people_tag`) stays the exact one."""
    from server.memory.domain.decision_filters import keeps_high, names_people
    from server.memory.domain.decision_schema import is_people_tag

    assert names_people(["deploy", tag]) is named
    assert keeps_high(TagFilter((tag,), "folded_any")) is not named
    assert keeps_high(TagFilter(("deploy",), "folded_any", exclude=(tag,))) is not named
    assert is_people_tag(tag) is exact


# ------------------------------------------------------------------ resolving a request


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The person lookups a filter resolves through, by value; each call recorded."""
    from server.memory.app import person_identity

    state = SimpleNamespace(by_address={}, by_email={}, calls=[], error=None)

    async def keys_of_address(org: str, address: str) -> PersonIdentity | None:
        state.calls.append(("address", address))
        if state.error:
            raise state.error
        return state.by_address.get(address)

    async def identify_principal(org: str, subject: str, **kw: Any) -> PersonIdentity:
        state.calls.append(("email", subject, kw))
        return state.by_email.get(subject, PersonIdentity())

    monkeypatch.setattr(person_identity, "keys_of_address", keys_of_address)
    monkeypatch.setattr(person_identity, "identify_principal", identify_principal)
    return state


def _resolve(**over: Any) -> Any:
    return app_filters.resolve_filters(
        ORG, MemoryListInput(org=ORG, namespace=NS, agent="*", **over)
    )


@pytest.mark.asyncio
async def test_a_request_resolves_to_its_origin_and_window(people: SimpleNamespace) -> None:
    assert await _resolve(origin="meeting", since=SINCE, until=UNTIL) == DecisionFilter(
        origin="meeting", window=DateRange(datetime(2026, 3, 1), datetime(2026, 4, 1))
    )
    assert people.calls == []


@pytest.mark.asyncio
async def test_each_person_resolves_to_the_tags_of_their_keys(people: SimpleNamespace) -> None:
    """Fails when the owner filter matches the decision maker's tags or the other way
    round, or an email keys only an active account."""
    people.by_address["entity:person/ana"] = PersonIdentity(keys=("ka", "kb"))
    people.by_email["ben@example.com"] = PersonIdentity(keys=("kc",))
    f = await _resolve(owner="entity:person/ana", decision_maker=" ben@example.com ")
    assert f == DecisionFilter(tag_groups=(ANA, ("decision:maker:kc",)))
    assert people.calls == [
        ("address", "entity:person/ana"),
        ("email", "ben@example.com", {"include_inactive": True}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["entity:person/nobody", "nobody@example.com"])
async def test_a_person_no_one_identifies_is_an_empty_group(
    people: SimpleNamespace, value: str
) -> None:
    assert await _resolve(owner=value) == DecisionFilter(tag_groups=((),))


@pytest.mark.asyncio
async def test_a_failed_person_lookup_raises(people: SimpleNamespace) -> None:
    """Fails when a lookup that could not read answers an empty page, which reads as a
    person who owns nothing."""
    people.error = ConnectionError("directory")
    with pytest.raises(ConnectionError):
        await _resolve(owner="entity:person/ana")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["owner", "decision_maker"])
async def test_a_name_is_refused_before_any_read(people: SimpleNamespace, field: str) -> None:
    with pytest.raises(ValidationError) as caught:
        await _resolve(**{field: "Ana Ruiz"})
    assert caught.value.extra["reason"] == "person_filter_format"
    assert caught.value.extra["field"] == field
    assert "entity:<kind>/<key>" in str(caught.value) and "email" in str(caught.value)
    assert people.calls == []


@pytest.mark.asyncio
async def test_until_before_since_is_refused_before_any_read(people: SimpleNamespace) -> None:
    with pytest.raises(DateRangeEmptyError):
        await _resolve(owner="entity:person/ana", since=UNTIL, until=SINCE)
    assert people.calls == []


@pytest.mark.asyncio
async def test_a_request_with_no_filter_resolves_to_none(people: SimpleNamespace) -> None:
    assert await _resolve() is None


# ------------------------------------------------------------------ memory.list


def test_a_filter_with_no_memory_type_narrows_the_list_to_decisions() -> None:
    applied = app_filters.decisions_only(
        MemoryListInput(org=ORG, namespace=NS, agent="*", origin="chat"), None
    )
    assert applied is not None
    assert applied.model_dump(exclude_none=True) == {
        "field": "memory_type",
        "served": "decision",
        "reason": "decision_filters",
    }


def test_a_filter_beside_another_memory_type_is_refused() -> None:
    body = MemoryListInput(org=ORG, namespace=NS, agent="*", memory_type="semantic", since=SINCE)
    with pytest.raises(ValidationError) as caught:
        app_filters.decisions_only(body, body.memory_type)
    assert caught.value.extra["reason"] == "decision_filters_need_decisions"


@pytest.mark.parametrize(
    ("over", "memory_type"),
    [({}, "semantic"), ({"origin": "chat"}, "decision"), ({"owner": "a@example.com"}, "decision")],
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

    async def listed(inp: MemoryListInput, f: DecisionFilter | None, **kw: Any) -> MemoryListOutput:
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
@pytest.mark.parametrize(
    ("over", "refused"),
    [({"since": UNTIL, "until": SINCE}, DateRangeEmptyError), ({"owner": "Ana"}, ValidationError)],
)
async def test_a_refused_list_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any], refused: type[Exception]
) -> None:
    from server.memory.app import query as mq

    async def unread(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("read before the refusal")

    monkeypatch.setattr(mq, "_handle_memory_list", unread)
    with pytest.raises(refused):
        await mq.handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*", **over))


def test_a_list_at_another_time_refuses_the_filters() -> None:
    from server.core.errors import PastTimeUnsupportedError
    from server.memory.app import past_time_list

    body = MemoryListInput(org=ORG, namespace=NS, agent="*", known_as_of=SINCE, origin="chat")
    with pytest.raises(PastTimeUnsupportedError, match="origin"):
        past_time_list.asked(body)
    body = MemoryListInput(org=ORG, namespace=NS, agent="*", as_of=SINCE, owner="a@example.com")
    with pytest.raises(PastTimeUnsupportedError, match="owner"):
        past_time_list.asked(body)


@pytest.mark.parametrize("field", ["owner", "decision_maker"])
def test_an_empty_person_filter_at_another_time_is_refused(field: str) -> None:
    """Fails when a list at another time takes an empty person filter as unsent: the list
    is narrowed to decisions (`decisions_only` counts the filter as sent) and the filter
    is then ignored, where today's list refuses the same value."""
    from server.core.errors import PastTimeUnsupportedError
    from server.memory.app import past_time_list

    body = MemoryListInput(org=ORG, namespace=NS, agent="*", as_of=SINCE, **{field: ""})
    assert app_filters.asked(body)
    with pytest.raises(PastTimeUnsupportedError, match=field):
        past_time_list.asked(body)


@pytest.fixture
def list_calls(
    monkeypatch: pytest.MonkeyPatch, list_counts_day: datetime
) -> dict[str, list[dict[str, Any]]]:
    from server.memory import store as memory_repo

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

    f = DecisionFilter(tag_groups=(ANA,), window=MARCH)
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

    f = DecisionFilter(origin=origin, window=MARCH)
    for _ in range(2):
        await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert len(list_calls["count"]) == reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("f", "unchanged"),
    [
        (DecisionFilter(window=MARCH), True),
        (DecisionFilter(origin="chat", window=MARCH), False),
        (DecisionFilter(tag_groups=(ANA,)), False),
        (DecisionFilter(tag_groups=((),)), False),
    ],
)
async def test_a_poll_by_origin_or_person_is_never_unchanged(
    list_calls: dict[str, list[dict[str, Any]]], f: DecisionFilter, unchanged: bool
) -> None:
    """An edge changes state with no memory write, and a person's keys change with their
    records, grants and accounts, none in the listed namespace: a namespace version a
    poller holds says nothing about the page an origin or a person filter keeps."""
    from server.memory.app.query import _handle_memory_list

    body = MemoryListInput(org=ORG, namespace=NS, agent="*", known_version="4200")
    out = await _handle_memory_list(body, f)
    assert out.unchanged is unchanged
    assert len(list_calls["list"]) == (0 if unchanged else 1)


@pytest.mark.asyncio
async def test_counts_by_person_are_remembered_per_resolved_keys(
    list_calls: dict[str, list[dict[str, Any]]],
) -> None:
    """The count cache's key holds the keys a person filter resolved to, so a person's new
    key counts again and the same keys are counted once per namespace version."""
    from server.memory.app.query import _handle_memory_list

    for groups in ((ANA,), (ANA,), ((*ANA, "decision:owner:kn"),)):
        f = DecisionFilter(tag_groups=groups)
        await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert len(list_calls["count"]) == 4


@pytest.mark.asyncio
async def test_two_filters_on_one_version_are_two_totals(
    list_calls: dict[str, list[dict[str, Any]]],
) -> None:
    from server.memory.app.query import _handle_memory_list

    for since in (datetime(2026, 3, 1), datetime(2026, 5, 1)):
        f = DecisionFilter(window=DateRange(since, None))
        await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert len(list_calls["count"]) == 4
    for groups in ((ANA,), (("decision:owner:kc",),)):
        f = DecisionFilter(tag_groups=groups)
        await _handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*"), f)
    assert len(list_calls["count"]) == 8, "two persons are two totals"


@pytest.mark.asyncio
async def test_the_store_statement_carries_the_filter() -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    ch = RecordingCH().on("SELECT count() AS n", [{"n": 3}])
    f = DecisionFilter(tag_groups=(ANA,), origin=RECORDED, window=MARCH)
    identity = reads.Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    n = await reads.count_by_namespace(
        identity, scope=WHOLE_NAMESPACE, memory_type="decision", decision_filter=f, ch=ch
    )
    assert n == 3
    [stmt] = ch.statements("SELECT count() AS n")
    assert "ifNull(valid_at, created_at) >= {df_since:DateTime}" in stmt.sql
    assert "memory_key)) NOT IN (SELECT namespace, agent" in stmt.sql
    assert "namespace IN {dfk_n:Array(String)}" in stmt.sql
    assert "(sensitivity != 'high' AND hasAny(tags, {df_tags0:Array(String)}))" in stmt.sql
    assert stmt.params["df_since"] == MARCH.since and stmt.params["dfk_n"] == [NS]
    assert stmt.params["df_tags0"] == list(ANA)


@pytest.mark.asyncio
@pytest.mark.parametrize(("tag", "kept_out"), [("decision:owner:ka", True), ("deploy", False)])
async def test_the_store_statements_keep_no_high_row_under_a_people_tag(
    tag: str, kept_out: bool
) -> None:
    """The page and its count share their content filters. Fails when a tag filter naming
    a people tag reaches either statement without the condition on the row's sensitivity,
    or when a filter naming another tag gains it."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    ch = RecordingCH(strict=False).on("SELECT count() AS n", [{"n": 1}])
    identity = reads.Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    tag_filter = TagFilter((tag,), "folded_any")
    await reads.count_by_namespace(identity, scope=WHOLE_NAMESPACE, tag_filter=tag_filter, ch=ch)
    await reads.list_by_namespace(identity, scope=WHOLE_NAMESPACE, tag_filter=tag_filter, ch=ch)
    filtered = [c for c in ch.calls if "{tags:Array(String)}" in c.sql]
    assert len(filtered) >= 2
    for call in filtered:
        assert ("AND sensitivity != 'high'" in call.sql) is kept_out, call.sql


@pytest.mark.asyncio
async def test_the_score_list_carries_the_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import query as mq

    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}]).on("AS value_truncated", [])
    monkeypatch.setattr(mq, "get_client", lambda: ch)
    f = DecisionFilter(tag_groups=(ANA,), origin="meeting")
    await mq._handle_memory_list(
        MemoryListInput(org=ORG, namespace=NS, agent="*", sort_by="score"), f
    )
    page, total = ch.statements("AS value_truncated"), ch.statements("SELECT count() AS n")
    assert page and total
    for stmt in (*page, *total):
        assert "origin = {df_origin:String}" in stmt.sql and stmt.params["df_origin"] == "meeting"
        assert "(sensitivity != 'high' AND hasAny(tags, {df_tags0:Array(String)}))" in stmt.sql


@pytest.mark.asyncio
@pytest.mark.parametrize(("tag", "kept_out"), [("Decision:Owner:ka", True), ("deploy", False)])
async def test_the_score_list_keeps_no_high_row_under_a_people_tag(
    monkeypatch: pytest.MonkeyPatch, tag: str, kept_out: bool
) -> None:
    """Fails when the score list's page or its count applies a tag filter naming a people
    tag without the condition on the row's sensitivity, or adds it for another tag."""
    from server.memory.app import query as mq

    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}]).on("AS value_truncated", [])
    monkeypatch.setattr(mq, "get_client", lambda: ch)
    await mq._handle_memory_list(
        MemoryListInput(org=ORG, namespace=NS, agent="*", sort_by="score", tags=[tag]), None
    )
    page, total = ch.statements("AS value_truncated"), ch.statements("SELECT count() AS n")
    assert page and total
    for stmt in (*page, *total):
        assert ("AND sensitivity != 'high'" in stmt.sql) is kept_out, stmt.sql


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_by", ["recency", "score"])
@pytest.mark.parametrize(
    ("asked", "withheld"),
    [
        ({"owner": "entity:person/ana"}, True),
        # A person no one identifies: the answer is the same empty page, figures included.
        ({"decision_maker": "nobody@example.com"}, True),
        ({"tags": ["deploy", "Decision:Maker:kb"]}, True),
        ({"tags": ["dec\u0130sion:owner:ka"]}, True),
        ({"since": SINCE, "tags": ["deploy"]}, False),
        ({}, False),
    ],
)
async def test_a_list_that_names_a_person_withholds_its_store_parts(
    list_calls: dict[str, list[dict[str, Any]]],
    people: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    asked: dict[str, Any],
    withheld: bool,
    sort_by: str,
) -> None:
    """A list under a person filter, or under a tag filter that names a people tag,
    reports no store figures, by recency and by score. Fails when such a list answers the
    statements counted or the bytes read in `Server-Timing`, or when a list that names no
    person withholds them in an org that holds no labelled row."""
    from server.core import label_scope
    from server.core.request_work import RequestWork, bind
    from server.memory.app import query as mq
    from server.memory.app.search import pg_validation

    async def admit(*_a: Any, **_kw: Any) -> None:
        return None

    async def unlabelled(_org: str) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_labels_possible", unlabelled)
    people.by_address["entity:person/ana"] = PersonIdentity(keys=("ka", "kb"))
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}]).on("AS value_truncated", [])
    monkeypatch.setattr(mq, "get_client", lambda: ch)
    monkeypatch.setattr(mq, "_record_read_exposure", lambda *a, **k: None)
    monkeypatch.setattr(pg_validation, "admit", admit)
    bag = RequestWork()
    with bind(bag):
        await mq.handle_memory_list(
            MemoryListInput(org=ORG, namespace=NS, agent="*", sort_by=sort_by, **asked)
        )
    assert bag.store_parts_withheld is withheld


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


def test_the_fact_leg_applies_the_people_and_origin_with_the_other_filters() -> None:
    f = DecisionFilter(tag_groups=(ANA,), origin="chat", window=MARCH)
    where, params = _build_where(_query(f))
    assert any(w.startswith("identity((e.namespace, e.agent,") and " IN (" in w for w in where)
    assert "hasAny(e.tags, {df_tags0:Array(String)})" in where
    assert not any("sensitivity" in w for w in where), "the search copy has no such column"
    assert params["dfk_n"] == [NS] and params["df_origin"] == "chat"
    assert "df_since" not in params, "the search's own since and until bound the window"
    plain, _ = _build_where(_query(None))
    assert not any("df_" in w for w in plain)


def test_the_filter_rides_the_search_input_privately() -> None:
    from server.memory.app.search.filters import read_filters

    body = MemorySearchInput(org=ORG, namespace=NS, query="q")
    assert read_filters(body)["decision_filter"] is None
    body._decision_filter = DecisionFilter(origin="email")
    assert read_filters(body)["decision_filter"] == DecisionFilter(origin="email")
    assert not {"_decision_filter", "decision_filter"} & set(body.model_dump())


def test_the_additive_arms_apply_the_people_and_origin() -> None:
    from server.memory.app.search import sql

    body = MemorySearchInput(org=ORG, namespace=NS, query="q")
    body._decision_filter = DecisionFilter(tag_groups=(ANA,), origin="meeting")
    for build, column in (
        (sql._anchor_pool_where, "e.memory_key"),
        (sql._key_match_where, "e.memory_key"),
        (sql._digest_descent_where, " memory_key"),
    ):
        params: dict[str, Any] = {}
        where = build(body, params, LABEL)
        assert any(f"{column})) IN (SELECT namespace" in w for w in where), build.__name__
        assert any(w.startswith("hasAny(") and "tags, {df_tags0:" in w for w in where)
        assert not any("sensitivity" in w for w in where), build.__name__
        assert params["df_origin"] == "meeting" and params["df_tags0"] == list(ANA)


# ------------------------------------------------------------------ decision.precedents


@pytest.fixture
def precedents(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A namespace with three extractor decisions the search finds in order, each said on
    `said[key]` and carrying `tags[key]`; `of_origin` names the keys whose edges hold the
    origin asked. The person `entity:person/ana` resolves to the keys of `ANA`."""
    import server.memory.app.search as msearch
    from server.memory.app import decision as h
    from server.memory.app import decision_trust, kind_records, person_identity

    state = SimpleNamespace(
        searches=[],
        judged=[],
        high=set(),
        tags={"decision:b": list(ANA)},
        of_origin={"decision:a", "decision:c"},
        said={
            "decision:a": datetime(2026, 3, 5),
            "decision:b": datetime(2026, 3, 6),
            "decision:c": datetime(2026, 5, 1),
        },
    )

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
                "identity_agent": EXTRACTOR_AGENT,
                "user_id": "-",
                "session_id": "-",
                "proposed": False,
            }
            for key in params["keys"]
        ]

    async def heads(idents: Any, **kw: Any) -> dict[Any, Any]:
        return {
            ident: memory_head(
                org=ident[0],
                namespace=ident[1],
                agent=ident[2],
                memory_id=f"00000000-0000-0000-0000-00000000000{i}",
                memory_key=ident[5],
                memory_type="decision",
                value="o",
                source_class="extracted",
                valid_at=state.said[ident[5]],
                created_at=datetime(2026, 1, 1),
                tags=state.tags.get(ident[5], []),
                sensitivity="high" if ident[5] in state.high else "",
            )
            for i, ident in enumerate(idents)
        }

    async def keys_of_origin(org: str, ns: str, keys: Any, origin: str, **kw: Any) -> set[str]:
        state.judged.append((ns, origin, sorted(keys)))
        return {k for k in keys if k in state.of_origin}

    async def no_trust(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(msearch, "handle_memory_search", search)
    monkeypatch.setattr(kind_records, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(decision_sources, "keys_of_origin", keys_of_origin)

    async def keys_of_address(org: str, address: str) -> PersonIdentity | None:
        return PersonIdentity(keys=("ka", "kb")) if address == "entity:person/ana" else None

    monkeypatch.setattr(decision_trust, "trust_fields", no_trust)
    monkeypatch.setattr(person_identity, "keys_of_address", keys_of_address)
    RecordingCH().on("FROM loom.memory_records FINAL", records).install(
        monkeypatch, "server.memory.app.decision"
    )
    state.handle = h.handle_decision_precedents
    return state


async def _precedents(state: SimpleNamespace, **over: Any) -> Any:
    body: dict[str, Any] = {"org": ORG, "namespace": NS, "query": "roll back the image"}
    return await state.handle(DecisionPrecedentsInput(**{**body, **over}))


@pytest.mark.asyncio
async def test_an_origin_keeps_only_the_decisions_that_pass(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents, origin="chat", since=SINCE, until=UNTIL)
    assert [p.memory_key for p in out.precedents] == ["decision:a"]
    [search] = precedents.searches
    assert search._decision_filter == DecisionFilter(origin="chat", window=MARCH)
    assert (search.since, search.until) == (SINCE, UNTIL), "the window rides as the search's"
    assert precedents.judged == [(NS, "chat", ["decision:a", "decision:b", "decision:c"])]


@pytest.mark.asyncio
async def test_recorded_keeps_the_decisions_with_no_such_edge(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents, origin=RECORDED)
    assert [p.memory_key for p in out.precedents] == ["decision:b"]


@pytest.mark.asyncio
async def test_a_window_alone_reads_no_edge(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents, until=UNTIL)
    assert [p.memory_key for p in out.precedents] == ["decision:a", "decision:b"]
    assert precedents.judged == []


@pytest.mark.asyncio
async def test_an_owner_keeps_the_decisions_that_carry_one_of_their_tags(
    precedents: SimpleNamespace,
) -> None:
    """Fails when a decision a search leg added past the statement's filter is served
    although it carries none of the person's tags, or the person's tags reach the search
    as anything but its decision filter."""
    out = await _precedents(precedents, owner="entity:person/ana")
    assert [p.memory_key for p in out.precedents] == ["decision:b"]
    assert precedents.searches[0]._decision_filter == DecisionFilter(tag_groups=(ANA,))
    assert precedents.judged == [], "no origin, no edge read"


@pytest.mark.asyncio
async def test_a_person_filter_keeps_no_high_precedent(precedents: SimpleNamespace) -> None:
    """A search finds a decision through its search copy, and its head is judged again as
    read. Fails when a head that reads `high` and carries the person's tag is served under
    the person filter, or is dropped by a filter that names no person."""
    precedents.high = {"decision:b"}
    out = await _precedents(precedents, owner="entity:person/ana")
    assert out.precedents == []
    out = await _precedents(precedents, origin=RECORDED)
    assert [p.memory_key for p in out.precedents] == ["decision:b"]


@pytest.mark.asyncio
async def test_an_owner_no_one_identifies_keeps_no_precedent(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents, owner="entity:person/nobody")
    assert out.precedents == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "withheld"),
    [
        ({"owner": "entity:person/ana"}, True),
        # A person no one identifies: the answer is the same empty list, figures included.
        ({"decision_maker": "entity:person/nobody"}, True),
        ({"origin": "chat", "since": SINCE}, False),
        ({}, False),
    ],
)
async def test_precedents_that_name_a_person_withhold_their_store_parts(
    precedents: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    asked: dict[str, Any],
    withheld: bool,
) -> None:
    """Precedents under a person filter report no store figures. Fails when such a call
    answers the statements counted or the bytes read in `Server-Timing`, or when one that
    names no person withholds them in an org that holds no labelled row."""
    from server.core import label_scope
    from server.core.request_work import RequestWork, bind

    async def unlabelled(_org: str) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_labels_possible", unlabelled)
    bag = RequestWork()
    with bind(bag):
        await _precedents(precedents, **asked)
    assert bag.store_parts_withheld is withheld


@pytest.mark.asyncio
async def test_top_k_counts_the_decisions_that_pass(precedents: SimpleNamespace) -> None:
    precedents.of_origin = {"decision:b", "decision:c"}
    out = await _precedents(precedents, origin="meeting", top_k=1)
    assert [p.memory_key for p in out.precedents] == ["decision:b"]


@pytest.mark.asyncio
async def test_with_no_filter_nothing_is_judged(precedents: SimpleNamespace) -> None:
    out = await _precedents(precedents)
    assert len(out.precedents) == 3 and precedents.judged == []
    assert precedents.searches[0]._decision_filter is None


@pytest.mark.asyncio
async def test_the_hit_trust_read_wants_the_people_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search leaves the people fields out of its hits' trust read: their
    records read also finds the active records a mined decision's edges speak by, so
    without it that read runs after the edge read instead of beside it."""
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.api.models_trust import PEOPLE_SERVED
    from server.memory.app import decision_trust
    from server.memory.app.search import guidance

    wanted: list[frozenset[str]] = []

    async def trust_fields(org: str, rows: Any, *, want: frozenset[str], **kw: Any) -> Any:
        wanted.append(want)
        return {}

    monkeypatch.setattr(decision_trust, "trust_fields", trust_fields)
    body = MemorySearchInput(org=ORG, namespace=NS, query="q")
    hit = _MemorySearchHit(
        memory_key="decision:a",
        memory_type="decision",
        content_excerpt="o",
        distance=0.1,
        similarity=0.9,
    )
    hit._row_identity = (EXTRACTOR_AGENT, "-", "-")
    await guidance._hit_trust(body, [hit], set(), 1.0, parked=False)
    [want] = wanted
    assert "origin" in want
    assert want >= set(PEOPLE_SERVED) & set(_MemorySearchHit.model_fields)


# ------------------------------------------------------------------ the origin's own statement


@pytest.mark.asyncio
async def test_keys_of_origin_reads_the_edges_of_the_keys() -> None:
    ch = RecordingCH().on("FROM loom.decision_sources FINAL", [{"memory_key": "decision:a"}])
    got = await decision_sources.keys_of_origin(
        ORG, NS, ["decision:b", "decision:a"], "chat", ch=ch
    )
    assert got == {"decision:a"}
    [stmt] = ch.statements("FROM loom.decision_sources FINAL")
    assert "namespace = {ns:String}" in stmt.sql and "state IN ('live', 'kept')" in stmt.sql
    assert "agent = 'loom-decisions'" in stmt.sql
    assert "proposal_id FROM loom.decision_proposals" in stmt.sql, "a proposal's edge is none"
    assert stmt.params["keys"] == ["decision:a", "decision:b"]
    assert stmt.params["df_origin"] == "chat"


@pytest.mark.asyncio
async def test_keys_of_any_origin_bind_none() -> None:
    ch = RecordingCH().on("FROM loom.decision_sources FINAL", [])
    assert await decision_sources.keys_of_origin(ORG, NS, ["decision:a"], RECORDED, ch=ch) == set()
    [stmt] = ch.statements("FROM loom.decision_sources FINAL")
    assert "origin =" not in stmt.sql and "df_origin" not in stmt.params


@pytest.mark.asyncio
async def test_keys_of_origin_with_no_keys_reads_nothing() -> None:
    ch = RecordingCH()
    assert await decision_sources.keys_of_origin(ORG, NS, [], "chat", ch=ch) == set()
    assert ch.statements() == []
