"""A search's source filter (`source_filter`): which sources `sources` and `kinds`
select among those the caller reads, where their documents live and the tags that mark
them there, and the one refusal of a name the caller cannot read, which tells no one
whether it exists."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Sequence
from typing import Any

import pytest

from server.core.errors import ValidationError, unknown_source
from server.knowledge.app import source_filter
from server.knowledge.app.search import HybridSearchQuery, _filters
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, home
from server.transport.mcp_refusals import refusal_result

ORG = "acme"
READABLE = ["team", "team-acl", "team-closed"]
# The live mirror of each readable namespace that has one.
MIRRORS = {"team-acl": "mirror-1"}


def _source(
    name: str,
    namespace: str = "team",
    *,
    kind: str = "wiki",
    access: str = "namespace",
) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=namespace,
        name=name,
        kind=kind,
        source_id=f"id-{name}",
        access=access,
        config={"paused": True} if name == "paused-docs" else {},
    )


# Every active source of the deployment, readable or not.
REGISTRY = [
    _source("team-wiki"),
    _source("team-docs", kind="drive"),
    _source("team-tickets", kind="tracker"),
    _source("paused-docs"),
    _source("restricted-docs", "team-acl", kind="drive", access=MIRRORED_ACCESS),
    _source("unhomed-docs", "team-closed", kind="drive", access=MIRRORED_ACCESS),
    _source("secret", "finance"),
]


def _stored(monkeypatch: pytest.MonkeyPatch, rows: list[KnowledgeSource]) -> list[tuple[Any, ...]]:
    """`rows` as the store's active sources, read as `selectable_sources_in` and
    `active_names_in` read them: only those of the caller's org and of the namespaces
    asked for, by the names and kinds sent, a mirrored one naming no mirror. Each read is
    recorded with what it was asked for."""
    reads: list[tuple[Any, ...]] = []

    async def selectable(
        org: str, namespaces: Sequence[str], *, names: Sequence[str] = (), kinds: Sequence[str] = ()
    ) -> list[KnowledgeSource]:
        reads.append(("sources", list(names), list(kinds)))
        return [
            s
            for s in rows
            if s.org == org
            and s.namespace in namespaces
            and (not names or s.name in names)
            and (not kinds or s.kind in kinds)
        ]

    async def readable_names(org: str, namespaces: Sequence[str]) -> list[str]:
        reads.append(("names",))
        return sorted({s.name for s in rows if s.org == org and s.namespace in namespaces})

    monkeypatch.setattr(source_filter.store, "selectable_sources_in", selectable)
    monkeypatch.setattr(source_filter.store, "active_names_in", readable_names)
    return reads


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> list[KnowledgeSource]:
    """The store's active sources (`_stored`), and the live mirrors of the namespaces
    asked for (`MIRRORS`)."""
    rows = list(REGISTRY)

    async def live(org: str, namespaces: list[str]) -> dict[str, str]:
        assert org == ORG
        return {ns: MIRRORS[ns] for ns in namespaces if ns in MIRRORS}

    _stored(monkeypatch, rows)
    monkeypatch.setattr(source_filter.mirrors, "live_mirrors", live)
    return rows


def _resolve(sources: Sequence[str] = (), kinds: Sequence[str] = (), **more: Any) -> Any:
    return asyncio.run(source_filter.resolve(ORG, READABLE, sources=sources, kinds=kinds, **more))


def _refusal(sources: list[str]) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        _resolve(sources)
    return refused.value


def test_an_unreadable_name_and_a_missing_one_get_the_same_bytes(
    registry: list[KnowledgeSource],
) -> None:
    """Fails when the refusal of a source that sits where the caller cannot read differs
    in any byte from that of a name no source has, or suggests an unreadable name."""
    there = json.dumps(_refusal(["secret"]).to_detail(), sort_keys=True)
    registry[:] = [s for s in registry if s.name != "secret"]
    nowhere = json.dumps(_refusal(["secret"]).to_detail(), sort_keys=True)
    assert there == nowhere
    detail = json.loads(there)
    assert (detail["reason"], detail["field"], detail["index"]) == ("unknown_source", "sources", 0)
    assert "secret" not in detail["nearest"] and "secret" not in detail["message"]


def test_the_refusal_suggests_readable_names_close_to_the_one_sent(
    registry: list[KnowledgeSource],
) -> None:
    """Fails when the suggestions hold an unreadable name or more than five, the message
    does not list them, names the entry sent, or the entry's place is not named."""
    refused = _refusal(["team-wiki", "team-wikki"])
    detail = refused.to_detail()
    assert detail["index"] == 1
    assert detail["nearest"][0] == "team-wiki" and len(detail["nearest"]) <= 5
    assert set(detail["nearest"]) <= {s.name for s in REGISTRY if s.namespace in READABLE}
    assert "Readable sources close to it: team-wiki" in refused.message
    assert "team-wikki" not in refused.message
    far = _refusal(["zzzzzzzz"])
    assert far.to_detail()["nearest"] == []
    assert "No readable source name is close to it" in far.message


