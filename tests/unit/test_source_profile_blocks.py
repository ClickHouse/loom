"""A source profile's block and strip rules: their rows, the checks an apply runs on them
and on the block and dictionary facet rules, a derive's block facets, links and issues,
the dry run's strips and blocks, and the issues a sync state keeps. A defect these fail
on: a refusal that names no field or reason, a dictionary rule over a dataset with no
served snapshot applied, a block by an unlisted author writing a facet, a thread's block
taken as its opener's when its turn map is missing or read stale, a strong relation
lifting a block link no listed author and trust entry made strong, a build without the
blocks contributor undoing its rows or reading this build's records as behind on facets,
a wave's blocks read on the event loop or through a cache off it, a turn map read for an
item that is no discussion, issues past the bound kept, a mirrored source showing them,
a preview that writes, and a listing that marks for a fetch a copy the current strip
rules can strip again, or reads the profile when no copy was stripped."""

from __future__ import annotations

import dataclasses
import json
import threading
import time
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import ValidationError
from server.core.ttl_cache import TtlCache
from server.identity.domain.relations import RelationDef
from server.knowledge.app import facet_dictionaries, item_links_write, source_profile, source_sync
from server.knowledge.domain import facets as facet_rules
from server.knowledge.domain import hidden_text, machine_blocks
from server.knowledge.domain import item_links as links_domain
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.derived_rules import DerivedRule, Step, to_json
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.item_links import LinkTally
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, sync_of, sync_shown
from server.knowledge.store import discussion_turns
from tests.fixtures.links import adversarial_re2
from tests.fixtures.links.relation_seed_world import world as relation_world
from tests.unit.loop_lag import worst_lag
from tests.unit.source_profile_world import SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import NS, ORG, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_source_profile import _sampling, _ticket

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
    "authors": ["name:Ada Admin"],
}
OUTCOME: dict[str, Any] = {
    "id": "outcome",
    "field": "outcome",
    "type": "keyword",
    "rule": {"kind": "block", "block": "verdict", "key": "outcome"},
}
FOOTER: dict[str, Any] = {"id": "footer", "pattern": r"(?m)^-- sent by the tracker$"}
DOCS = KnowledgeSource(ORG, NS, "docs", "gdrive", "id-docs")


def _profile(**keys: Any) -> SourceProfile:
    return SourceProfile.model_validate(keys)


def _rows(p: SourceProfile, version: int = 1) -> list[dict[str, Any]]:
    return [
        {"kind": kind, "rule_id": rule_id, "value": json.dumps(value), "version": version}
        for kind, rule_id, value in profiles.encode(p, version, extra={})
    ]


# ---- the rows ----


def test_block_and_strip_rules_are_stored_one_row_each_and_read_back_in_order() -> None:
    second = {**VERDICT, "id": "triage", "marker": "triage"}
    p = _profile(extractors=[TICKET], blocks=[VERDICT, second], boilerplate=[FOOTER])
    rows = _rows(p, 3)
    kinds = {r["rule_id"]: r["kind"] for r in rows}
    assert kinds["p_block_verdict"] == kinds["p_block_triage"] == "machine_block"
    assert kinds["p_boilerplate_footer"] == "boilerplate"
    value = json.loads(next(r["value"] for r in rows if r["rule_id"] == "p_block_verdict"))
    assert value["position"] == 0 and "enums" not in value  # a default is not stored
    back = profiles.decode(rows[::-1])
    assert back.profile == p and [b.id for b in back.profile.blocks] == ["verdict", "triage"]


def test_a_block_row_that_does_not_decode_is_named() -> None:
    rows = [*_rows(_profile()), {"kind": "machine_block", "rule_id": "p_block_x", "value": "{}"}]
    with pytest.raises(profiles.ProfileUnreadable) as e:
        profiles.decode(rows)
    assert e.value.row == "p_block_x"


# ---- the checks an apply runs ----


def _refused(p: SourceProfile) -> ValidationError:
    with pytest.raises(ValidationError) as e:
        source_profile.validate_blocks(p, _relations())
    return e.value


# A derived rule over `references`, and a relation whose far end is a person.
AFFECTS = RelationDef(
    "affects", derived=to_json(DerivedRule("affects", (Step("references", "out"),)))
)
OWNED_BY = RelationDef("owned_by", to_types=("entity:person",))


def _relations() -> Any:
    return relation_world(retired=("replaced_by",), extra=(AFFECTS, OWNED_BY))


def test_a_valid_block_rule_passes() -> None:
    source_profile.validate_blocks(_profile(extractors=[TICKET], blocks=[VERDICT]), _relations())


