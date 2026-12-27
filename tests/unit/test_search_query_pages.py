"""A later page that is unknown, expired or of a version no reader serves answers no hits
with `page_expired` and runs no search: `search.query` reads the page before any section
and dispatches on its version. A memory leg's page runs the search, whose memory section
serves the page so read without reading it again; a page of the hits a reply budget cut
runs no section. `knowledge.search` serves only the latter."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search
from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import search_pages
from server.memory.app.loom_search import fanout, handler, parked, plan
from server.memory.app.loom_search.sections import Seen
from server.memory.app.search import output
from server.memory.app.search.output import page_expired_output

HANDLE = "page/0123456789abcdef0123@10"


class _Ran(Exception):
    """A section was about to run."""


@pytest.fixture
def legs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """The search's plan, which every section runs from, recorded instead of built: the
    page it was asked for and the parked page it was handed."""
    ran: list[tuple[str, Any]] = []

    async def record(
        input: SearchInput, *, parked: Any = None, served: Any = None, named: Any = None
    ) -> Any:
        if input.namespaces:
            assert named is not None
        ran.append((input.page, parked))
        raise _Ran

    monkeypatch.setattr(handler, "build_plan", record)
    return ran


def _parked(found: Any):
    async def read(op: str, org: str, namespace: str, handle: str) -> Any:
        assert op in ("search.query", "knowledge.search")
        assert (org, namespace, handle) == ("acme", "team", HANDLE)
        return found

    return read


@pytest.mark.parametrize(
    "found",
    [
        None,
        ("page/x", 10, {"v": 9, "hits": []}),
        ("page/x", 10, {"v": search_pages.PAGE_VERSION, "op": "decision.precedents", "hits": []}),
    ],
    ids=["none", "unknown_version", "another_ops"],
)
async def test_an_expired_page_runs_no_section(
    monkeypatch: pytest.MonkeyPatch, legs: list[tuple[str, Any]], found: Any
) -> None:
    """No page, one of a version no reader of this build serves, or a memory page another
    op's cut parked, whose hits are that op's items."""
    monkeypatch.setattr(parked, "read_page", _parked(found))
    out = await handler.handle_search(
        SearchInput(org="acme", namespace="team", query="policy", page=HANDLE)
    )
    assert legs == []
    body = out.model_dump(mode="json")
    assert body["abstain_code"] == "page_expired"
    # The memory section is the memory leg's own answer to an expired page.
    expired = page_expired_output().model_dump(mode="json")
    assert expired.pop("next_page") == ""
    assert body["memory"] == expired
    assert body["memory"]["results"] == [] and body["memory"]["abstain"] is True
    assert body["memory"]["abstain_code"] == "page_expired"
    assert body["memory"]["abstain_reason"] == search_pages.PAGE_EXPIRED_REASON
    assert body["knowledge"] == {} and body["conversations"] == {} and body["profile"] == {}
    assert out.coverage is not None and out.coverage.complete is False
    assert [(leg.leg, leg.state) for leg in out.coverage.legs] == [("memory", "not_found")]


async def test_a_live_page_runs_the_search_with_the_page_it_read(
    monkeypatch: pytest.MonkeyPatch, legs: list[tuple[str, Any]]
) -> None:
    page = ("page/x", 10, {"v": search_pages.PAGE_VERSION, "hits": []})
    monkeypatch.setattr(parked, "read_page", _parked(page))
    with pytest.raises(_Ran):
        await handler.handle_search(
            SearchInput(org="acme", namespace="team", query="policy", page=HANDLE)
        )
    assert legs == [(HANDLE, page)]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["team"], "team"),
        (["unknown", "team", "home"], "home"),
        (["team", "another", "home"], "team"),
        (["unknown", "team", "another"], "team"),
        (["unknown"], None),
    ],
)
async def test_a_memory_page_uses_the_first_search_address_with_the_current_grants(
    monkeypatch: pytest.MonkeyPatch,
    legs: list[tuple[str, Any]],
    names: list[str],
    expected: str | None,
) -> None:
    """An agent continues at home even when a team search parked its hits in that team."""
    checked: list[list[str]] = []
    read: list[str] = []
    page = ("page/x", 10, {"v": search_pages.PAGE_VERSION, "hits": []})

    async def readable(org: str, namespace: str, asked: list[str]) -> Any:
        assert (org, namespace) == ("acme", "home")
        checked.append(asked)
        allowed = [n for n in asked if n != "unknown"]
        return allowed, len(asked) - len(allowed)

    async def read_page(
        op: str, org: str, namespace: str, handle: str, *, reply_namespace: str | None = None
    ) -> Any:
        assert (op, org, handle) == ("search.query", "acme", HANDLE)
        assert reply_namespace == ("home" if namespace != "home" else None)
        read.append(namespace)
        return page

    monkeypatch.setattr(plan, "readable_named", readable)
    monkeypatch.setattr(plan.settings, "memory_search_fanout_max_namespaces", 1)
    monkeypatch.setattr(parked, "read_page", read_page)
    asked = SearchInput(
        org="acme",
        namespace="home",
        namespaces=names,
        sections=["memory"],
        query="policy",
        page=HANDLE,
    )
    if expected is None:
        out = await handler.handle_search(asked)
        assert out.abstain_code == "page_expired" and not legs
        assert not read
    else:
        with pytest.raises(_Ran):
            await handler.handle_search(asked)
        assert read == [expected]
        assert legs == [(HANDLE, page)]
    assert checked == [names]


@pytest.mark.parametrize("stored_in", ["home", "team"])
@pytest.mark.parametrize(
    "version", [search_pages.PAGE_VERSION, parked.PAGE_VERSION_REFS, parked.PAGE_VERSION_RECENT]
)
async def test_continuing_with_the_same_names_uses_the_address_of_that_kind_of_page(
    monkeypatch: pytest.MonkeyPatch, legs: list[tuple[str, Any]], stored_in: str, version: int
) -> None:
    """A named search can store its memory leg and its own reply in different places."""
    blob = {"v": version, "first_page_scope": {}, "hits": []}
    calls = []

    async def readable(org: str, namespace: str, asked: list[str]) -> Any:
        assert (org, namespace, asked) == ("acme", "home", ["team"])
        return ["team"], 0

    class Pages:
        async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
            assert (params["org"], params["key"]) == ("acme", HANDLE.split("@")[0])
            calls.append(params)
            if stored_in in (params["ns"], params.get("reply_ns")):
                return {"namespace": stored_in, "content": json.dumps(blob)}
            return None

    async def reply(input: SearchInput, found: search_pages.ParkedPage) -> None:
        assert input.namespace == "home" and found[2] == blob
        raise _Ran

    reader = (
        "search_query_page" if version == parked.PAGE_VERSION_REFS else "search_query_recent_page"
    )
    monkeypatch.setattr(parked, reader, reply)
    monkeypatch.setattr(parked, "get_client", Pages)
    monkeypatch.setattr(plan, "readable_named", readable)
    monkeypatch.setattr(search_pages, "_PAGE_RETRY_DELAYS", ())
    asked = SearchInput(
        org="acme", namespace="home", namespaces=["team"], query="policy", page=HANDLE
    )
    memory = version == search_pages.PAGE_VERSION
    if stored_in == ("team" if memory else "home"):
        with pytest.raises(_Ran):
            await handler.handle_search(asked)
        assert bool(legs) is memory
    else:
        out = await handler.handle_search(asked)
        assert out.abstain_code == "page_expired" and not legs
    assert len(calls) == 1


async def test_the_memory_section_serves_the_page_the_handler_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memory leg's input carries the page, and serving it reads no page again: the
    first check of the page it holds refuses here, before any other read."""

    async def unread(*_: Any) -> Any:
        raise AssertionError("the page was read again")

    monkeypatch.setattr(search_pages, "read_parked", unread)
    page = ("page/x", 10, {"first_page_scope": [], "hits": []})
    plan: Any = SimpleNamespace(
        input=SearchInput(org="acme", namespace="team", query="policy", page=HANDLE),
        org="acme",
        namespace="team",
        namespaces=("team",),
        query="policy",
        top_k=5,
        namespace_scope="this",
        parked=page,
        exclude=Seen(),
        named=None,
    )
    asked = fanout._memory_input(plan)
    assert asked._parked is page
    reviewed = MemorySearchInput(
        org="acme", namespace="team", query="policy", page=HANDLE, reviewed_only=True
    )
    reviewed._parked = page
    with pytest.raises(ValidationError, match="this page was searched without it"):
        await output._serve_parked_page(reviewed)


