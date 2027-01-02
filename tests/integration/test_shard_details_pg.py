"""The shard twins of `knowledge.get`'s detail reads, the witness candidates, the serving
readers of the per-document tables and the list rows' parse fields, on a Postgres database
and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads): each test writes one
fixture through main's Postgres-mode tables, copies it to its shard with `cutover_org`,
erases one writer's documents there, and finds the twin's answer equal to main's for the
same call with the erased documents left out. The turn maps and topics, the parse records
of a page, the edges by document and by target, the open marks, the facet values and
derivation records, the masking values, the witness candidates and the list rows'
properties and warning counts answer as main's."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch
from server.core.tag_sql import exact_tag_filter
from server.knowledge.app import anchor_views, content_cutover, content_erasure
from server.knowledge.app import shard_reads as shard_list
from server.knowledge.domain import document_links as link_rules
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import (
    discussion_turns,
    document_facets,
    document_links,
    document_marks,
    document_parses,
    field_classes,
    item_links,
    shard_facets,
    shard_items,
    shard_links,
    shard_marks,
    shard_parses,
    shard_turns,
)
from server.knowledge.store.item_links import CandidateFilter
from tests.integration import test_content_cutover_pg as cut
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_shard_twins_pg import _doc, _parses, _section

pytestmark = pytest.mark.asyncio

NS = cut.NS
EVE = "eve"  # the writer whose documents are erased on the shard after the copy


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


async def _copy_and_erase(org: str, mirror: str) -> None:
    """Copy the org to its shards, then erase `EVE`'s documents there."""
    assert await content_cutover.cutover_org(org) == sorted([NS, mirror])
    assert await content_erasure.erase_user(org, EVE, [EVE]) >= 1


async def _transcripts(org: str, v: int) -> None:
    """Maps of two turns each, every turn column set: a live transcript, a deleted one, a
    chat mapped by section, and `t://eve`, `EVE`'s."""
    meeting = {"ingested_format": "transcript"}
    wiki = [source_tag("wiki")]
    await _doc(org, "t://1", v, tags=wiki, metadata=meeting)
    await _doc(org, "t://3", v + 10, tags=wiki, metadata=meeting, deleted=True)
    await _doc(org, "t://chat", v + 20, tags=wiki, metadata={"source_kind": "slack"})
    await _doc(org, "t://eve", v + 30, tags=wiki, metadata=meeting, user_id=EVE)
    said = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
    people = [{"name": "Ana", "email": "ana@example.com", "person_keys": ["ana"]}]

    def turns(uri: str, precision: str, **columns: Any) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": NS,
            "source_uri": uri,
            "revision": 1,
            "doc_id": uuid.uuid4(),
            "kind": "meeting",
            "item_type": "call",
            "item_time": said,
            "time_precision": precision,
            "recording_start": said,
            "recording_link": f"https://rec.example/{uri[4:]}",
            "recording_files": 1,
            "topic": f"roadmap of {uri}",
            "participants": json.dumps(people),
            "speaker_keys": ["ana", "bo"],
            "confidence_available": 1,
            "turn_speaker": ["Ana", "Bo"],
            "turn_speaker_ref": [0, 1],
            "turn_start_ms": [0, -1],
            "turn_end_ms": [4000, -1],
            "turn_file": [0, 0],
            "turn_said_at": [said, None],
            "turn_char_start": [0, 20],
            "turn_char_end": [20, 40],
            "turn_permalink": [f"https://rec.example/{uri[4:]}#1", ""],
            "turn_author_kind": ["person", "agent"],
            "turn_kind": ["", "event"],
            "turn_confidence": [0.5, float("nan")],
            "low_confidence": [(0, 20, 0.5, 0)],
            "version": 1,
            "user_id": "ana",
            **columns,
        }

    await ch.get_client().insert(
        "discussion_turns",
        [
            turns("t://1", "turn"),
            turns("t://3", "turn"),
            turns("t://chat", "section"),
            turns("t://eve", "turn", user_id=EVE, topic="eve's plan"),
        ],
    )


