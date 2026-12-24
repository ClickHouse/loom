"""Every read a parity check may send is an op the server serves to a viewer and that
writes nothing: the list, not the token, keeps the replay read-only, so a change that
makes a listed op a write fails here. The server rules the SDK copies hold too: the most
matches `entity.history` lists, and the fields and figures each op refuses, ignores or
leaves out with `known_as_of`, which a check reads only for the present."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import loom.ops
import pytest
from loom.parity import signals
from loom.parity.signals import CHECK_OPS

from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeSearchInput,
)
from server.knowledge.app import document_reads, past_time
from server.memory.app import entity_history
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME

PAST = datetime(2026, 11, 2, 10, tzinfo=UTC)
# A value of each field `knowledge.search` refuses with `known_as_of` that asks for it.
SEARCH_ASKS: dict[str, Any] = {
    "expand": {"links": {}},
    "order": "recent",
    "cursor": "c1",
    "namespaces": ["docs", "eng"],
    "namespace_scope": "all_mine",
    "live_sources": [{"namespace": "docs", "name": "tickets"}],
    "glossary": True,
    "linked_to": {"address": "doc:a"},
    "not_linked": {"relations": ["blocks"], "direction": "out"},
    "sources": ["wiki"],
    "kinds": ["gdrive"],
    "date": "created",
    "recheck_permissions": 5,
}
# The same for `knowledge.get`, which refuses them before it reads.
GET_ASKS: dict[str, Any] = {
    "fresh": True,
    "include_turns": True,
    "turns_cursor": "t1",
    "machine_authored": "exclude",
}
# Its fields a past answer does not apply, named in its `ignored_args`: links and facets
# are read as they stand now.
GET_UNAPPLIED: dict[str, Any] = {"links": {"depth": 1}, "explain": "facets"}
# Several documents, each read as it stands now: no past time is sent beside them.
ITEMS = [{"source_uri": "doc:a"}, {"source_uri": "doc:b"}]


def get_input(**fields: Any) -> KnowledgeGetInput:
    return KnowledgeGetInput.model_validate(
        {"org": "acme", "namespace": "docs", "source_uri": "doc:a", "known_as_of": PAST, **fields}
    )


def test_every_check_op_is_a_served_viewer_read() -> None:
    for name in sorted(CHECK_OPS):
        op = OPERATIONS_BY_NAME.get(name)
        assert op is not None, f"{name} is not served"
        assert op.required_role == Role.VIEWER, name
        # `read_only` would also refuse an audited read, such as a live read: still a read.
        assert not op.writes, name
        # A check's arguments are checked against the SDK's own table of the op's fields.
        assert name in loom.ops.OPS, f"the SDK does not know {name}"


def test_entity_matches_are_cut_at_the_servers_cap() -> None:
    assert signals.ENTITY_MATCHES_MAX == entity_history.MATCHES_SHOWN


@pytest.mark.parametrize(("field", "value"), SEARCH_ASKS.items())
def test_a_search_field_read_for_the_present_is_refused_at_a_past_time(
    field: str, value: Any
) -> None:
    assert set(SEARCH_ASKS) == set(signals._PRESENT_FIELDS["knowledge.search"])
    assert signals._PRESENT_FIELDS["knowledge.search"][field](value)
    sent = {"org": "acme", "namespace": "docs", "query": "q", "known_as_of": PAST, field: value}
    with pytest.raises(PastTimeUnsupportedError):
        past_time.check_search(KnowledgeSearchInput.model_validate(sent))


@pytest.mark.parametrize(("field", "value"), GET_ASKS.items())
async def test_a_get_field_read_for_the_present_is_refused_at_a_past_time(
    field: str, value: Any
) -> None:
    listed = {*GET_ASKS, *GET_UNAPPLIED, "items", "include_superseded"}
    assert listed == set(signals._PRESENT_FIELDS["knowledge.get"])
    assert signals._PRESENT_FIELDS["knowledge.get"][field](value)
    # `knowledge.get` refuses it before any read.
    with pytest.raises(PastTimeUnsupportedError):
        await document_reads.handle_knowledge_get(get_input(**{field: value}))


async def test_a_past_get_of_several_items_is_refused() -> None:
    assert signals._PRESENT_FIELDS["knowledge.get"]["items"](ITEMS)
    with pytest.raises(ValidationError) as refused:
        await document_reads.handle_knowledge_get(get_input(source_uri="", items=ITEMS))
    assert refused.value.extra["reason"] == "items_with_source_uri"


async def test_a_past_get_refuses_deleted_rows() -> None:
    assert signals._PRESENT_FIELDS["knowledge.get"]["include_superseded"](True)
    with pytest.raises(ValidationError):
        await past_time.get_past(get_input(include_superseded=True))


async def test_a_past_get_ignores_links_and_holds_no_facets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A past read's answer names `links` and `explain` in `ignored_args` and holds no
    facets, so a check that asks for links, explained facets or a figure under `/facets`
    reads the present."""
    assert all(signals._PRESENT_FIELDS["knowledge.get"][f](v) for f, v in GET_UNAPPLIED.items())

    async def past(input: KnowledgeGetInput) -> KnowledgeGetOutput:
        return KnowledgeGetOutput(found=True, source_uri=input.source_uri)

    async def facets(*args: object) -> None:
        raise AssertionError("a past read reads no facets")

    monkeypatch.setattr(past_time, "get_past", past)
    monkeypatch.setattr(document_reads, "_facets", facets)
    answer = await document_reads.handle_knowledge_get(get_input(**GET_UNAPPLIED))
    assert answer.ignored_args == list(GET_UNAPPLIED)
    assert all(getattr(answer, f) is None for f in signals._PRESENT_FIGURES["knowledge.get"])
