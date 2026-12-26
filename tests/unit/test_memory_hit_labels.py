"""Each memory hit an answer serves names its audience label from one lookup over the
namespaces the hits are stored in; a row kept for one user reads `personal`, a hit whose
leg read no user of its row reads `unknown`, a hit taken up from another namespace is
labelled too, as is the caller's private note, and a row that may be stored in a shadow
the request reads is labelled by the shadow, on a page served from parked hits too. Only
the ops that serve memory hits label them: a search run inside another read makes no
lookup."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import audience_label
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.read_envelope import Coverage
from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app.ask import handler as ask_handler
from server.memory.app.loom_search import fanout
from server.memory.app.loom_search import handler as loom_search_handler
from server.memory.app.search import handler, past_time
from server.memory.app.search.hit_labels import label_memory_hits
from server.memory.app.served_reads import served_hits

ORG = "acme"
LABELS = {
    "team": "internal",
    "other": "group:eng",
    "team~derived": "group:ops",
    "ana-home": "personal",
}


def _hit(key: str, *, namespace: str = "", user_id: str | None = "-") -> _MemorySearchHit:
    """A hit whose leg read its row's identity, the row kept for `user_id`; None for a hit
    whose leg read none."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="rotate the logs",
        distance=0.1,
        similarity=0.9,
        namespace=namespace,
    )
    if user_id is not None:
        hit._row_identity = ("writer", user_id, "-")
    return hit


@pytest.fixture
def readable() -> dict[str, tuple[int, ...]]:
    """The derived shadows the request's label scope reads, with their label sets."""
    return {}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, readable: dict[str, tuple[int, ...]]) -> list[set[str]]:
    """The namespace sets each `audience_labels` call was asked for; the request's label
    scope reads the shadows `readable` names."""
    asked: list[set[str]] = []

    async def labels(org: str, namespaces: Iterable[str]) -> dict[str, str]:
        assert org == ORG
        asked.append(set(namespaces))
        return {ns: LABELS[ns] for ns in asked[-1]}

    async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
        assert org == ORG and targets is not None
        return LabelScope(targets=tuple(sorted(targets)), shadows=dict(readable))

    monkeypatch.setattr(audience_label, "audience_labels", labels)
    monkeypatch.setattr(label_scope, "scope", scope)
    return asked


def _labelled(hits: list[_MemorySearchHit]) -> list[str]:
    asyncio.run(label_memory_hits(ORG, "team", hits))
    return [h.audience_label for h in hits]


def test_every_hit_is_labelled_from_one_lookup(calls: list[set[str]]) -> None:
    hits = [
        _hit("home"),
        _hit("shared", user_id=""),
        _hit("elsewhere", namespace="other"),
        _hit("mine", user_id="alice"),
    ]
    assert _labelled(hits) == ["internal", "internal", "group:eng", "personal"]
    assert calls == [{"team", "other"}]
    assert hits[2].model_dump()["audience_label"] == "group:eng"


def test_a_hit_whose_leg_read_no_user_of_its_row_reads_unknown(calls: list[set[str]]) -> None:
    """Fails when a hit with no row identity and no wire `user_id` (a summary, a record)
    reads its namespace's label: its row may be one user's, which reads `personal`."""
    summary = _hit("summary:s1", user_id=None)
    pointed = _hit("pointed", namespace="other", user_id=None)
    pointed.user_id = "alice"  # a point-read filled the wire's identity
    unread = _hit("record:r1", namespace="other", user_id=None)
    assert _labelled([summary, pointed, unread]) == ["unknown", "personal", "unknown"]
    assert calls == [{"other"}]
    calls.clear()
    assert _labelled([summary]) == ["unknown"] and calls == []


def test_no_hit_makes_no_lookup(calls: list[set[str]]) -> None:
    assert _labelled([]) == [] and calls == []


def test_a_hit_that_may_be_a_shadow_row_is_labelled_by_the_shadow(
    calls: list[set[str]], readable: dict[str, tuple[int, ...]]
) -> None:
    """Fails when a hit of a namespace whose derived shadow the request's label scope
    reads is labelled by the namespace alone: the legs keep no record of which holds it,
    and the namespace's label can be wider than the shadow's. A shadow with no set the
    request reads, or another namespace's, changes nothing."""
    readable.update({"team~derived": (7,), "other~derived": ()})
    assert _labelled([_hit("home"), _hit("o", namespace="other")]) == ["group:ops", "group:eng"]
    assert calls == [{"team~derived", "other"}]
    readable.clear()
    readable["elsewhere~derived"] = (7,)
    assert _labelled([_hit("home"), _hit("o", namespace="other")]) == ["internal", "group:eng"]