async def test_the_turn_maps_and_topics_answer_as_mains(shards: Shards) -> None:
    """A deleted transcript's map is read as main reads it; an erased one is not."""
    org = unique_org("twin-maps")
    f = await cut._populate(org)
    await _transcripts(org, f.v + 100)
    keys = [(NS, u, 1) for u in ("t://1", "t://3", "t://chat", "t://none")]
    erased = (NS, "t://eve", 1)

    async def answers(reads: Any, asked: list[tuple[str, str, int]]) -> dict[str, Any]:
        return {
            "maps": await reads.turn_maps_many(org, asked),
            "headers": await reads.turn_maps_many(org, asked, with_turns=False),
            "pairs": await reads.turn_maps(org, NS, [(u, r) for _, u, r in asked]),
            "topics": await reads.topics(org, asked),
        }

    with cut._person(org):
        main = await answers(discussion_turns, keys)
        assert erased in (await answers(discussion_turns, [*keys, erased]))["maps"]
    assert sorted(u for _, u, _ in main["maps"]) == ["t://1", "t://3", "t://chat"]
    assert main["topics"][NS, "t://3", 1] == "roadmap of t://3"
    assert [t.author_kind for t in main["maps"][NS, "t://1", 1].turns] == ["person", "agent"]
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        assert await answers(shard_turns, [*keys, erased]) == main
        assert await shard_turns.turn_maps_many(org, []) == {}


async def _more_parses(org: str, v: int) -> dict[str, int]:
    """Beside `_parses`' records: `p://e`, current, with properties, a bound met, a
    `decisions` link warning, frontmatter links and a scope, and `p://eve`, `EVE`'s. The
    head version of each."""
    heads = {
        "p://e": await _doc(org, "p://e", v, tags=["kb"]),
        "p://eve": await _doc(org, "p://eve", v + 10, tags=["kb"], user_id=EVE),
    }
    bound = {"code": "limit_exceeded", "declared": "*", "channel": "", "section": "", "detail": "5"}
    record = {
        "org": org,
        "namespace": NS,
        "version": 1,
        "revision": 1,
        "parse_version": 5,
        "content_sha256": "",
        "repo_ids": ["repo-9"],
        "scope_via": "frontmatter",
        "scope_ref": "repo-9@main",
        "properties": {"team": "a", "tier": "1"},
        "anchor_warnings": json.dumps([bound, {**bound, "code": "unresolved", "declared": "y"}]),
        "link_warnings": json.dumps([{"key": "decisions", "raw": "x"}, {"key": "rests_on"}]),
        "fm_links": [("rests_on", "p://a"), ("decisions", "dec://1")],
        "md_links": [("s1", 2, "[a](p://a)", "", "p://a", "p://alt")],
        "sections": [_section("s1", "e1", 0, 40)],
        "section_bytes": [40],
        "content_bytes": 40,
    }
    await ch.get_client().insert(
        "document_parses",
        [
            {**record, "source_uri": "p://e", "doc_version": heads["p://e"]},
            {**record, "source_uri": "p://eve", "doc_version": heads["p://eve"]},
        ],
    )
    return heads


async def _head_versions(org: str, uris: list[str]) -> dict[tuple[str, str], tuple[str, int]]:
    """(namespace, source_uri) -> (content_sha256, version) of main's newest row of each."""
    rows = await ch.get_client().query_all(
        "SELECT source_uri, argMax(content_sha256, version) AS sha, max(version) AS v "
        "FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri IN {uris:Array(String)} GROUP BY source_uri",
        {"org": org, "ns": NS, "uris": uris},
    )
    return {(NS, str(r["source_uri"])): (str(r["sha"]), int(r["v"])) for r in rows}


