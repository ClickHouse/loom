"""The shard twins of main's joined, term and learnings reads on a Postgres database and
content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads): each test writes one
fixture through main's Postgres-mode tables, copies it to its shard with `cutover_org`, and
finds the twin's answer equal to main's for the same call. The maps of a source's
transcripts, the parse records, the edges, the corpus statistics, the lexical ranking, the
postings report and a worker copy's source state answer as main's, and a deleted
document's rows are in none of the reads that serve live documents alone; a read by target
answers while a namespace its caller does not read restores, and so does the org's postings
report while any namespace restores. A decided rule whose document has no head in Postgres
is given one before the copy, so its shard check answers as main's headless fallback does,
and step 0 leaves headless what Postgres cannot hold or an erasure names without stopping
the copy, reading the rows of those with no head a page of the copy's at a time."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core import ch, content_directory, pg, request_work
from server.core.errors import NamespaceRestoring
from server.core.vectors.prefix import parse_prefix_label, project
from server.embedding import content as content_embedding
from server.knowledge.app import bm25, content_cutover, content_hit_documents, hit_documents
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import document_links as link_rules
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
from server.knowledge.store import (
    chunk_terms,
    discussion_turns,
    document_links,
    document_parses,
    pg_documents,
    shard_links,
    shard_parses,
    shard_terms,
    shard_turns,
)
from server.knowledge.store import content_cutover as cutover_store
from server.memory.app import assistant_learnings, stack_knowledge
from server.memory.domain.assistant_rules import SOURCE_KIND as ASSISTANT_RULE_KIND
from server.memory.store import learnings
from server.settings import settings
from tests.integration import test_content_cutover_pg as cut
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = cut.NS


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


def _model() -> str:
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None
    return parsed[1]


async def _doc(
    org: str,
    uri: str,
    version: int,
    *,
    tags: list[str],
    metadata: dict[str, Any] | None = None,
    revision: int = 1,
    deleted: bool = False,
    ns: str = NS,
    text: str = "",
    **columns: Any,
) -> int:
    """A document as main keeps it, its `loom.documents` row and its head holding the same
    fields (`columns` too), deleted by a tombstone one version on when `deleted`: the
    version of its head."""
    text = text or f"text of {uri}\n"
    row = {
        "tags": tags,
        "metadata": json.dumps(metadata or {}),
        "doc_id": uuid.uuid4(),
        "agent": "importer",
        "user_id": "ana",
        "title": f"title of {uri}",
        **columns,
    }
    await cut._document(org, ns, uri, version, text, revision=revision, **row)
    await cut._main_chunks(org, uri, version, text, revision=revision, ns=ns)
    head = version
    if deleted:
        head = version + 1
        await cut._document(
            org, ns, uri, head, text, revision=revision, superseded_at=cut._now(), **row
        )
    await cut._main_head(
        org,
        uri,
        head,
        text,
        revision=revision,
        chunks=version,
        deleted=deleted,
        ns=ns,
        **{**row, "doc_id": str(row["doc_id"])},
    )
    return head


async def test_a_decided_rule_with_no_head_reaches_its_shard(shards: Shards) -> None:
    """A promoted rule copied from ClickHouse whose `learning://` document main keeps with
    no Postgres head is served by main's headless fallback; the cutover gives the document a
    head before it copies the namespace, so the shard's check answers the same."""
    org = unique_org("twin-rules")
    f = await cut._populate(org)
    cid = uuid.uuid4()
    await pg.execute(
        "INSERT INTO loom.learning_candidates (org, namespace, candidate_id, agent, "
        "memory_key, memory_type, proposed_value, status, proposed_at, version, "
        "source_kind, copied_at) VALUES ($1, $2, $3, 'support-bot', 'rule/escalate', "
        "'semantic', '\"a rule\"', 'promoted', now(), 2, $4, now())",
        org,
        NS,
        cid,
        ASSISTANT_RULE_KIND,
    )
    uri = f"learning://{cid}"
    await cut._main_version(org, uri, f.v + 90, "a rule\n", revision=1)
    assert await learnings.rule_promoted(org, NS, "support-bot", "rule/escalate")
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    head = await pg.fetchrow(
        "SELECT version, deleted, chunks_version FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = $3",
        org,
        NS,
        uri,
    )
    assert head is not None and dict(head) == {
        "version": f.v + 90,
        "deleted": False,
        "chunks_version": None,
    }
    assert await assistant_learnings.shard_rule_promoted(org, NS, "support-bot", "rule/escalate")