@pytest.mark.parametrize(
    ("change", "reason", "field"),
    [
        ({"enums": {"missing": ["a"]}}, "block_enum_key", "profile.blocks[0].enums"),
        ({"required": ["missing"]}, "block_required_key", "profile.blocks[0].required"),
        (
            {"fields": {"r": {"type": "keyword", "link": {"relation": "references", "extractor": "x"}}}},
            "block_extractor_unknown",
            "profile.blocks[0].fields.r.extractor",
        ),
        (
            {"fields": {"r": {"type": "keyword", "link": {"relation": "nope", "extractor": "ticket_refs"}}}},
            "relation_unknown",
            "profile.blocks[0].fields.r.relation",
        ),
        (
            {"fields": {"r": {"type": "keyword", "link": {"relation": "replaced_by", "extractor": "ticket_refs"}}}},
            "relation_retired",
            "profile.blocks[0].fields.r.relation",
        ),
        (
            {"fields": {"r": {"type": "keyword", "link": {"relation": "supersedes", "extractor": "ticket_refs"}}}},
            "relation_reserved",
            "profile.blocks[0].fields.r.relation",
        ),
        (
            {"fields": {"r": {"type": "keyword", "link": {"relation": "affects", "extractor": "ticket_refs"}}}},
            "derived_relation",
            "profile.blocks[0].fields.r.relation",
        ),
        (
            {"fields": {"r": {"type": "keyword", "link": {"relation": "owned_by", "extractor": "ticket_refs"}}}},
            "profile_endpoint_type",
            "profile.blocks[0].fields.r.relation",
        ),
    ],
)  # fmt: skip
def test_a_block_rule_this_build_would_not_read_as_written_is_refused(
    change: dict[str, Any], reason: str, field: str
) -> None:
    rule = {**VERDICT, "required": [], **change}
    e = _refused(_profile(extractors=[TICKET], blocks=[rule]))
    assert (e.extra["reason"], e.extra["field"]) == (reason, field)


def test_a_block_field_linking_by_a_derived_rule_says_it_is_computed_at_read() -> None:
    link = {"relation": "affects", "extractor": "ticket_refs"}
    rule = {**VERDICT, "required": [], "fields": {"r": {"type": "keyword", "link": link}}}
    e = _refused(_profile(extractors=[TICKET], blocks=[rule]))
    assert e.message == (
        "profile.blocks[0].fields.r.relation: block verdict field r: relation affects is a "
        "derived rule, computed at read and never stored"
    )


def test_a_block_field_linking_by_a_decision_relation_names_the_block_and_field() -> None:
    link = {"relation": "supersedes", "extractor": "ticket_refs"}
    rule = {**VERDICT, "required": [], "fields": {"r": {"type": "keyword", "link": link}}}
    e = _refused(_profile(extractors=[TICKET], blocks=[rule]))
    assert e.message == (
        "profile.blocks[0].fields.r.relation: block verdict field r: relation supersedes is "
        "written only by Loom, from decision lineage; use another relation, registered under "
        "a name of your own"
    )


def test_a_marker_another_block_rule_takes_in_any_case_is_refused() -> None:
    plain = {**VERDICT, "fields": {"k": {"type": "keyword"}}, "required": []}
    again = {**plain, "id": "again", "marker": "VERDICT"}
    e = _refused(_profile(blocks=[plain, again]))
    assert (e.extra["reason"], e.extra["field"]) == (
        "block_marker_duplicate",
        "profile.blocks[1].marker",
    )
    assert e.message.startswith("profile.blocks[1].marker: block again: block verdict")


def test_more_block_rules_than_the_bound_are_refused() -> None:
    plain = {**VERDICT, "fields": {"k": {"type": "keyword"}}, "required": []}
    rules = [{**plain, "id": f"b{i}"} for i in range(profiles.BLOCK_RULES_MAX + 1)]
    e = _refused(_profile(blocks=rules))
    assert (e.extra["reason"], e.extra["field"]) == ("block_rules_max", "profile.blocks")
    bound = profiles.BLOCK_RULES_MAX
    assert e.message == f"profile.blocks holds {bound + 1} rules; at most {bound}"


@pytest.mark.parametrize(
    ("rules", "reason", "message"),
    [
        (
            [{"id": "both", "heading": "a", "pattern": "b"}],
            "boilerplate_rule_shape",
            "profile.boilerplate[0]: boilerplate both: send exactly one of heading and pattern",
        ),
        ([{"id": "none"}], "boilerplate_rule_shape", "profile.boilerplate[0]: boilerplate none"),
        ([{"id": "bad", "pattern": "(unclosed"}], "boilerplate_pattern", "profile.boilerplate[0]"),
        (
            [{"id": f"s{i}", "heading": "x"} for i in range(profiles.BOILERPLATE_RULES_MAX + 1)],
            "boilerplate_rules_max",
            f"profile.boilerplate holds {profiles.BOILERPLATE_RULES_MAX + 1} rules; at most "
            f"{profiles.BOILERPLATE_RULES_MAX}",
        ),
    ],
)
def test_a_strip_rule_this_build_would_not_run_is_refused(
    rules: list[dict[str, Any]], reason: str, message: str
) -> None:
    with pytest.raises(ValidationError) as e:
        source_profile.validate_boilerplate(_profile(boilerplate=rules))
    assert e.value.extra["reason"] == reason
    assert e.value.message.startswith(message)


DICTIONARY: dict[str, Any] = {
    "id": "error_name",
    "field": "error_name",
    "type": "keyword",
    "rule": {
        "kind": "dictionary",
        "input": "outcome",
        "source_uri": "kb://acme/codes.csv",
        "dataset_id": "t1",
        "key_column": "code",
        "value_column": "name",
    },
}
CATALOG = {
    "dataset_id": "t1",
    "snapshot_id": 5,
    "schema": json.dumps([
        {"name": "code", "type": "string", "inferred": "string", "slot": "s1"},
        {"name": "name", "type": "string", "inferred": "string", "slot": "s2"},
        {"name": "opened", "type": "date", "inferred": "date", "slot": "t1"},
    ]),
}  # fmt: skip


