"""A source profile's block and strip rules against a ClickHouse server, through the
profile, sync write, fetch, search and preview calls in this process: an issue thread
whose second comment, by a listed author, holds a verdict block and whose third, by
another author, holds one with another outcome gets the second comment's outcome as its
facet, explained with that block and its author, and the block's link; the other block
sets nothing and is counted untrusted; an edit of the listed block upstream changes the
facet at the next sync, and its removal removes the facet and the link. The tracker's
footer a strip rule names is in no chunk, search hit or fetched text, and a dry run of
the rule over copies stored with it lists the strip and writes nothing.

A defect these fail on: a derive that reads the turn map before the write stores it (no
author, so no facet), a strip that leaves its turns where they were, a block link the
next derive neither rewrites nor removes, and a copy stored or indexed with the text its
profile strips. The parse and trust cases are the unit tests' (`test_machine_blocks.py`,
`test_source_profile_blocks.py`, `test_boilerplate_strip.py`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import itertools
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeSearchInput
from server.knowledge.app import (
    document_reads,
    item_links_read,
    item_links_write,
    knowledge_search,
    links_expand,
    source_access,
    source_profile,
    source_sync,
)
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import item_links as links_store
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
TICKET: dict[str, Any] = {
    "id": "ticket_refs",
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
VERDICT: dict[str, Any] = {
    "id": "verdict",
    "version": 1,
    "marker": "verdict",
    "format": "kv",
    "fields": {
        "outcome": {"type": "keyword"},
        "related": {
            "type": "keyword",
            "link": {"relation": "references", "extractor": "ticket_refs"},
        },
    },
    "required": ["outcome"],
    "authors": ["ada@example.com"],
}
OUTCOME: dict[str, Any] = {
    "id": "outcome",
    "field": "outcome",
    "type": "keyword",
    "rule": {"kind": "block", "block": "verdict", "key": "outcome"},
}
FOOTER: dict[str, Any] = {"id": "footer", "pattern": r"(?m)^-- sent by the tracker$"}
BLOCKS = SourceProfile.model_validate(
    {"extractors": [TICKET], "blocks": [VERDICT], "facets": [OUTCOME]}
)
PROFILE = SourceProfile.model_validate(
    {"extractors": [TICKET], "blocks": [VERDICT], "facets": [OUTCOME], "boilerplate": [FOOTER]}
)
ISSUE = "https://tracker.example.com/acme/41"
ASSERTER = f"block:{NAME}/verdict@1"
SIGNATURE = "-- sent by the tracker"
PEOPLE = (
    Participant("Cy Reporter", "cy@example.com", "u1"),
    Participant("Ada Admin", "ada@example.com", "u2"),
    Participant("Bo Builder", "bo@example.com", "u3"),
)
_TIMES = itertools.count(1)


def _verdict(outcome: str, related: str = "") -> str:
    lines = [f"outcome: {outcome}", *([f"related: {related}"] if related else [])]
    return "```verdict\n" + "\n".join(lines) + "\n```"


def _thread(*comments: str) -> tuple[str, TurnMap]:
    """The issue's text, one comment by each of PEOPLE in turn, each ending in the
    tracker's footer, and the map of who wrote which comment."""
    text, turns = "", []
    for n, body in enumerate(comments):
        passage = f"{PEOPLE[n].name}: {body}\n{SIGNATURE}"
        start = len(text)
        text += passage + "\n\n"
        said = datetime(2026, 1, 1, n, tzinfo=UTC)
        turns.append(
            Turn(n + 1, PEOPLE[n].name, n, None, None, said, start, start + len(passage), "", None)
        )
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    m = TurnMap(
        "chat", "issue_thread", stamp, "turn", None, "", "", PEOPLE, tuple(turns), (), False
    )
    return text, m


ADA_SAYS = "Fixed in the release.\n" + _verdict("fixed", "OPS-7")
BO_SAYS = "Not for me.\n" + _verdict("duplicate")


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