def test_another_orgs_source_in_a_namespace_of_the_same_name_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another org registers `partner-wiki` on its own `team` namespace. Fails when the
    registry is read for any org but the caller's, so that source is selected by its name
    or its kind, or named among the suggestions."""
    _stored(
        monkeypatch,
        [_source("team-wiki"), dataclasses.replace(_source("partner-wiki"), org="globex")],
    )
    refused = _refusal(["partner-wiki"])
    detail = refused.to_detail()
    assert (detail["reason"], detail["index"]) == ("unknown_source", 0)
    assert "partner-wiki" not in detail["nearest"] and "partner-wiki" not in refused.message
    assert [s.name for s in _resolve(kinds=["wiki"]).sources] == ["team-wiki"]


def test_a_model_that_reads_only_the_tool_text_sees_the_suggestions() -> None:
    """Fails when the MCP refusal's text, which a host shows the model, leaves out the
    readable names the refusal suggests."""
    text = refusal_result(unknown_source("sources", 0, ["team-wiki", "team-docs"]))["content"][0][
        "text"
    ]
    assert "team-wiki" in text and "team-docs" in text


def test_sources_and_kinds_both_hold(registry: list[KnowledgeSource]) -> None:
    """Fails when a source must satisfy only one of `sources` and `kinds`, an unknown kind
    is refused, or a paused source is not selected."""
    both = _resolve(["team-wiki", "team-docs"], ["drive"])
    assert [s.name for s in both.sources] == ["team-docs"]
    by_kind = _resolve(kinds=["wiki"])
    assert {s.name for s in by_kind.sources} == {"team-wiki", "paused-docs"}
    none = _resolve(kinds=["calendar"])
    assert none.sources == () and none.homes == () and none.namespaces == frozenset()
    assert _resolve() is None


def test_a_filter_reads_only_the_sources_it_names(
    monkeypatch: pytest.MonkeyPatch, registry: list[KnowledgeSource]
) -> None:
    """Fails when a filter reads every source of the namespaces the caller reads, not
    those its names select, or with no name those of its kinds; when a name of another
    kind is refused as unknown; or when the readable names are read but to rank a
    refusal's suggestions."""
    reads = _stored(monkeypatch, registry)
    both = _resolve(["team-wiki", "team-docs"], ["drive"])
    assert [s.name for s in both.sources] == ["team-docs"]
    by_kind = {s.name for s in _resolve(kinds=["drive"]).sources}
    assert by_kind == {"team-docs", "restricted-docs", "unhomed-docs"}
    assert reads == [("sources", ["team-wiki", "team-docs"], []), ("sources", [], ["drive"])]
    reads.clear()
    _refusal(["team-wikki"])
    assert reads == [("sources", ["team-wikki"], []), ("names",)]