async def test_the_parse_records_of_a_page_answer_as_mains(shards: Shards) -> None:
    """Properties only for a record current for its text, the warnings of any live one,
    a bound as its JSON, sections and links opened as main's columns hold them."""
    org = unique_org("twin-page")
    f = await cut._populate(org)
    await _parses(org, f.v + 100)
    await _more_parses(org, f.v + 300)
    uris = ["p://a", "p://b", "p://c", "p://d", "p://e"]
    heads = await _head_versions(org, [*uris, "p://eve"])
    kept = {k: v for k, v in heads.items() if k[1] != "p://eve"}

    async def answers(reads: Any, asked: dict[tuple[str, str], tuple[str, int]]) -> Any:
        keys = sorted(asked)
        return {
            "page": await reads.page_parses(org, asked, warnings=True),
            "plain": await reads.page_parses(org, asked, warnings=False),
            "targets": await reads.link_targets(org, asked, links_since=1),
            "sections": await reads.sections_of_many(org, keys),
            "index": await reads.section_index(org, keys),
            "linked": await reads.section_index(org, keys, links=True),
        }

    with cut._person(org):
        main = await answers(document_parses, kept)
        assert (NS, "p://eve") in (await answers(document_parses, heads))["sections"]
    page = main["page"]
    assert {k: v for k, v in page.properties.items() if v} == {
        (NS, "p://e"): {"team": "a", "tier": "1"}
    }
    assert page.anchor_warnings[NS, "p://e"] == 2 and page.decision_warnings[NS, "p://e"] == 1
    assert [json.loads(w)["code"] for w in page.bounds[NS, "p://e"].warnings] == ["limit_exceeded"]
    assert main["targets"][NS, "p://e"] == [("", "p://a", "p://alt")]
    assert main["linked"][NS, "p://e"]["fm_links"] == [
        ("rests_on", "p://a"),
        ("decisions", "dec://1"),
    ]
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        assert await answers(shard_parses, heads) == main


async def _links(org: str, v: int) -> None:
    """`l://a` derives from `l://b` and rests on the decision `dec://1`; `l://b` replaces
    `l://c`; the deleted `l://d` derives from `l://b`; `EVE`'s `l://eve` derives from
    `l://b` and rests on `dec://1`."""
    for i, uri in enumerate(("l://a", "l://b", "l://c")):
        await _doc(org, uri, v + 10 * i, tags=["kb"])
    await _doc(org, "l://d", v + 40, tags=["kb"], deleted=True)
    await _doc(org, "l://eve", v + 50, tags=["kb"], user_id=EVE)
    edges = [
        ("l://a", "derived_from", "l://b"),
        ("l://a", "rests_on", "dec://1"),
        ("l://b", "replaces", "l://c"),
        ("l://d", "derived_from", "l://b"),
        ("l://eve", "derived_from", "l://b"),
        ("l://eve", "rests_on", "dec://1"),
    ]
    rows, targets = [], []
    for uri, kind, target in edges:
        edge = {
            "org": org,
            "namespace": NS,
            "source_uri": uri,
            "kind": kind,
            "edge_id": uuid.uuid4(),
            "agent": "importer",
            "user_id": EVE if uri == "l://eve" else "ana",
            "session_id": "-",
            "actor": "",
            "target_user_id": "",
            "version": 1,
        }
        key = link_rules.target_key(org, NS, target)
        rows.append(
            {
                **edge,
                "declared_by": "field",
                "target_namespace": NS,
                "target_uri": target,
                "target_key": key,
                "state": "live",
            }
        )
        targets.append({**edge, "target_namespace": NS, "target_key": key})
    await ch.get_client().insert("document_links", rows)
    await ch.get_client().insert("document_link_targets", targets)