def test_a_label_scope_that_cannot_be_read_labels_every_hit_unknown(
    calls: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unread label scope fails the read, or labels a hit that may be a
    shadow row by its namespace."""

    async def unread(org: str, targets: Iterable[str] | None) -> LabelScope:
        raise ConnectionError("grants unread")

    monkeypatch.setattr(label_scope, "scope", unread)
    assert _labelled([_hit("home"), _hit("mine", user_id="alice")]) == ["unknown", "unknown"]
    assert calls == []


def test_the_memory_search_op_labels_its_hits_and_a_nested_search_does_not(
    calls: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search run inside another read (a fallback pass, an ask pool, a write
    path's duplicate check) pays a label lookup whose labels no reply serves, or when the
    op leaves a hit, one taken up from another namespace or the caller's private note
    included, unlabelled."""
    found = MemorySearchOutput(
        results=[_hit("home")],
        taken_up_results=[_hit("taken", namespace="other")],
        private_results=[_hit("note", namespace="ana-home")],
        embedding_model="m",
    )

    async def search(input: MemorySearchInput) -> MemorySearchOutput:
        return found

    async def not_ended(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(handler, "_memory_search", search)
    asked = MemorySearchInput(org=ORG, namespace="team", query="logs")
    nested = asyncio.run(handler.handle_memory_search(asked))
    assert calls == [] and nested.results[0].audience_label == "unknown"
    monkeypatch.setattr(handler.scan_ceiling, "refuse_search", lambda *_a: None)
    monkeypatch.setattr(handler.serve_line, "mark_ended", not_ended)
    served = asyncio.run(handler.handle_memory_search_op(asked))
    assert calls == [{"team", "other", "ana-home"}]
    assert [h.audience_label for h in served_hits(served)] == [
        "internal",
        "group:eng",
        "personal",
    ]


def test_a_parked_page_labels_its_hits_from_the_request_s_own_label_scope(
    calls: list[set[str]], readable: dict[str, tuple[int, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page served from parked hits, whose search builds no label scope,
    labels a hit by its namespace where the request reads the namespace's shadow: the
    parked row may be the shadow's, whose label is the narrower."""
    readable["team~derived"] = (7,)
    parked = MemorySearchOutput(results=[_hit("home")], embedding_model="m")

    async def page(input: MemorySearchInput) -> MemorySearchOutput:
        assert input.page == "handle"
        return parked

    async def not_ended(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(handler, "_memory_search", page)
    monkeypatch.setattr(handler.serve_line, "mark_ended", not_ended)
    asked = MemorySearchInput(org=ORG, namespace="team", query="logs", page="handle")
    served = asyncio.run(handler.handle_memory_search_op(asked))
    assert [h.audience_label for h in served.results] == ["group:ops"]
    assert calls == [{"team~derived"}]


def test_the_memory_ask_op_labels_the_memories_it_lists(
    calls: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def ask(input: MemoryAskInput) -> MemoryAskOutput:
        return MemoryAskOutput(answer="", results=[_hit("home"), _hit("o", namespace="other")])

    monkeypatch.setattr(ask_handler, "handle_memory_ask", ask)
    asked = MemoryAskInput(org=ORG, namespace="team", query="q")
    out = asyncio.run(ask_handler.handle_memory_ask_op(asked))
    assert [h.audience_label for h in out.results] == ["internal", "group:eng"]
    assert calls == [{"team", "other"}]


def test_the_search_query_memory_leg_labels_its_hits(
    calls: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    found = MemorySearchOutput(
        results=[_hit("home"), _hit("repo", namespace="other")],
        private_results=[_hit("note", namespace="ana-home")],
        embedding_model="m",
    )

    async def memory(input: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        return found

    async def kept(*args: Any) -> None:
        return None

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory)
    monkeypatch.setattr(fanout, "drop_off_line_search_hits", kept)
    monkeypatch.setattr(fanout, "_memory_input", lambda plan: None)
    plan = SimpleNamespace(
        org=ORG,
        namespace="team",
        named=None,
        namespaces=("team",),
        namespace_scope="this",
        instants=None,
        repo_namespace="",
        namespaces_skipped=[],
        input=SimpleNamespace(page="", include_scoped=False),
    )
    section = asyncio.run(fanout._MemorySection().run(plan))  # type: ignore[arg-type]
    assert [h.audience_label for h in served_hits(section.value)] == [
        "internal",
        "group:eng",
        "personal",
    ]
    assert calls == [{"team", "other", "ana-home"}]


def test_a_search_query_at_another_time_labels_its_memory_hits(
    calls: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `search.query` with a time field serves its memory hits unlabelled, as
    `unknown`, where `memory.search` with the same fields labels them."""
    found = MemorySearchOutput(
        results=[_hit("home"), _hit("mine", user_id="alice")],
        taken_up_results=[_hit("taken", namespace="other")],
        embedding_model="m",
        coverage=Coverage(complete=True, summary=""),
    )

    async def search_at(input: MemorySearchInput, *_args: Any, **_kwargs: Any) -> Any:
        return found

    monkeypatch.setattr(past_time, "search_at", search_at)
    asked = SearchInput(
        org=ORG, namespace="team", query="logs", as_of=datetime(2026, 1, 1, tzinfo=UTC)
    )
    memory: dict[str, Any] = dict(asyncio.run(loom_search_handler.handle_search(asked)).memory)
    assert [h["audience_label"] for h in [*memory["results"], *memory["taken_up_results"]]] == [
        "internal",
        "personal",
        "group:eng",
    ]
    assert calls == [{"team", "other"}]