async def _turns(org: str, v: int) -> str:
    """The wiki source's documents with their maps: two live transcripts, one mapped at
    its revision with no link, one whose map is of its earlier revision; a deleted
    transcript with a linked map; a chat mapped by section; and a crawled transcript of
    another source. The source's tag."""
    wiki, crawl = source_tag("wiki"), source_tag("crawl")
    meeting = {"ingested_format": "transcript"}
    await _doc(org, "t://1", v, tags=[wiki], metadata={**meeting, "ingested_from": "item-1"})
    await _doc(
        org, "t://2", v + 2, tags=[wiki], metadata={**meeting, "ingested_from": "i2"}, revision=2
    )
    await _doc(org, "t://3", v + 4, tags=[wiki], metadata=meeting, deleted=True)
    await _doc(org, "t://chat", v + 6, tags=[wiki], metadata={"source_kind": "slack"})
    await _doc(org, "t://other", v + 8, tags=[crawl], metadata=meeting)

    def turn(uri: str, revision: int, precision: str, link: str = "") -> dict[str, Any]:
        return {
            "org": org,
            "namespace": NS,
            "source_uri": uri,
            "revision": revision,
            "doc_id": uuid.uuid4(),
            "kind": "meeting",
            "item_type": "call",
            "time_precision": precision,
            "recording_link": link,
            "topic": "roadmap",
            "turn_speaker": ["Ana"],
            "speaker_keys": ["ana"],
            "version": 1,
        }

    await ch.get_client().insert(
        "discussion_turns",
        [
            turn("t://1", 1, "turn"),
            turn("t://2", 1, "marker", "https://rec.example/2"),
            turn("t://3", 1, "turn", "https://rec.example/3"),
            turn("t://chat", 1, "section"),
            turn("t://other", 1, "turn"),
        ],
    )
    return wiki


async def test_the_maps_of_a_sources_transcripts_answer_as_mains(shards: Shards) -> None:
    org = unique_org("twin-turns")
    f = await cut._populate(org)
    tag = await _turns(org, f.v + 100)
    uris = ["t://1", "t://2", "t://chat", "t://3", "t://none"]

    async def answers(reads: Any) -> dict[str, Any]:
        return {
            "linked": sorted(await reads.linked_keys(org, NS, tag, limit=10)),
            "unlinked": await reads.unlinked_keys(org, NS, tag, after="", limit=10),
            "count": await reads.source_document_count(org, NS, tag),
            "pending": await reads.pending_documents(org, NS, tag, after="", limit=10),
            "pending_count": await reads.pending_count(org, NS, tag),
            "precisions": await reads.precision_counts(org, NS, tag),
            "precisions_of": await reads.precisions_of(org, NS, uris),
        }

    with cut._person(org):
        main = await answers(discussion_turns)
    assert [(k.source_uri, k.item_id) for k in main["unlinked"]] == [("t://1", "item-1")]
    assert [d.source_uri for d in main["pending"]] == ["t://2"]
    assert [k[0] for k in main["linked"]] == ["t://2", "t://3"]
    assert main["precisions"] == {"turn": 1, "marker": 0, "section": 1, "pending": 1}
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    with cut._person(org):
        assert await answers(shard_turns) == main
        assert await shard_turns.source_max_version(org, NS, tag) > 0
        assert await shard_turns.source_max_version(org, NS, source_tag("none")) == 0


def _section(key: str, body: str, start: int, end: int) -> tuple[Any, ...]:
    return (key, [key.upper()], 0, 1, start, end, body, "", "", "")