async def test_the_edges_by_document_and_by_target_answer_as_mains(shards: Shards) -> None:
    org = unique_org("twin-edges")
    f = await cut._populate(org)
    await _links(org, f.v + 100)
    docs = [(NS, u) for u in ("l://a", "l://b", "l://d", "l://none")]
    every_kind = ("derived_from", "replaces", "rests_on")

    async def answers(reads: Any, asked: list[tuple[str, str]]) -> dict[str, Any]:
        taken = await reads.reverse_keys(org, [(NS, "l://b")], kind="derived_from", per_target=10)
        first = await reads.reverse_keys(org, [(NS, "l://b")], kind="derived_from", per_target=1)
        [after] = first[NS, "l://b"]
        rest = await reads.reverse_keys(
            org, [(NS, "l://b")], kind="derived_from", per_target=10, after=after
        )
        edges = await reads.edges_at(org, taken, kind="derived_from")
        return {
            "of": sorted(
                (e["source_uri"], e["kind"], e["target_uri"], e["edge_id"])
                for e in await reads.of_documents(org, asked, kinds=every_kind)
            ),
            "derived": sorted(await reads.of_documents(org, asked), key=lambda e: e["edge_id"]),
            "ended": len(await reads.of_documents(org, asked, include_ended=True)),
            "taken": taken,
            "first": first,
            "rest": rest,
            "at": sorted((e["source_uri"], e["edge_id"], e["state"]) for e in edges),
            "resting": await reads.resting_pages(org, NS, ["dec://1"], limit=10),
            "one": await reads.resting_pages(org, NS, ["dec://1"], limit=1),
            "past": await reads.resting_pages(org, NS, ["dec://1"], limit=10, after=(NS, "l://a")),
        }

    def without_eve(found: dict[str, Any]) -> dict[str, Any]:
        """Main's answer with `EVE`'s document taken out, read as `answers` reads it."""
        out = dict(found)
        for key in ("taken", "rest"):
            out[key] = {t: [k for k in ks if k[1] != "l://eve"] for t, ks in found[key].items()}
        out["at"] = [e for e in found["at"] if e[0] != "l://eve"]
        for key in ("resting", "past"):
            out[key] = [d for d in found[key] if d[1] != "l://eve"]
        return out

    with cut._person(org):
        main = await answers(document_links, docs)
    declaring = [k[1] for k in main["taken"][NS, "l://b"]]
    assert declaring == ["l://a", "l://d", "l://eve"]
    assert main["resting"] == [(NS, "l://a"), (NS, "l://eve")]
    expected = without_eve(main)
    # The first key past the cursor of one key is the next declaring document.
    assert [k[1] for k in expected["rest"][NS, "l://b"]] == ["l://d"]
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        assert await answers(shard_links, docs) == expected


def _mark(org: str, uri: str, section: str, cause: str, **columns: Any) -> dict[str, Any]:
    at = datetime(2026, 11, 2, 9, 30, tzinfo=UTC).replace(tzinfo=None)
    return {
        "org": org,
        "namespace": NS,
        "source_uri": uri,
        "section_key": section,
        "cause": cause,
        "mark_id": uuid.uuid4(),
        "agent": "importer",
        "user_id": "ana",
        "section_path": [section.upper(), "Deeper"],
        "repo_ids": ["repo-1"] if cause == "code" else [],
        "code_namespaces": ["code"] if cause == "code" else [],
        "worst_state": "changed",
        "demotes": 1,
        "first_commit": "c1",
        "latest_commit": "c2",
        "latest_commit_author": "ana",
        "section_sha256": "sha-" + section,
        "parts": json.dumps([{"kind": "symbol", "ref": "plan.ship", "state": "changed"}]),
        "opened_at": at,
        "changed_at": at,
        "version": 1,
        "sorts_last": 0,
        "tombstoned_at": None,
        **columns,
    }


async def test_the_open_marks_answer_as_mains(shards: Shards) -> None:
    """A deleted document's open marks are read as main reads them, a closed mark's row is
    not, and an erased document's are gone."""
    org = unique_org("twin-marks")
    f = await cut._populate(org)
    v = f.v + 100
    await _doc(org, "m://a", v, tags=["kb"])
    await _doc(org, "m://b", v + 10, tags=["kb"], deleted=True)
    await _doc(org, "m://eve", v + 20, tags=["kb"], user_id=EVE)
    await ch.get_client().insert(
        "document_open_marks",
        [
            _mark(org, "m://a", "s1", "code"),
            _mark(org, "m://a", "s2", "decision", sorts_last=1),
            _mark(org, "m://a", "s3", "code", tombstoned_at=datetime(2026, 11, 3)),
            _mark(org, "m://b", "s1", "source"),
            _mark(org, "m://eve", "s1", "code", user_id=EVE),
        ],
    )
    docs = [(NS, u) for u in ("m://a", "m://b", "m://none")]
    erased = (NS, "m://eve")

    async def answers(reads: Any, asked: list[tuple[str, str]]) -> dict[str, Any]:
        return {
            "reads": await reads.open_reads(org, asked),
            "marks": await reads.open_of_documents(org, asked),
        }

    with cut._person(org):
        main = await answers(document_marks, docs)
        assert erased in (await answers(document_marks, [*docs, erased]))["marks"]
    assert sorted(r.mark.section_key for r in main["reads"][NS, "m://a"]) == ["s1", "s2"]
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        found = await answers(shard_marks, [*docs, erased])
    for name in ("reads", "marks"):
        assert {k: sorted(v, key=repr) for k, v in found[name].items()} == {
            k: sorted(v, key=repr) for k, v in main[name].items()
        }