# The (namespace, document) pairs whose live document carries a removal entry.
REMOVED: set[tuple[str, str]] = set()


@pytest.fixture
def catalogs(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str, str], Any]:
    """The served catalog of each (namespace, document, dataset id), read through the
    real `served_catalogs` from stores that answer by namespace; a document in `REMOVED`
    is live to a read that is not for every reader alone."""
    held: dict[tuple[str, str, str], Any] = {(NS, "kb://acme/codes.csv", "t1"): CATALOG}
    facet_dictionaries._CATALOGS.clear()
    REMOVED.clear()

    async def fresh(org: str, ns: str, uris: list[str]) -> list[str]:
        return uris

    async def versions(
        org: str, ns: str, uris: list[str], *, every_reader: bool = False
    ) -> dict[str, int]:
        return {
            u: 3
            for u in uris
            if any(k[:2] == (ns, u) for k in held) and not (every_reader and (ns, u) in REMOVED)
        }

    async def at_version(org: str, ns: str, uri: str, v: int, **kw: Any) -> list[Any]:
        catalog = held.get((ns, uri, kw["dataset_id"]))
        return [catalog] if catalog is not None else []

    monkeypatch.setattr(facet_dictionaries.copy_freshness, "served", fresh)
    monkeypatch.setattr(facet_dictionaries.documents_store, "live_versions", versions)
    monkeypatch.setattr(facet_dictionaries.datasets_store, "at_version", at_version)
    return held


@pytest.mark.parametrize(
    ("facets", "reason", "field"),
    [
        (
            [{**OUTCOME, "rule": {**OUTCOME["rule"], "block": "other"}}],
            "block_unknown",
            "profile.facets[0].rule.block",
        ),
        (
            [{**OUTCOME, "rule": {**OUTCOME["rule"], "key": "missing"}}],
            "block_unknown",
            "profile.facets[0].rule.block",
        ),
        ([{**OUTCOME, "type": "number"}], "block_facet_type", "profile.facets[0].type"),
        (
            [{**DICTIONARY, "rule": {**DICTIONARY["rule"], "input": "nothing"}}],
            "dictionary_input_unknown",
            "profile.facets[0].rule.input",
        ),
        (
            [OUTCOME, {**DICTIONARY, "rule": {**DICTIONARY["rule"], "dataset_id": "t9"}}],
            "dictionary_dataset_missing",
            "profile.facets[1].rule.dataset_id",
        ),
        (
            [OUTCOME, {**DICTIONARY, "rule": {**DICTIONARY["rule"], "value_column": "label"}}],
            "dictionary_column_unknown",
            "profile.facets[1].rule.value_column",
        ),
    ],
)
async def test_a_block_or_dictionary_facet_rule_that_reads_nothing_is_refused(
    catalogs: dict[tuple[str, str, str], Any],
    facets: list[dict[str, Any]],
    reason: str,
    field: str,
) -> None:
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=facets)
    with pytest.raises(ValidationError) as e:
        await source_profile.validate_facet_sources(ORG, NS, p)
    assert (e.value.extra["reason"], e.value.extra["field"]) == (reason, field)


async def test_a_dictionary_column_of_another_type_is_named_as_no_text_or_number_column(
    catalogs: dict[tuple[str, str, str], Any],
) -> None:
    """A date column exists, but a code or a name is read only from a text or number
    column: the refusal says so rather than that the column is missing."""
    rule = {**DICTIONARY, "rule": {**DICTIONARY["rule"], "value_column": "opened"}}
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, rule])
    with pytest.raises(ValidationError) as e:
        await source_profile.validate_facet_sources(ORG, NS, p)
    assert e.value.extra["reason"] == "dictionary_column_unknown"
    assert e.value.message == (
        "profile.facets[1].rule.value_column: facet error_name: dataset t1 has no text or "
        "number column opened"
    )


def test_a_derived_rule_that_reads_only_a_dictionary_rules_field_is_refused() -> None:
    """A derive adds the names once every other rule ran, so a derived rule never reads
    them."""
    derived = {"kind": "derived", "op": "first_of", "inputs": ["error_name"]}
    first = {"id": "first", "field": "first", "type": "keyword", "rule": derived}
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, DICTIONARY, first])
    with pytest.raises(ValidationError) as e:
        source_profile.validate_facets(p)
    assert (e.value.extra["reason"], e.value.extra["field"]) == (
        "facet_derived_input",
        "profile.facets[2].rule.inputs",
    )
    assert "only a dictionary rule sets" in e.value.message
    on_input = {**first, "rule": {**derived, "inputs": ["outcome"]}}
    source_profile.validate_facets(
        _profile(blocks=[VERDICT], facets=[OUTCOME, DICTIONARY, on_input])
    )


async def test_block_and_dictionary_facet_rules_over_what_exists_pass(
    catalogs: dict[tuple[str, str, str], Any],
) -> None:
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, DICTIONARY])
    await source_profile.validate_facet_sources(ORG, NS, p)