async def _parses(org: str, v: int) -> None:
    """Four documents' parse records: `p://a` current, over budget, with links and a
    warning; `p://b` current, sharing a section text with `a`; `p://c` stale; and
    `p://d`, whose document is deleted."""
    heads = {}
    for i, uri in enumerate(("p://a", "p://b", "p://c")):
        heads[uri] = await _doc(org, uri, v + 10 * i, tags=["kb"])
    heads["p://d"] = await _doc(org, "p://d", v + 40, tags=["kb"], deleted=True)

    def record(uri: str, doc_version: int, **columns: Any) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": NS,
            "source_uri": uri,
            "doc_version": doc_version,
            "version": 1,
            "revision": 1,
            "content_sha256": "",
            "md_links_cut": 0,
            "anchor_warnings": "[]",
            "md_links": [],
            "sections": [],
            "section_bytes": [],
            "content_bytes": 0,
            **columns,
        }

    links = [
        ("s1", 3, "[a](p://missing)", "", "p://missing", ""),
        ("s1", 4, "[b](x)", "other", "p://x", ""),
        ("s1", 5, "[c](p://b)", "", "p://b", ""),
        ("s1", 6, "[d](p://nope)", "", "p://nope", "p://c"),
    ]
    await ch.get_client().insert(
        "document_parses",
        [
            record(
                "p://a",
                heads["p://a"],
                parse_version=5,
                md_links_cut=1,
                anchor_warnings='[{"anchor": "x"}]',
                repo_ids=["repo-1"],
                md_links=links,
                sections=[_section("s1", "b1", 0, 100), _section("s2", "b2", 100, 5100)],
                section_bytes=[100, 5000],
                content_bytes=5100,
            ),
            record(
                "p://b",
                heads["p://b"],
                parse_version=1,
                repo_ids=["repo-2"],
                sections=[_section("r1", "b1", 0, 100)],
                section_bytes=[100],
                content_bytes=100,
            ),
            record("p://c", heads["p://c"] - 1, parse_version=5, repo_ids=["repo-3"]),
            record("p://d", heads["p://d"] - 1, parse_version=5, repo_ids=["repo-4"]),
        ],
    )


async def test_the_parse_records_answer_as_mains(shards: Shards) -> None:
    org = unique_org("twin-parses")
    f = await cut._populate(org)
    await _parses(org, f.v + 100)

    async def answers(reads: Any) -> dict[str, Any]:
        return {
            "repos": await reads.repos_of_namespaces(org, [NS]),
            "coverage": await reads.parse_coverage(org, NS, links_since=3, bytes_since=3),
            "one": await reads.parse_coverage(
                org, NS, links_since=3, bytes_since=3, source_uri="p://c"
            ),
            "warned": await reads.warned(org, NS, after_uri="", limit=10),
            "unresolved": await reads.unresolved_links(
                org, NS, links_since=1, after=None, limit=10
            ),
            "after": await reads.unresolved_links(
                org, NS, links_since=1, after=("p://a", NS, 3), limit=10
            ),
            "cross": await reads.cross_links(org, NS, links_since=1, limit=10),
            "over": await reads.over_budget(
                org,
                NS,
                bytes_since=1,
                document_bytes=1000,
                section_bytes=1000,
                after_uri="",
                limit=10,
            ),
            "identical": await reads.identical_bodies(org, NS, min_chars=10),
            "own": await reads.identical_bodies(org, NS, min_chars=10, source_uri="p://b"),
        }

    with cut._person(org):
        main = await answers(document_parses)
    assert main["repos"] == ["repo-1", "repo-2", "repo-3"]
    assert [link["ordinal"] for link in main["unresolved"]] == [1]
    assert [row["source_uri"] for row in main["over"]] == ["p://a"]
    assert [b["body_sha256"] for b in main["identical"][0]] == ["b1"]
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    with cut._person(org):
        assert await answers(shard_parses) == main


async def _edges(org: str, v: int) -> None:
    """`l://a` derives from `l://b` and from a source an erasure scrubbed, `l://b`
    replaces `l://c`, and the deleted `l://d` derives from `l://b`."""
    for i, uri in enumerate(("l://a", "l://b", "l://c")):
        await _doc(org, uri, v + 10 * i, tags=["kb"])
    await _doc(org, "l://d", v + 40, tags=["kb"], deleted=True)
    edges = [
        ("l://a", "derived_from", NS, "l://b"),
        ("l://a", "derived_from", "", ""),
        ("l://b", "replaces", NS, "l://c"),
        ("l://d", "derived_from", NS, "l://b"),
    ]
    rows, targets = [], []
    for uri, kind, target_ns, target_uri in edges:
        key = link_rules.target_key(org, target_ns, target_uri) if target_uri else 0
        edge = {
            "org": org,
            "namespace": NS,
            "source_uri": uri,
            "kind": kind,
            "edge_id": uuid.uuid4(),
            "agent": "importer",
            "user_id": "ana",
            "session_id": "-",
            "actor": "",
            "target_user_id": "",
            "version": 1,
        }
        rows.append(
            {
                **edge,
                "declared_by": "field",
                "target_namespace": target_ns,
                "target_uri": target_uri,
                "target_key": key,
                "state": "live",
            }
        )
        if key:
            targets.append({**edge, "target_namespace": target_ns, "target_key": key})
    await ch.get_client().insert("document_links", rows)
    await ch.get_client().insert("document_link_targets", targets)