def _facet(org: str, uri: str, field: str, value: str, value_type: str, **columns: Any) -> Any:
    return {
        "org": org,
        "namespace": NS,
        "source_uri": uri,
        "field": field,
        "value": value,
        "value_type": value_type,
        "rule_id": f"r-{field}",
        "revision": 1,
        "explain": json.dumps({"rule": f"r-{field}", "from": "frontmatter"}),
        "actor": "agent:deriver",
        "source_class": "derived",
        "value_number": 0.0,
        "removed": 0,
        "user_id": "-",
        **columns,
    }


async def test_the_facets_records_and_masking_values_answer_as_mains(shards: Shards) -> None:
    """Text values, sealed on a shard, in main's order; a typed value; a removed value in
    the masking read alone; a derivation record's counts."""
    org = unique_org("twin-facets")
    f = await cut._populate(org)
    v = f.v + 100
    for i, uri in enumerate(("i://a", "i://b")):
        await _doc(org, uri, v + 10 * i, tags=["kb"])
    await _doc(org, "i://eve", v + 30, tags=["kb"], user_id=EVE)
    await ch.get_client().insert(
        "document_facets",
        [
            _facet(org, "i://a", "team", "Finance", "keyword"),
            _facet(org, "i://a", "team", "Audit", "keyword"),
            _facet(org, "i://a", "owner", "Zed Able", "person"),
            _facet(org, "i://a", "budget", "12.5", "number", value_number=12.5),
            _facet(org, "i://a", "team", "Old", "keyword", removed=1),
            _facet(org, "i://b", "team", "Legal", "keyword"),
            _facet(org, "i://eve", "team", "Secret", "keyword", user_id=EVE),
        ],
    )
    record = {
        "org": org,
        "namespace": NS,
        "revision": 1,
        "content_sha256": "sha",
        "profile_digest": "d1",
        "state": "current",
        "actor": "agent:deriver",
    }
    await ch.get_client().insert(
        "item_derivations",
        [
            {**record, "source_uri": "i://a", "counts": {"facets": 4}},
            {**record, "source_uri": "i://b", "counts": {}, "profile_digest": "d2"},
            {**record, "source_uri": "i://eve", "counts": {"facets": 1}},
        ],
    )
    items = [(NS, "i://a"), (NS, "i://b"), (NS, "i://none")]
    erased = (NS, "i://eve")
    hidden = [(NS, "team"), (NS, "owner")]

    async def answers(facets: Any, classes: Any, items_of: Any, asked: list[Any]) -> Any:
        return {
            "item": await facets.item_facets(org, NS, "i://a", limit=10),
            "cut": await facets.item_facets(org, NS, "i://a", limit=2),
            "items": await facets.items_facets(org, asked, limit=10),
            "per_item": await facets.items_facets(org, asked, limit=1),
            "field": await facets.items_facets(org, asked, limit=10, field="team"),
            "record": await facets.facets_record(org, NS, "i://a", count="facets"),
            "none": await facets.facets_record(org, NS, "i://none", count="facets"),
            "masked": sorted(await classes.item_values(org, asked, hidden, limit=100)),
            "prefix": await items_of.derivations_by_prefix(org, NS, "i://"),
            "totals": await items_of.derivation_totals(org, NS, "i://", ["d1"]),
        }

    with cut._person(org):
        main = await answers(document_facets, field_classes, item_links, items)
        with_eve = await answers(document_facets, field_classes, item_links, [*items, erased])
    assert main["items"][NS, "i://a"] == {
        "budget": ["12.5"],
        "owner": ["Zed Able"],
        "team": ["Audit", "Finance"],
    }
    assert "Old" in {m.value for m in main["masked"]}
    assert erased in with_eve["items"]
    # The record read by prefix reads every owner, so the erased one is taken out of it.
    main["prefix"].pop("i://eve")
    main["totals"] = (1, 1)
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        assert await answers(shard_facets, shard_facets, shard_items, [*items, erased]) == main