async def _as[T](org: str, role: Role, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited as a person of `org` with `role` in NS."""
    caller = AuthInfo(
        subject="ops@example.com", org=org, namespaces=(NS,), roles=(role,), is_service_account=True
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _source(ch_client: Any, org: str) -> KnowledgeSource:
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    return src


async def _synced(src: KnowledgeSource, *comments: str) -> str:
    """The issue written as the source's sync writes it, with its turn map, at a later
    change time than the last; its links and facets derived. Answers the text sent."""
    text, turns = _thread(*comments)
    changed = (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=next(_TIMES))).isoformat()
    item = {"id": "41", "name": "Checkout fails", "modifiedTime": changed}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src,
            item,
            ISSUE,
            text,
            ingested_format="",
            turn_map=turns,
            # A discussion, whose turn map the link derivation reads.
            extra_metadata={"source_item_type": "issue_thread"},
        )
    await drain()
    return text


async def _get(org: str, **kw: Any) -> dict[str, Any]:
    out = await _as(
        org,
        Role.VIEWER,
        lambda: document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=org, namespace=NS, source_uri=ISSUE, **kw)
        ),
    )
    return out.model_dump()


async def _block_links(org: str) -> list[tuple[str, str, str]]:
    """The live links of the issue the verdict block asserts: (relation, to, authority)."""
    owned = (await links_store.live_owned(org, NS, [ISSUE])).get(ISSUE, {})
    return sorted(
        (r.relation, r.to_address, r.authority)
        for r in owned.values()
        if r.asserter == ASSERTER and not r.removed
    )


def _counts(ch_client: Any, org: str) -> dict[str, int]:
    rows = ch_client.query(
        "SELECT counts FROM loom.item_derivations FINAL "
        "WHERE org = {org:String} AND source_uri = {uri:String}",
        parameters={"org": org, "uri": ISSUE},
    ).result_rows
    (row,) = rows
    return dict(row[0])


def _chunks(ch_client: Any, org: str) -> list[str]:
    """Every chunk version of the org's items, superseded ones too."""
    rows = ch_client.query(
        "SELECT content FROM loom.chunks WHERE org = {org:String}", parameters={"org": org}
    ).result_rows
    return [r[0] for r in rows]


async def _searched(org: str, query: str) -> list[Any]:
    """The hits a hybrid search of NS for `query` serves."""
    input = KnowledgeSearchInput(
        org=org,
        namespace=NS,
        namespace_scope="this",
        query=query,
        search_mode="hybrid",
        collapse_sections=False,
        top_k=10,
    )
    request = knowledge_search.SearchRequest(input, (NS,), ())

    async def run() -> list[Any]:
        plan = await source_access.prepare(org, [NS], keeps_stale=True)
        return list((await knowledge_search.run_checked_search(request, plan)).output.results)

    return await _as(org, Role.VIEWER, run)


async def test_a_listed_authors_block_sets_the_facet_and_link_and_follows_its_edits(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("blocks-sync")
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
        await _synced(src, "Checkout fails on submit.", ADA_SAYS, BO_SAYS)
        first = await _get(org, explain="facets")
        linked = await _block_links(org)
        counts = _counts(ch_client, org)
        hits = await _searched(org, "checkout fails sent by the tracker")
        edited = "Fixed in the release.\n" + _verdict("released", "OPS-7")
        await _synced(src, "Checkout fails on submit.", edited, BO_SAYS)
        after_edit = await _get(org)
        await _synced(src, "Checkout fails on submit.", "Fixed in the release.", BO_SAYS)
        after_removal = await _get(org)
        unlinked = await _block_links(org)
    stored = first["content"]
    assert first["facets"] == {"outcome": ["fixed"]}
    (explained,) = first["facet_explain"]
    assert (explained["block"], explained["author"]) == ("verdict@1", "ada admin")
    start, end = explained["span"]
    assert stored[start:end] == _verdict("fixed", "OPS-7")
    assert linked == [("references", "https://tracker.example.com/OPS/7", "lead")]
    assert counts.get("block_untrusted") == 1
    assert SIGNATURE not in stored and stored.startswith("Cy Reporter: Checkout fails")
    assert hits and all(h.source_uri == ISSUE and SIGNATURE not in h.content for h in hits)
    assert not [c for c in _chunks(ch_client, org) if SIGNATURE in c]
    assert after_edit["facets"] == {"outcome": ["released"]}
    assert "facets" not in after_removal
    assert unlinked == []


async def test_a_dry_run_lists_the_strip_and_writes_nothing(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("blocks-preview")
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, BLOCKS))
        text = await _synced(src, "Checkout fails on submit.", ADA_SAYS)
        before = _chunks(ch_client, org)
        got = await _as(org, Role.WRITER, lambda: source_profile.preview(src, PROFILE))
        after = _chunks(ch_client, org)
    (item,) = got.items
    assert [(s.rule, s.excerpt) for s in item.stripped or ()] == [("footer", SIGNATURE)] * 2
    assert [(b.block, b.author, b.trusted) for b in item.blocks or ()] == [
        ("verdict", "ada admin", True)
    ]
    assert got.totals["stripped"] == 2
    assert sorted(after) == sorted(before) and any(SIGNATURE in c for c in before)
    assert text.count(SIGNATURE) == 2