async def _main_replaced(org: str, scope: Any) -> set[tuple[str, str]]:
    """The live documents of `NS` main's list leaves out as replaced."""
    params: dict[str, Any] = {"org": org, "names": [NS]}
    live = (
        "SELECT namespace, source_uri FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace IN {names:Array(String)} AND superseded_at IS NULL"
    )
    every = await ch.get_client().query_all(live, params)
    term = document_links.replaced_targets_sql(params, org, scope)
    kept = await ch.get_client().query_all(live + term, params)
    found = {(str(r["namespace"]), str(r["source_uri"])) for r in every}
    return found - {(str(r["namespace"]), str(r["source_uri"])) for r in kept}


async def test_the_edges_answer_as_mains(shards: Shards) -> None:
    org = unique_org("twin-links")
    f = await cut._populate(org)
    await _edges(org, f.v + 100)
    target = [(NS, "l://b")]

    async def answers(reads: Any, scope: Any) -> dict[str, Any]:
        named = await reads.naming(org, target, kind="derived_from", limit=None)
        under = await reads.naming(
            org, target, kind="derived_from", limit=None, declared_under=[scope]
        )
        return {
            "derived": await reads.derived_sources(org, NS, after=None, limit=10),
            "named": sorted((r["source_uri"], r["edge_id"], r["state"]) for r in named),
            "under": sorted(r["edge_id"] for r in under),
        }

    with cut._person(org):
        scope = await request_work.decided_scope(org, [NS])
        main = await answers(document_links, scope)
        replaced = await _main_replaced(org, scope)
    assert sorted((d["source_uri"], d["scrubbed"]) for d in main["derived"]) == [
        ("l://a", False),
        ("l://a", True),
    ]
    assert [uri for uri, _, _ in main["named"]] == ["l://a", "l://d"]
    assert replaced == {(NS, "l://c")}
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    with cut._person(org):
        assert await answers(shard_links, scope) == main
        assert await shard_links.replaced(org, scope) == replaced
    # A namespace the caller does not read restores: the reads by target pass over it.
    await _set_state(org, f.mirror, "restoring")
    with cut._person(org):
        assert await shard_links.replaced(org, scope) == replaced
        named = await shard_links.naming(org, target, kind="derived_from", limit=None)
        assert sorted((r["source_uri"], r["edge_id"], r["state"]) for r in named) == main["named"]
    await _set_state(org, NS, "restoring")
    with cut._person(org), pytest.raises(NamespaceRestoring):
        await shard_links.replaced(org, scope)


async def _set_state(org: str, namespace: str, state: str) -> None:
    async with content_directory.writing() as w:
        await content_directory.set_state(w, org, namespace, state)
    content_directory.clear()


TERMS = "terms"
TEXTS = {
    "w://1": "alpha beta gamma\nbeta delta\n",
    "w://2": "alpha alpha epsilon\n",
    "w://3": "zeta eta theta iota\n",
}