async def test_the_witness_candidates_answer_as_mains(shards: Shards) -> None:
    """Each filter a candidate read takes, alone and combined, in key order and pages."""
    org = unique_org("twin-witness")
    f = await cut._populate(org)
    v = f.v + 100
    await _doc(org, "w://a", v, tags=["kb", "plan"], metadata={"date": "2026-03-01"})
    await _doc(org, "w://b", v + 10, tags=["kb"], metadata={"source_kind": "meeting"})
    await _doc(org, "w://c", v + 20, tags=["other"])
    await _doc(org, "w://gone", v + 30, tags=["kb"], deleted=True)
    await _doc(org, "w://eve", v + 40, tags=["kb"], user_id=EVE)
    since = DateRange(since=datetime(2026, 1, 1, tzinfo=UTC))
    filters = [
        CandidateFilter((NS,), uri_prefixes=("w://",)),
        CandidateFilter(
            (NS,), uri_prefixes=("w://",), tags=exact_tag_filter(["kb"], every=False, exclude=None)
        ),
        CandidateFilter(
            (NS,),
            uri_prefixes=("w://",),
            tags=exact_tag_filter(["kb", "plan"], every=True, exclude=None),
        ),
        CandidateFilter((NS,), uri_prefixes=("w://",), dated=since),
        CandidateFilter((NS,), uri_prefixes=("w://",), created=since, created_kinds=("meeting",)),
        CandidateFilter((NS,), source_tags=("kb",), uri_prefixes=("w://a", "w://b")),
    ]

    async def answers(reads: Any) -> list[Any]:
        out = []
        for c in filters:
            out.append(await reads.witness_candidates(org, c, after=("", ""), n=10))
            out.append(await reads.witness_candidates(org, c, after=(NS, "w://a"), n=1))
        return out

    with cut._person(org):
        main = await answers(item_links)
    assert [r["source_uri"] for r in main[0]] == ["w://a", "w://b", "w://c", "w://eve"]
    expected = [[r for r in rows if r["source_uri"] != "w://eve"] for rows in main]
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        found = await answers(shard_items)
    assert [[dict(r) for r in rows] for rows in found] == [
        [dict(r) for r in rows] for rows in expected
    ]


async def test_the_list_rows_carry_mains_properties_and_warning_counts(shards: Shards) -> None:
    org = unique_org("twin-list")
    f = await cut._populate(org)
    await _parses(org, f.v + 100)
    await _more_parses(org, f.v + 300)
    live = ["p://a", "p://b", "p://c", "p://e"]
    with cut._person(org):
        heads = await _head_versions(org, live)
        parsed = await anchor_views.warning_counts(
            org, await document_parses.page_parses(org, heads, warnings=True)
        )
    main = {
        uri: (
            parsed.properties.get((NS, uri)),
            parsed.anchor_warnings.get((NS, uri), 0),
            parsed.decision_warnings.get((NS, uri), 0),
        )
        for uri in live
    }
    assert main["p://e"] == ({"team": "a", "tier": "1"}, 2, 1)
    await _copy_and_erase(org, f.mirror)
    with cut._person(org):
        page = await shard_list.list_page(org, NS, principals(), limit=200, prefixes=["p://"])
    found = {
        d.source_uri: (d.properties, d.anchor_warnings, d.decision_warnings) for d in page.documents
    }
    assert found == main