def test_the_homes_mark_a_sources_documents_where_they_live(
    registry: list[KnowledgeSource],
) -> None:
    """Fails when the selection's homes are not `sources.home`'s (a namespace source's
    name tag in its namespace, a mirrored source's id tag in its namespace's live mirror,
    which its registry row does not name), keep a mirrored source in a namespace with no
    live mirror, or the selection does not name the namespaces the sources sit in."""
    chosen = _resolve(["team-wiki", "restricted-docs", "unhomed-docs"])
    wiki, restricted = chosen.sources[0], chosen.sources[1]
    assert (wiki.name, restricted.name, restricted.mirror) == (
        "team-wiki",
        "restricted-docs",
        "mirror-1",
    )
    assert chosen.homes == tuple(sorted([home(wiki), home(restricted)]))
    assert chosen.homes == (
        ("mirror-1", "source-id:id-restricted-docs"),
        ("team", "source:team-wiki"),
    )
    assert chosen.namespaces == frozenset({"team", "team-acl", "team-closed"})


def test_one_read_of_the_sources_selects_for_several_filters_as_resolve_does(
    monkeypatch: pytest.MonkeyPatch, registry: list[KnowledgeSource]
) -> None:
    """Fails when `selectable` reads by name or kind, leaves a mirrored source unhomed, or
    when `select` keeps other sources than `resolve` keeps, or refuses a name with other
    bytes or suggestions."""
    reads = _stored(monkeypatch, registry)
    found = asyncio.run(source_filter.selectable(ORG, READABLE))
    assert reads == [("sources", [], [])]
    for names, kinds in ((["team-wiki", "team-docs"], ["drive"]), ([], ["drive"])):
        picked = source_filter.select(found, sources=names, kinds=kinds)
        assert picked == _resolve(names, kinds)
    assert ("mirror-1", "source-id:id-restricted-docs") in picked.homes
    with pytest.raises(ValidationError) as refused:
        source_filter.select(found, sources=["team-wikki"], kinds=[])
    assert refused.value.to_detail() == _refusal(["team-wikki"]).to_detail()


def test_a_source_name_keeps_documents_only_in_its_own_namespace(
    registry: list[KnowledgeSource],
) -> None:
    """Two namespaces each register a source named `notes`, a wiki in one and a drive in
    the other. Fails when a filter on the wiki kind, which also selects a source of the
    drive's namespace, keeps the drive's documents: the term binds each tag to its
    namespace, and leaves the tags alone first for the bloom index."""
    registry[:] = [
        _source("notes", "team"),
        _source("notes", "team-acl", kind="drive"),
        _source("handbook", "team-acl"),
    ]
    chosen = _resolve(kinds=["wiki"])
    assert chosen.homes == (("team", "source:notes"), ("team-acl", "source:handbook"))
    where, params = _filters(
        HybridSearchQuery(
            org=ORG,
            namespaces=tuple(READABLE),
            embedding_model="m",
            query_vec=[],
            top_k=5,
            source_homes=chosen.homes,
        )
    )
    [term] = [w for w in where if "src_homes" in w]
    assert term.startswith("hasAny(tags, {src_tags:Array(String)}) AND ")
    assert "arrayMap(t -> (namespace, t), tags)" in term
    assert params["src_tags"] == ["source:handbook", "source:notes"]
    # The drive in `team-acl` carries `source:notes`, a tag the filter names, but not in
    # its namespace: no pair keeps it.
    assert ("team-acl", "source:notes") not in params["src_homes"]


def test_a_later_page_selects_what_is_left_of_its_sources(
    registry: list[KnowledgeSource],
) -> None:
    """Fails when a page of a listing whose source was removed since its first page is
    refused, so its parked hits are lost, or the removed name selects anything."""
    registry[:] = [s for s in registry if s.name != "team-docs"]
    left = _resolve(["team-wiki", "team-docs"], refuse=False)
    assert [s.name for s in left.sources] == ["team-wiki"]
    assert _resolve(["team-docs"], refuse=False).homes == ()
    _refusal(["team-docs"])