async def test_a_dataset_ingested_after_a_refusal_passes_at_once(
    catalogs: dict[tuple[str, str, str], Any],
) -> None:
    later = "kb://acme/later.csv"
    rule = {**DICTIONARY, "rule": {**DICTIONARY["rule"], "source_uri": later}}
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, rule])
    with pytest.raises(ValidationError) as e:
        await source_profile.validate_facet_sources(ORG, NS, p)
    assert e.value.extra["reason"] == "dictionary_dataset_missing"
    catalogs[(NS, later, "t1")] = CATALOG
    await source_profile.validate_facet_sources(ORG, NS, p)


async def test_a_dataset_held_only_in_another_namespace_is_refused_as_a_missing_one(
    catalogs: dict[tuple[str, str, str], Any],
) -> None:
    elsewhere = "kb://acme/elsewhere.csv"
    rule = {**DICTIONARY, "rule": {**DICTIONARY["rule"], "source_uri": elsewhere}}
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, rule])
    catalogs[("other", elsewhere, "t1")] = CATALOG
    await source_profile.validate_facet_sources(ORG, "other", p)  # its own namespace reads it
    refusals = []
    for held in (True, False):
        if not held:
            del catalogs[("other", elsewhere, "t1")]
        facet_dictionaries._CATALOGS.clear()
        with pytest.raises(ValidationError) as e:
            await source_profile.validate_facet_sources(ORG, NS, p)
        refusals.append((e.value.message, e.value.extra))
    assert refusals[0] == refusals[1]
    assert refusals[0][1]["reason"] == "dictionary_dataset_missing"


async def test_a_dataset_whose_document_carries_a_removal_entry_is_refused_as_a_missing_one(
    catalogs: dict[tuple[str, str, str], Any],
) -> None:
    """Its names would reach every reader of the source, some of whom may not read the
    document: the apply refuses it as it refuses a document that does not exist, also
    once a read cached its catalog, so no caller the label condition hides it from learns
    that it exists."""
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, DICTIONARY])
    await source_profile.validate_facet_sources(ORG, NS, p)  # its catalog is cached
    REMOVED.add((NS, DICTIONARY["rule"]["source_uri"]))
    absent = {**DICTIONARY, "rule": {**DICTIONARY["rule"], "source_uri": "kb://acme/absent.csv"}}
    refusals = []
    for rule in (DICTIONARY, absent):
        with pytest.raises(ValidationError) as e:
            await source_profile.validate_facet_sources(
                ORG, NS, _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, rule])
            )
        refusals.append((e.value.message.replace("absent", "codes"), e.value.extra))
    assert refusals[0] == refusals[1]
    assert refusals[0][1]["reason"] == "dictionary_dataset_missing"


# ---- a derive ----

ISSUE = "https://tracker.example.com/acme/41"
TEXT = (
    "Seen in production.\n\n"
    "```verdict\noutcome: fixed\nrelated: OPS-7\n```\n\n"
    "<!-- verdict outcome: wontfix -->\n"
)


def _store_profile(store: Store, p: SourceProfile) -> None:
    store.registered[(NS, "docs")] = DOCS.source_id
    store.profiles = [
        {"namespace": NS, "source_name": "docs", "source_id": DOCS.source_id, **r} for r in _rows(p)
    ]


@pytest.fixture
def no_turns(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    asked: list[Any] = []

    async def turn_maps_many(org: str, keys: Any) -> dict[Any, Any]:
        asked.append(list(keys))
        return {}

    monkeypatch.setattr(discussion_turns, "turn_maps_many", turn_maps_many)
    return asked


def _item(author: str) -> Any:
    row = doc(ISSUE, content=TEXT)
    return row.model_copy(update={"metadata": json.dumps({"source_author": author})})


async def test_a_derive_writes_a_listed_authors_block_facet_and_its_links(
    links: Store, no_turns: list[Any]
) -> None:
    trust = [{"id": "verdicts", "rule": "block:verdict", "author": "Ada Admin"}]
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME], trust=trust)
    _store_profile(links, p)
    tally = LinkTally()
    with item_links_write.tally_into(tally):
        await item_links_write.on_wave([stored(_item("ADA Admin"))])
    assert no_turns == []  # no discussion: it stores no turn map
    # the later block wins: the comment one
    assert links.live_facet_values(ISSUE) == {"outcome": ["wontfix"]}
    assert tally.block_issues == []


async def test_a_derive_reads_a_comment_block_a_read_leaves_out(
    links: Store, no_turns: list[Any]
) -> None:
    """The screen marks an HTML comment hidden, so a read leaves it out, and the derive's
    links and other facet rules read the text without it. The block rules read the
    stored text, where a block written as a comment is read all the same: the comment
    block wins, and its facet's span is its place in the stored text."""
    trust = [{"id": "verdicts", "rule": "block:verdict", "author": "Ada Admin"}]
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME], trust=trust)
    _store_profile(links, p)
    comment = "<!-- verdict outcome: wontfix -->"
    at = TEXT.index(comment)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(comment), "markup_comment", "", at, at + len(comment)
    )
    row = _item("Ada Admin").model_copy(
        update={"hidden_json": hidden_text.spans_json([span], checked=True), "hidden_checked": 1}
    )
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(ISSUE) == {"outcome": ["wontfix"]}
    [written] = [json.loads(f["explain"]) for f in links.facets if f["field"] == "outcome"]
    start, end = written["span"]
    assert start == at and "outcome: wontfix" in TEXT[start:end]