async def test_the_corpus_statistics_and_the_lexical_leg_answer_as_mains(
    shards: Shards,
) -> None:
    """On one corpus, the chunk count, the average length, each term's document frequency
    and the postings ranking's scores equal main's; a deleted document's postings are never
    ranked."""
    org = unique_org("twin-terms")
    f = await cut._populate(org)
    v = time.time_ns()
    for i, (uri, text) in enumerate(TEXTS.items()):
        await _doc(org, uri, v + i, tags=["kb"], ns=TERMS, text=text)
    model, client = _model(), ch.get_client()
    tokens = ["alpha", "beta", "zeta", "missing"]
    n, avgdl = await bm25.corpus_stats(client, org=org, namespaces=[TERMS], embedding_model=model)
    dfs = await bm25.dfs(client, org=org, namespaces=[TERMS], tokens=tokens)
    stats = await bm25.lexical_stats(
        client, org=org, namespaces=[TERMS], embedding_model=model, tokens=tokens[:2]
    )
    assert (n, dfs[TERMS, "alpha"], dfs[TERMS, "missing"]) == (4, 2, 0)
    params = {
        "org": org,
        "nss": [TERMS],
        "model": model,
        **chunk_terms.token_params(tokens[:2]),
        "idfs": stats[1],
        "avgdl": stats[0],
    }
    ranked = await chunk_terms.ranked(client, params, tokens=2, window=10)
    keys = await client.query_all(
        chunk_terms.KEYS,
        {**params, "ids": [(int(r["version_id"]), int(r["chunk_idx"])) for r in ranked]},
    )
    by_id = {(int(k["version_id"]), int(k["chunk_idx"])): str(k["source_uri"]) for k in keys}
    main = sorted(
        (by_id[int(r["version_id"]), int(r["chunk_idx"])], int(r["chunk_idx"]), float(r["lexical"]))
        for r in ranked
    )
    assert len(main) == 3
    report = {m: await chunk_terms.postings(org, TERMS, model=m, ch=client) for m in (model, "x")}
    whole = await chunk_terms.postings(org, None, model=model, ch=client)
    assert await content_cutover.cutover_org(org) == sorted([NS, TERMS, f.mirror])
    for m, rows in report.items():
        assert _counts(await shard_terms.postings(org, TERMS, model=m)) == _counts(rows)
    assert _counts(report[model]) == [(TERMS, 4, 4)]
    # Of the whole org, `TERMS` alone: main's report counts the chunks `_populate` never
    # retired in `NS`, and none of an access list's namespace, whose postings a shard keeps.
    found_whole = _counts(await shard_terms.postings(org, None, model=model))
    assert [c for c in found_whole if c[0] == TERMS] == [c for c in _counts(whole) if c[0] == TERMS]
    assert {c[0] for c in found_whole} == {NS, TERMS, f.mirror}
    assert await shard_terms.corpus_stats(org, [TERMS]) == (n, pytest.approx(avgdl, rel=1e-6))
    assert await shard_terms.dfs(org, [TERMS], tokens) == dfs
    found_avgdl, idfs = await shard_terms.lexical_stats(org, [TERMS], tokens[:2])
    assert found_avgdl == pytest.approx(stats[0], rel=1e-6)
    assert idfs == pytest.approx(stats[1], rel=1e-6)
    found = await shard_terms.ranked(
        org, [TERMS], tokens[:2], idfs=stats[1], avgdl=stats[0], window=10
    )
    assert sorted((c.source_uri, c.chunk_idx, c.lexical) for c in found) == main
    # `doc://gone` of `_populate` is deleted: its words rank nothing.
    assert await shard_terms.ranked(org, [NS], ["removed"], idfs=[1.0], avgdl=3.0, window=10) == []
    # A namespace restoring leaves the org's report, which answers, and refuses its own.
    await _set_state(org, f.mirror, "restoring")
    whole_now = _counts(await shard_terms.postings(org, None, model=model))
    assert whole_now == [c for c in found_whole if c[0] != f.mirror]
    with pytest.raises(NamespaceRestoring):
        await shard_terms.postings(org, f.mirror, model=model)


def _counts(report: list[dict[str, Any]]) -> list[tuple[str, int, int]]:
    """A postings report's counts, the largest first, as main and its twin order them."""
    return [(r["namespace"], r["chunk_rows"], r["rankable_chunks"]) for r in report]


async def test_a_worker_copys_source_state_is_read_off_its_head(shards: Shards) -> None:
    """A search hit of a worker's copy: whether its source is syncing, read off its live
    head on its shard, is what main reads off its document row."""
    org = unique_org("twin-states")
    f = await cut._populate(org)
    uri = assigned_uri(str(cut.WIKI), "item-9")
    meta = {DOCUMENT_ID_KEY: "item-9", "source_name": "wiki"}
    tags = [source_tag("wiki")]
    copy = {"actor": SYNC_WORKER_ACTOR, "source_class": "imported"}
    await _doc(org, uri, f.v + 100, tags=tags, metadata=meta, **copy)
    hit = SimpleNamespace(
        namespace=NS, source_uri=uri, stored_at=None, tags=tags, source_class="imported"
    )
    with cut._person(org):
        main = await hit_documents.source_states(org, [hit])
    # The copy's writer and metadata were read: a copy with no row reads ''.
    assert main[NS, uri] != ""
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    with cut._person(org):
        assert await content_hit_documents.content_source_states(org, [hit]) == main