async def test_a_first_page_reads_no_parked_page(
    monkeypatch: pytest.MonkeyPatch, legs: list[tuple[str, Any]]
) -> None:
    async def unread(*_: Any) -> Any:
        raise AssertionError("a first page reads no parked page")

    monkeypatch.setattr(parked, "read_page", unread)
    with pytest.raises(_Ran):
        await handler.handle_search(SearchInput(org="acme", namespace="team", query="policy"))
    assert legs == [("", None)]


async def test_a_page_of_cut_hits_runs_no_section(
    monkeypatch: pytest.MonkeyPatch, legs: list[tuple[str, Any]]
) -> None:
    page = ("page/x", 3, {"v": parked.PAGE_VERSION_REFS, "refs": []})
    served: list[Any] = []

    async def serve(input: SearchInput, found: Any) -> Any:
        served.append(found)
        return None  # parked for another principal

    monkeypatch.setattr(parked, "read_page", _parked(page))
    monkeypatch.setattr(parked, "search_query_page", serve)
    out = await handler.handle_search(
        SearchInput(org="acme", namespace="team", query="policy", page=HANDLE)
    )
    assert legs == [] and served == [page]
    assert out.abstain_code == "page_expired"


@pytest.mark.parametrize(
    "found",
    [
        None,
        # A memory leg's page, which no knowledge search serves.
        ("page/x", 1, {"v": search_pages.PAGE_VERSION, "hits": []}),
        # A page of another op's cut.
        ("page/x", 1, {"v": parked.PAGE_VERSION_REFS, "op": "search.query", "refs": []}),
    ],
)
async def test_knowledge_search_answers_a_page_it_does_not_serve_expired(
    monkeypatch: pytest.MonkeyPatch, found: Any
) -> None:
    async def searched(*_: Any) -> Any:
        raise AssertionError("a page runs no search")

    monkeypatch.setattr(knowledge_search, "_knowledge_search", searched)
    monkeypatch.setattr(parked, "read_page", _parked(found))
    out = await knowledge_search.handle_knowledge_search(
        KnowledgeSearchInput(org="acme", namespace="team", query="policy", page=HANDLE)
    )
    assert out.results == [] and out.abstain_code == "page_expired"
    assert out.model_dump(mode="json")["abstain_code"] == "page_expired"
    assert out.coverage is not None and out.coverage.complete is False
    assert out.coverage.legs[0].hits == 0


def test_an_answer_with_no_page_carries_no_abstain_code() -> None:
    out = knowledge_search.KnowledgeSearchOutput(results=[], embedding_model="m")
    assert "abstain_code" not in out.model_dump(mode="json")