async def test_a_derive_reads_no_comment_block_inside_hidden_text(
    links: Store, no_turns: list[Any]
) -> None:
    """A defect: a block written as an HTML comment was read whatever passage held it,
    so one inside a vanish run, which a person reading the document never sees, gave its
    facet value and links. The comment there is not read: the fenced block's value holds."""
    trust = [{"id": "verdicts", "rule": "block:verdict", "author": "Ada Admin"}]
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME], trust=trust)
    _store_profile(links, p)
    comment = "<!-- verdict outcome: wontfix -->"
    at = TEXT.index(comment)
    run = TEXT[at - 2 : at + len(comment)]  # the run opens on the line before
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(run), "vanish", "", at - 2, at + len(comment)
    )
    row = _item("Ada Admin").model_copy(
        update={"hidden_json": hidden_text.spans_json([span], checked=True), "hidden_checked": 1}
    )
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(ISSUE) == {"outcome": ["fixed"]}


async def test_a_block_holding_a_lone_surrogate_reads_as_the_stored_text_does(
    links: Store, no_turns: list[Any]
) -> None:
    """A derive's text can hold a lone surrogate, which the stored text holds as `?`:
    the block reads it so, and the wave does not fail on it."""
    _store_profile(links, _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME]))
    row = doc(ISSUE, content="```verdict\noutcome: fi\ud800xed\n```\n")
    row = row.model_copy(update={"metadata": json.dumps({"source_author": "Ada Admin"})})
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(ISSUE) == {"outcome": ["fi?xed"]}


async def test_an_unlisted_authors_block_writes_no_facet_and_is_an_issue(
    links: Store, no_turns: list[Any]
) -> None:
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME])
    _store_profile(links, p)
    tally = LinkTally()
    with item_links_write.tally_into(tally):
        await item_links_write.on_wave([stored(_item("Bo Other"))])
    assert links.live_facet_values(ISSUE) == {}
    assert tally.block_issues == [
        {"address": ISSUE, "block": "verdict", "reason": "block_untrusted"},
        {"address": ISSUE, "block": "verdict", "reason": "block_untrusted"},
    ]
    record = links.record(ISSUE)
    assert record is not None and record["counts"]["block_untrusted"] == 2


async def test_a_discussion_without_its_turn_map_trusts_no_block(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread's map names who wrote each block. The derive reads it as its own write,
    so a replica that has not seen the map a write just stored does not answer without
    it; a thread with no map (its write deferred) has no block of a known author, not
    every block by the thread's opener."""
    read: list[bool] = []

    async def no_map(org: str, keys: Any) -> dict[Any, Any]:
        read.append(sequential_reads_active())
        return {}

    monkeypatch.setattr(discussion_turns, "turn_maps_many", no_map)
    _store_profile(links, _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME]))
    opened_by_ada = {"source_author": "Ada Admin", "source_item_type": "issue_thread"}
    row = doc(ISSUE, content=TEXT).model_copy(update={"metadata": json.dumps(opened_by_ada)})
    tally = LinkTally()
    with item_links_write.tally_into(tally):
        await item_links_write.on_wave([stored(row)])
    assert read == [True]
    assert links.live_facet_values(ISSUE) == {}
    assert [i["reason"] for i in tally.block_issues] == ["block_untrusted"] * 2


async def test_a_blocks_link_is_its_own_and_goes_with_the_block(
    links: Store, no_turns: list[Any]
) -> None:
    one = {**VERDICT, "fields": {"related": VERDICT["fields"]["related"]}, "required": []}
    p = _profile(extractors=[TICKET], blocks=[one], trust=[])
    _store_profile(links, p)
    text = "```verdict\nrelated: OPS-7\n```\n"
    row = doc(ISSUE, content=text).model_copy(
        update={"metadata": json.dumps({"source_author": "Ada Admin"})}
    )
    await item_links_write.on_wave([stored(row)])
    live = links.live(ISSUE)
    block = [k for k in live if k[0].startswith("block:")]
    assert block == [("block:docs/verdict@1", "references", "https://tracker.example.com/OPS/7")]
    assert live[block[0]]["authority"] == "lead"
    gone = row.model_copy(update={"content": "No block now.", "revision": 2})
    await item_links_write.on_wave([stored(gone)])
    assert not [k for k in links.live(ISSUE) if k[0].startswith("block:")]


LINKED = "```verdict\noutcome: fixed\nrelated: OPS-7\n```\n"
BY_ADA = [{"id": "verdicts", "rule": "block:verdict", "author": "Ada Admin"}]


def _linked(author: str, text: str = LINKED, uri: str = ISSUE) -> Any:
    row = doc(uri, content=text)
    return row.model_copy(update={"metadata": json.dumps({"source_author": author})})


def _block_link(store: Store) -> tuple[str, str]:
    (key,) = [k for k in store.live(ISSUE) if k[0].startswith("block:")]
    row = store.live(ISSUE)[key]
    return row["authority"], row["authority_rule"]