async def test_step_0_leaves_what_postgres_cannot_hold_or_an_erasure_names(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Headless documents main keeps in ClickHouse: one is given a head; one whose address
    or writer holds a NUL, one whose revision passes a Postgres integer and one whose
    `doc_id` the erasure evidence names stay headless; a head a writer committed first is
    kept; the rows of those with no head are read a page of the copy's at a time; and the
    org's copy goes on."""
    org = unique_org("twin-step0")
    f = await cut._populate(org)
    erased = uuid.uuid4()
    await cut._main_version(org, "h://plain", f.v + 100, "plain\n", revision=1)
    await cut._document(org, NS, "h://nul\x00", f.v + 101, "nul\n", revision=1)
    await cut._document(org, NS, "h://big", f.v + 102, "big\n", revision=2**31)
    await cut._document(org, NS, "h://who", f.v + 103, "who\n", revision=1, user_id="a\x00b")
    await cut._document(org, NS, "h://gone", f.v + 104, "gone\n", revision=1, doc_id=erased)
    await pg.execute(
        "INSERT INTO loom.erased_documents (org, namespace, doc_id) VALUES ($1, $2, $3)",
        org,
        NS,
        str(erased),
    )
    uris, after = await cutover_store.headless_page(org, NS, "h://")
    assert after == ""
    assert uris == ["h://big", "h://gone", "h://nul\x00", "h://plain", "h://who"]
    rows = await cutover_store.headless_rows(org, NS, uris)
    assert sorted(r["source_uri"] for r in rows) == uris
    made = pg_documents.FirstHeads(frozenset({"h://plain"}), unstorable=3, erased=1)
    assert await pg_documents.first_heads(org, NS, rows) == made
    assert await pg_documents.first_heads(org, NS, rows) == pg_documents.FirstHeads(
        unstorable=3, erased=1, headed=1
    )
    [head] = await pg.fetch(
        "SELECT row FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2 "
        "AND source_uri = 'h://plain'",
        org,
        NS,
    )
    # The head keeps the text's size alone.
    assert "content" not in head["row"] and head["row"]["content_bytes"] == len("plain\n")
    # A page shorter than asked for is the last; a full one names its last address.
    assert (await cutover_store.headless_page(org, NS, "h://", 1))[1] == "h://big"
    read: list[int] = []
    rows_of = cutover_store.headless_rows

    async def counted(org: str, namespace: str, uris: Sequence[str]) -> list[dict[str, Any]]:
        read.append(len(uris))
        return await rows_of(org, namespace, uris)

    monkeypatch.setattr(cutover_store, "headless_rows", counted)
    monkeypatch.setattr(settings, "content_cutover_page_documents", 3)
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    # The four left headless, read three and one.
    assert read == [3, 1]
    heads = await pg.fetch(
        "SELECT source_uri FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2 "
        "AND source_uri LIKE 'h://%'",
        org,
        NS,
    )
    assert [r["source_uri"] for r in heads] == ["h://plain"]


async def test_the_stacks_knowledge_read_of_a_content_namespace_is_mains(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stack's knowledge read of the copied namespace (`content_collect`) serves the
    passages main's `collect` serves, in the same order, with the same text, revision and
    class, and the same source states; the query's vector leans on three chunks by falling
    weights, so the order does not rest on the copy's int8 rounding."""
    org = unique_org("twin-stack")
    f = await cut._populate(org)
    leaning = [(f.v + 10, 0, 1.0), (f.v + 40, 0, 0.7), (f.v + 50, 0, 0.45)]
    query = np.sum([w * np.array(cut._vector(v % 1000 + i)) for v, i, w in leaning], axis=0)
    vector = [float(x) for x in query / np.linalg.norm(query)]

    async def seed_vector(*_args: Any) -> list[float]:
        return vector

    async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
        parsed = parse_prefix_label(model)
        assert parsed is not None
        return project(vector, parsed[0])

    monkeypatch.setattr(stack_knowledge, "_seed_vector", seed_vector)
    monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)
    plan = ReadPlan(org)
    with cut._person(org):
        main = await stack_knowledge.collect(org, NS, "agent-1", "plan", 3, plan)
    assert await content_cutover.cutover_org(org) == sorted([NS, f.mirror])
    found, coverage = await stack_knowledge.content_collect(
        org, NS, "agent-1", "plan", 3, plan, principals()
    )

    def served(read: stack_knowledge.StackKnowledge) -> list[tuple[Any, ...]]:
        return [
            (h.source_uri, h.chunk_idx, h.content, h.revision, h.source_class) for h in read.hits
        ]

    assert [uri for uri, *_ in served(main)] == ["doc://edited", "doc://renamed", "doc://crawled"]
    assert coverage == [] and found.proofs is None
    assert served(found) == served(main)
    assert found.source_states == main.source_states