async def test_on_a_strong_relation_only_a_listed_author_an_entry_names_is_strong(
    links: Store, no_turns: list[Any]
) -> None:
    """`tracks` is registered with the strong authority class, which settles a declared
    link strong by itself; a block link's ceiling keeps it a lead unless both the author
    list and a trust entry name its author."""
    fields = {**VERDICT["fields"], "related": {"type": "keyword", "link": {"relation": "tracks", "extractor": "ticket_refs"}}}  # fmt: skip
    rule = {**VERDICT, "fields": fields}
    for author, trust, settled in (
        ("Bo Other", BY_ADA, ("lead", "")),  # unlisted, though an entry names "anyone"
        ("Ada Admin", [], ("lead", "")),  # listed, no entry
        ("Ada Admin", BY_ADA, ("strong", "verdicts")),
    ):
        p = _profile(extractors=[TICKET], blocks=[rule], trust=trust)
        _store_profile(links, p)
        await item_links_write.on_wave([stored(_linked(author))])
        assert _block_link(links) == settled, author


async def test_a_derive_names_no_code_from_a_dataset_whose_document_carries_a_removal_entry(
    links: Store,
    no_turns: list[Any],
    catalogs: dict[tuple[str, str, str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The derive reads as the sync worker, from whom the label condition hides nothing,
    and its names are read through the item that holds the code: a document some reader
    of the namespace may not read names no code, which counts unavailable."""

    async def lookup(catalog: Any, key: str, value: str, keys: list[str]) -> dict[str, str]:
        return {k: f"name of {k}" for k in keys}

    monkeypatch.setattr(facet_dictionaries.datasets_store, "lookup", lookup)
    facet_dictionaries._NAMES.clear()
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME, DICTIONARY], trust=BY_ADA)
    _store_profile(links, p)
    await item_links_write.on_wave([stored(_linked("Ada Admin", uri=f"{ISSUE}-named"))])
    assert links.live_facet_values(f"{ISSUE}-named") == {
        "outcome": ["fixed"],
        "error_name": ["name of fixed"],
    }
    REMOVED.add((NS, DICTIONARY["rule"]["source_uri"]))
    await item_links_write.on_wave([stored(_linked("Ada Admin"))])
    assert links.live_facet_values(ISSUE) == {"outcome": ["fixed"]}
    record = links.record(ISSUE)
    assert record is not None and record["counts"]["facet:dictionary_unavailable"] == 1


async def test_a_derive_without_the_blocks_contributor_leaves_what_it_wrote(
    links: Store, no_turns: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that predates block rules registers no `block:` contributor: its derive
    over items this build derived writes nothing, and this build's next derive neither."""
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME], trust=BY_ADA)
    _store_profile(links, p)
    row = stored(_linked("Ada Admin"))
    await item_links_write.on_wave([row])
    assert _block_link(links) == ("strong", "verdicts")
    assert links.live_facet_values(ISSUE) == {"outcome": ["fixed"]}
    registered = item_links_write._CONTRIBUTORS
    mark = links.mark()
    earlier = tuple(c for c in registered if c.digest_class != profiles.BLOCKS_CLASS)
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", earlier)
    assert "block:" not in item_links_write.owned_classes()
    await item_links_write.on_wave([row])
    assert links.since(mark) == []
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", registered)
    await item_links_write.on_wave([row])
    assert links.since(mark) == []


async def test_a_waves_blocks_are_read_in_one_worker_thread_that_reads_no_cache(
    links: Store, no_turns: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wave holding a mebibyte of adversarial text reads every item's blocks in the
    contributors' one worker thread, while the event loop keeps ticking; nothing in that
    thread reads or fills a cache, which is not thread-safe."""
    p = _profile(extractors=[TICKET], blocks=[VERDICT], facets=[OUTCOME], trust=BY_ADA)
    _store_profile(links, p)
    read_on: list[int] = []
    took: list[float] = []
    cached_on: set[int] = set()
    evaluate, get, put = machine_blocks.evaluate, TtlCache.get, TtlCache.put

    def evaluate_spy(*a: Any, **kw: Any) -> Any:
        read_on.append(threading.get_ident())
        start = time.perf_counter()
        try:
            return evaluate(*a, **kw)
        finally:
            took.append(time.perf_counter() - start)

    def get_spy(self: Any, *a: Any, **kw: Any) -> Any:
        cached_on.add(threading.get_ident())
        return get(self, *a, **kw)

    def put_spy(self: Any, *a: Any, **kw: Any) -> Any:
        cached_on.add(threading.get_ident())
        return put(self, *a, **kw)

    monkeypatch.setattr(machine_blocks, "evaluate", evaluate_spy)
    monkeypatch.setattr(TtlCache, "get", get_spy)
    monkeypatch.setattr(TtlCache, "put", put_spy)
    big = LINKED + adversarial_re2.inputs()["fences"]
    small = _linked("Ada Admin", uri=f"{ISSUE}-2")
    rows = [stored(_linked("Ada Admin", big)), stored(small)]
    _, lag = await worst_lag(item_links_write.on_wave(rows))
    here = threading.get_ident()
    assert len(read_on) == 2 and len(set(read_on)) == 1 and read_on[0] != here
    assert cached_on <= {here}
    # A read on the loop would stall it as long as the read took: a loaded machine slows both.
    assert lag < max(0.05, max(took) / 2), f"the loop stalled {lag * 1000:.0f} ms"
    assert links.live_facet_values(ISSUE) == {"outcome": ["fixed"]}


def test_the_blocks_class_is_derived_and_owns_block_asserters() -> None:
    assert profiles.BLOCKS_CLASS in item_links_write.derive_classes()
    (c,) = [c for c in item_links_write._CONTRIBUTORS if c.digest_class == profiles.BLOCKS_CLASS]
    assert c.asserters == ("block:",)


def test_a_build_that_runs_no_block_stack_or_dictionary_facet_rule_digests_facets_alike() -> None:
    """The `blocks` class digests the `block`, `stack_signature` and `dictionary` facet
    rules, and `facets` the others: a build that keeps those rules as stored and runs none
    digests `facets` as this one does, so it reads this build's records as current, and
    this build derives once each record it wrote, which holds no `blocks` digest."""
    team = {
        "id": "team",
        "field": "team",
        "type": "keyword",
        "rule": {"kind": "field", "path": "t"},
    }
    stack = {
        "id": "crash",
        "field": "crash",
        "type": "keyword",
        "rule": {"kind": "stack_signature", "fence": "trace"},
    }
    assert {r["kind"] for r in (OUTCOME["rule"], stack["rule"])} < profiles.BLOCKS_FACET_KINDS
    assert profiles.BLOCKS_FACET_KINDS <= set(facet_rules.RULE_KINDS)
    classes = (profiles.FACETS_CLASS, profiles.BLOCKS_CLASS)

    def digests(*facets: dict[str, Any]) -> dict[str, str]:
        return profiles.class_digests(_profile(extractors=[TICKET], facets=facets), classes)

    here = digests(OUTCOME, team, stack)
    earlier = profiles.class_digests(_profile(extractors=[TICKET], facets=[team]), classes[:1])
    assert here[profiles.FACETS_CLASS] == earlier[profiles.FACETS_CLASS] != ""
    assert profiles.digest_current(profiles.digest_text(here), earlier)
    assert not profiles.digest_current(profiles.digest_text(earlier), here)
    # A change to such a rule moves only `blocks`; one of them alone leaves `facets` empty.
    frames = digests(OUTCOME, team, {**stack, "rule": {**stack["rule"], "frames": 3}})
    assert frames[profiles.FACETS_CLASS] == here[profiles.FACETS_CLASS]
    assert frames[profiles.BLOCKS_CLASS] not in ("", here[profiles.BLOCKS_CLASS])
    alone = digests(stack)
    assert alone[profiles.FACETS_CLASS] == "" != alone[profiles.BLOCKS_CLASS]


# ---- the dry run ----


async def test_a_preview_lists_what_strip_rules_remove_and_the_blocks_read_and_writes_nothing(
    profile_world: ProfileWorld, links: Store, no_turns: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "https://tracker.example.com/acme/41"
    text = "Body.\n-- sent by the tracker\n<!-- verdict outcome: fixed -->\n"
    _sampling(monkeypatch, [_ticket(uri, text, source_author="bo@example.com")])
    got = await source_profile.preview(
        SOURCE, _profile(extractors=[TICKET], blocks=[VERDICT], boilerplate=[FOOTER])
    )
    (item,) = got.items
    assert [(s.rule, s.excerpt) for s in item.stripped or ()] == [
        ("footer", "-- sent by the tracker")
    ]
    assert [(b.block, b.author, b.state, b.trusted) for b in item.blocks or ()] == [
        ("verdict", "", "valid", False)  # an email is never shown
    ]
    assert item.refetch is None
    assert got.totals["stripped"] == 1 and got.totals["block_untrusted"] == 1
    assert links.calls == [] and profile_world.rows == []


async def test_a_preview_lists_no_strip_or_block_off_a_passage_a_read_leaves_out(
    profile_world: ProfileWorld, links: Store, no_turns: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A defect: a block or a strip match inside a hidden passage, such as an HTML comment
    no person showed to agents, is listed, telling the caller what the passage holds. The
    preview plans the text a read serves: neither exists there, and the strip after the
    passages counts its characters in that text."""
    uri = "https://tracker.example.com/acme/41"
    block, footer = "<!-- verdict outcome: fixed -->", "<!--\n-- sent by the tracker\n-->"
    text = f"Body.\n{block}\n{footer}\nMid.\n-- sent by the tracker\n"
    spans = [
        hidden_text.HiddenSpan(
            hidden_text.passage_sha256(passage), "markup_comment", "", at, at + len(passage)
        )
        for passage in (block, footer)
        for at in [text.index(passage)]
    ]
    hidden = hidden_text.spans_json(spans, checked=True)
    row = _ticket(uri, text, source_author="bo@example.com")
    _sampling(monkeypatch, [row.model_copy(update={"hidden_json": hidden, "hidden_checked": 1})])
    got = await source_profile.preview(
        SOURCE, _profile(extractors=[TICKET], blocks=[VERDICT], boilerplate=[FOOTER])
    )
    served = hidden_text.served(text, hidden).text
    (item,) = got.items
    assert not item.blocks and got.totals.get("block_untrusted", 0) == 0
    start = served.index("-- sent by the tracker")
    assert [(s.start, s.excerpt) for s in item.stripped or ()] == [
        (start, "-- sent by the tracker")
    ]
    assert got.totals["stripped"] == 1 and "fixed" not in got.model_dump_json()


async def test_a_preview_reads_a_block_after_a_left_out_passage_as_its_own_turns(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A defect: the preview plans the text a read serves, shorter by a passage left out
    of the first turn, with the turn map's offsets into the stored text, so a trusted
    author's block in the next turn reads as the first turn's author's. The map is
    carried onto the served text: the block is its own turn's, trusted."""
    uri = "https://tracker.example.com/acme/41"
    passage = "<!--\n" + "an internal note no person showed to agents " * 3 + "\n-->"
    first = f"Bo Other: it fails again.\n\n{passage}\n\nStill failing.\n"
    second = "Ada Admin: closing.\n```verdict\noutcome: fixed\n```\n"
    text = first + second
    at = text.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), "markup_comment", "", at, at + len(passage)
    )
    row = _ticket(uri, text, source_author="Bo Other", source_item_type="issue_thread")
    row = row.model_copy(
        update={"hidden_json": hidden_text.spans_json([span], checked=True), "hidden_checked": 1}
    )
    turns = (
        Turn(1, "Bo Other", 0, None, None, None, 0, len(first), "", None),
        Turn(2, "Ada Admin", 1, None, None, None, len(first), len(text), "", None),
    )
    people = (Participant("Bo Other", "bo@example.com", "U1"), Participant("Ada Admin", "", "U2"))
    tm = TurnMap(
        "chat", "issue_thread", None, "turn", None, "", "", people, turns, (), True
    )  # fmt: skip

    async def turn_maps_many(org: str, keys: Any) -> dict[Any, Any]:
        return {k: tm for k in keys if k == (row.namespace, uri, row.revision)}

    monkeypatch.setattr(discussion_turns, "turn_maps_many", turn_maps_many)
    _sampling(monkeypatch, [row])
    # the cut moves the block's start back past where the stored map's second turn opens
    assert text.index("```verdict") - len(passage) < len(first)
    got = await source_profile.preview(SOURCE, _profile(extractors=[TICKET], blocks=[VERDICT]))
    (item,) = got.items
    assert [(b.block, b.author, b.state, b.trusted) for b in item.blocks or ()] == [
        ("verdict", "ada admin", "valid", True)
    ]
    assert got.totals.get("block_untrusted", 0) == 0


async def test_a_preview_counts_an_item_only_a_fetch_makes_whole(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "https://tracker.example.com/acme/41"
    old = profiles.strip_entry(profiles.BoilerplateRule.model_validate(FOOTER))
    _sampling(monkeypatch, [_ticket(uri, "Body.\n", **{profiles.STRIPPED_BY_KEY: [old]})])
    got = await source_profile.preview(SOURCE, _profile(link_edges=True))
    (item,) = got.items
    assert item.refetch is True and got.totals["refetch"] == 1


# ---- the counts a sync state keeps ----


def test_the_sync_state_keeps_the_last_block_issues_and_a_mirror_shows_none() -> None:
    tally = LinkTally()
    for i in range(links_domain.BLOCK_ISSUES_KEPT + 5):
        tally.add_block_issues(f"kb://a/{i}", [("verdict", "block_invalid_enum")])
    detail = tally.detail()
    kept = detail["block_issues"]
    assert len(kept) == links_domain.BLOCK_ISSUES_KEPT and kept[0]["address"] == "kb://a/5"
    stored_detail = json.dumps({**detail, "block_issues": [*kept[:2], {"address": 1}, "x"]})
    assert sync_of(stored_detail)["block_issues"] == kept[:2]
    mirrored = dataclasses.replace(DOCS, access=MIRRORED_ACCESS)
    assert "block_issues" not in sync_shown(mirrored, stored_detail)
    assert sync_shown(DOCS, stored_detail)["block_issues"] == kept[:2]


async def test_the_listing_marks_a_copy_a_changed_strip_rule_stripped_for_a_fetch(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = profiles.BoilerplateRule(id="footer", pattern="x")
    _store_profile(links, _profile(boilerplate=[now.model_dump(exclude_none=True)]))
    before = profiles.strip_entry(profiles.BoilerplateRule(id="footer", pattern="y"))
    copies = [
        {"source_uri": ISSUE, "revision": "1", "stripped_by": before},
        {"source_uri": f"{ISSUE}-2", "revision": "1", "stripped_by": profiles.strip_entry(now)},
        {"source_uri": f"{ISSUE}-3", "revision": "1", "stripped_by": ""},
    ]
    await source_sync.mark_refetch(DOCS, copies)
    assert [c.get("boilerplate_refetch") for c in copies] == ["1", None, None]
    reads: list[KnowledgeSource] = []

    async def unreadable(src: KnowledgeSource) -> Any:
        reads.append(src)
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(source_profile, "read", unreadable)
    unstripped = [{"source_uri": ISSUE, "revision": "1", "stripped_by": ""}]
    await source_sync.mark_refetch(DOCS, unstripped)
    assert reads == []  # no copy was stripped: no profile read
    stale = [{"source_uri": ISSUE, "revision": "1", "stripped_by": before}]
    await source_sync.mark_refetch(DOCS, stale)
    assert reads == [DOCS] and "boilerplate_refetch" not in stale[0]  # read again next pass
