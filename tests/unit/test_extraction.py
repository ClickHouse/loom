"""Reference extractors over one stored item: the extractors a profile runs, its container
rule, the facts an item gives them, and the links and mentions they assert. A defect
these fail on: a default run at another version than the one shipped, an unknown
default that runs something, a container rule with no field let through, a bare
reference that does not resolve in the item's own container, a range read from the
item's number alone, a preview's highest number read from items it may not read, a
contact written into an address, a match cap that is not shared by the item's
extractors, a drop counted under no extractor, and a preview whose matches are out of
text order within an extractor or name the contact they dropped, a reference in two
fields asserted twice or at the weaker field's authority, a deployment's rule that
reads an item past its bound or skips a long item's first references, a stop counted
under no extractor, a key output that fails the item, and an extractor this build does
not run whose links are not held."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import (
    declared_links,
    extraction,
    reference_rules,
    source_fields,
)
from server.knowledge.domain.extraction import CompiledExtractor
from server.knowledge.domain.item_links import Authority, DeriveInput, ItemRef
from server.knowledge.domain.reference_rules import ReferenceRule
from server.knowledge.domain.source_profile import (
    ExtractorSpec,
    SourceProfile,
    StoredProfile,
    extractor_specs,
)

OWNER = "https://tracker.example.com/OPS/41"
PROJECT = r"^https://tracker\.example\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$"
PREFIX = "https://tracker.example.com/{project}/"
CONTAINER = {"pattern": PROJECT, "prefix": PREFIX}

TICKET: dict[str, Any] = {
    "id": "ticket_refs",
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
TEAM: dict[str, Any] = {
    "id": "team_mentions",
    "pattern": r"@(?P<team>[a-z0-9.@-]{2,40})",
    "address": {"template": "https://people.example.com/{team}", "context": "none"},
    "output": [{"type": "mention", "entity_kind": "team", "capture": "team"}],
}
BARE: dict[str, Any] = {
    "id": "bare_refs",
    "pattern": r"(?:(?P<project>[A-Z]{2,5})/)?#(?P<number>[0-9]{1,6})\b",
    "address": {
        "template": "https://tracker.example.com/{project}/{number}",
        "context": "container",
    },
    "validators": [{"type": "range", "capture": "number", "margin": 10}],
    "output": [{"type": "link", "relation": "fixes"}],
}


def _profile(*entries: dict[str, Any], **keys: Any) -> SourceProfile:
    return SourceProfile.model_validate({"extractors": list(entries), **keys})


def _compiled(p: SourceProfile) -> tuple[CompiledExtractor, ...]:
    container = extraction.NO_CONTAINER
    if p.container is not None:
        container = extraction.container_of(p.container.pattern, p.container.prefix)
    return tuple(
        CompiledExtractor(s, reference_rules.compiled_json(s.rule_json, container.fields))
        for s in extractor_specs(p.extractors, reference_rules.default_rules())
    )


def _input(
    p: SourceProfile,
    text: str,
    *,
    title: str = "",
    owner: str = OWNER,
    known: dict[str, int] | None = None,
    source: str = "tickets",
    **metadata: Any,
) -> DeriveInput:
    return DeriveInput(
        item=ItemRef("acme", "eng", owner, 1, source),
        owner_address=owner,
        title=title,
        text=text,
        tags=(),
        metadata=metadata,
        profile=StoredProfile(p),
        writer_is_sync=True,
        known_numbers=known or {},
        extractors=_compiled(p),
    )


def _run(inp: DeriveInput, *, limit: int = 500, notes: int = 0) -> Any:
    p = inp.profile.profile
    container = extraction.NO_CONTAINER
    if p.container is not None:
        container = extraction.container_of(p.container.pattern, p.container.prefix)
    facts = extraction.item_facts(inp, container)
    return extraction.contribute(inp, facts, inp.extractors, p.trust, limit=limit, notes=notes)


def _ends(c: Any) -> list[tuple[str, str, str]]:
    return [(a.relation, a.to_address, a.asserter) for a in c.links]


# ---- the extractors a profile runs ----


def test_a_default_runs_at_its_shipped_version_and_an_inline_rule_as_given() -> None:
    shipped = reference_rules.default_rule("url_references")
    specs = extractor_specs(
        _profile({"default": "url_references"}, TICKET).extractors, reference_rules.default_rules()
    )
    assert [s.label for s in specs] == [
        f"default/url_references@{shipped.version}",
        "deployment/ticket_refs@1",
    ]
    assert specs[0].rule == shipped
    assert specs[0].rule_json == reference_rules.canonical_json(shipped)


def test_a_default_this_build_does_not_ship_runs_nothing() -> None:
    entries = _profile({"default": "no_such_rule"}, {**TICKET, "version": 5}).extractors
    specs = extractor_specs(entries, reference_rules.default_rules())
    assert [s.label for s in specs] == ["deployment/ticket_refs@5"]


def test_an_extractor_names_its_source_and_version_as_asserter() -> None:
    (ce,) = _compiled(_profile(TICKET))
    assert ce.asserter("tickets") == "extractor:tickets/ticket_refs@1"
    assert (ce.origin, ce.id, ce.version) == ("deployment", "ticket_refs", 1)
    assert isinstance(ce.spec, ExtractorSpec)


# ---- the container rule ----


def test_a_container_rule_reads_its_fields_and_number_from_the_address() -> None:
    spec = extraction.container_of(PROJECT, PREFIX)
    assert spec.order == ("project",) and spec.number_group == 2
    assert spec.prefix_of({"project": "OPS"}) == "https://tracker.example.com/OPS/"
    assert spec.prefix_of({}) == ""


@pytest.mark.parametrize(
    ("pattern", "prefix", "reason", "field"),
    [
        (r"^https://x\.example\.com/([0-9]+)$", "x", "container_invalid", "pattern"),
        (r"^https://x\.example\.com/(?P<number>[0-9]+)$", "x", "container_invalid", "pattern"),
        (PROJECT, "https://x.example.com/{team}/", "template_field", "prefix"),
        (PROJECT, "https://x.example.com/{project/", "template_field", "prefix"),
        (PROJECT, "https://x.example.com/{project!r}/", "template_field", "prefix"),
        ("(?P<project>[A-Z]+", PREFIX, "pattern_invalid", "pattern"),
    ],
)
def test_a_container_rule_that_cannot_place_an_item_is_refused(
    pattern: str, prefix: str, reason: str, field: str
) -> None:
    with pytest.raises(ValidationError) as e:
        extraction.container_of(pattern, prefix)
    assert e.value.extra["reason"] == reason
    assert e.value.extra["field"] == f"profile.container.{field}"


def test_the_highest_known_number_is_the_larger_of_the_items_and_the_stored() -> None:
    p = _profile(BARE, container=CONTAINER)
    spec = extraction.container_of(PROJECT, PREFIX)
    prefix = "https://tracker.example.com/OPS/"
    for known, want in (({}, 41), ({prefix: 90}, 90), ({prefix: 7}, 41)):
        facts = extraction.item_facts(_input(p, "", known=known), spec)
        assert facts.container == {"project": "OPS"}
        assert facts.highest_known == want
    elsewhere = extraction.item_facts(_input(p, "", owner="kb://notes/a.md"), spec)
    assert (elsewhere.container, elsewhere.highest_known) == ({}, None)


def test_the_highest_numbers_of_readable_items_are_read_from_their_addresses() -> None:
    spec = extraction.container_of(PROJECT, PREFIX)
    owners = [
        "https://tracker.example.com/OPS/41",
        "https://tracker.example.com/OPS/7",
        "https://tracker.example.com/ENG/3",
        "https://tracker.example.com/ENG/0",
        "kb://notes/a.md",
    ]
    assert extraction.highest_numbers(spec, owners) == {
        "https://tracker.example.com/OPS/": 41,
        "https://tracker.example.com/ENG/": 3,
    }
    assert extraction.highest_numbers(extraction.NO_CONTAINER, owners) == {}


def test_the_items_kind_and_author_come_from_the_synced_metadata() -> None:
    meta = {source_fields.AUTHOR_KEY: "Ada Example", "source_kind": "linear"}
    facts = extraction.item_facts(_input(_profile(TICKET), "", **meta), extraction.NO_CONTAINER)
    assert (facts.kind, facts.author) == ("linear", "ada example")


# ---- what one item's extractors assert ----


def test_references_and_mentions_become_links_from_the_item() -> None:
    p = _profile(TICKET, TEAM, BARE, container=CONTAINER)
    text = "See ENG-12 and #45, ping @infra today"
    c = _run(_input(p, text, title="ENG-7 crash"))
    assert _ends(c) == [
        ("references", "https://tracker.example.com/ENG/7", "extractor:tickets/ticket_refs@1"),
        ("references", "https://tracker.example.com/ENG/12", "extractor:tickets/ticket_refs@1"),
        ("mentions", "entity:team/infra", "extractor:tickets/team_mentions@1"),
        ("fixes", "https://tracker.example.com/OPS/45", "extractor:tickets/bare_refs@1"),
    ]
    assert {a.from_address for a in c.links} == {OWNER}
    assert {a.authority for a in c.links} == {Authority.LEAD}
    assert c.extractors["deployment/ticket_refs@1"].stored_form() == {
        "matched": 2,
        "linked": 2,
        "dropped": {},
        "read_in_part": 0,
    }


def test_a_trust_entry_naming_the_extractor_makes_its_links_strong() -> None:
    p = _profile(TICKET, TEAM, trust=[{"id": "own", "rule": "ticket_refs"}])
    c = _run(_input(p, "ENG-12 for @infra"))
    by = {a.to_address: (a.authority, a.authority_rule) for a in c.links}
    assert by["https://tracker.example.com/ENG/12"] == (Authority.STRONG, "own")
    assert by["entity:team/infra"][0] == Authority.LEAD


def test_a_contact_never_becomes_an_address_and_is_counted() -> None:
    p = _profile(TEAM)
    c = _run(_input(p, "ping @ada@example.com and @infra"), notes=5)
    assert _ends(c) == [("mentions", "entity:team/infra", "extractor:tickets/team_mentions@1")]
    assert c.counts["contact_dropped"] == 1
    assert c.counts["deployment/team_mentions@1:contact_dropped"] == 1
    assert c.extractors["deployment/team_mentions@1"].dropped == {"contact_dropped": 1}
    dropped = next(n for n in c.notes if n.outcome == "contact_dropped")
    assert dropped.address == "" and "example.com" not in "".join(n.address for n in c.notes)


def test_a_link_address_holding_a_contact_is_dropped() -> None:
    rule = {
        **TICKET,
        "id": "invites",
        "pattern": r"invite:(?P<who>[a-z@.]+)",
        "address": {"template": "https://cal.example.com/?attendee={who}", "context": "none"},
    }
    c = _run(_input(_profile(rule), "invite:ada@example.com"))
    assert c.links == () and c.counts["contact_dropped"] == 1


def test_a_bare_reference_past_the_containers_range_is_dropped() -> None:
    p = _profile(BARE, container=CONTAINER)
    prefix = "https://tracker.example.com/OPS/"
    c = _run(_input(p, "#45 and #9999", known={prefix: 50}))
    assert _ends(c) == [
        ("fixes", "https://tracker.example.com/OPS/45", "extractor:tickets/bare_refs@1")
    ]
    assert c.counts["out_of_range"] == 1 and c.matches_dropped == 1
    unplaced = _run(_input(p, "#45", owner="kb://notes/a.md"))
    assert unplaced.links == () and unplaced.counts["unknown_container"] == 1


def test_the_match_limit_is_shared_and_keeps_the_earlier_extractors_matches() -> None:
    p = _profile(TICKET, TEAM)
    c = _run(_input(p, "ENG-1 ENG-2 @infra"), limit=2)
    assert [a.to_address for a in c.links] == [
        "https://tracker.example.com/ENG/1",
        "https://tracker.example.com/ENG/2",
    ]
    assert c.extractors["deployment/team_mentions@1"].dropped["capped"] == 1
    assert c.matches_dropped == 1


CODES: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,4})\b",
    "address": {"template": "https://errors.example.com/{code}", "context": "none"},
    "output": [{"type": "key", "kind": "error_code", "capture": "code"}],
}


def test_an_extractor_of_keys_alone_takes_none_of_the_derives_limit() -> None:
    """Its matches are the write path's: the derive runs it not at all, so an extractor
    after it keeps the item's whole limit, and `key_matches` shares the limit among the
    extractors with a key output alone, counting a match past it."""
    inp = _input(_profile(CODES, TICKET), "error 1 error 2 error 3 ENG-1 ENG-2")
    c = _run(inp, limit=2)
    assert [a.to_address for a in c.links] == [
        "https://tracker.example.com/ENG/1",
        "https://tracker.example.com/ENG/2",
    ]
    assert c.matches_dropped == 0 and "deployment/error_codes@1" not in c.extractors
    facts = extraction.item_facts(inp, extraction.NO_CONTAINER)
    keys, dropped = extraction.key_matches(facts, inp.extractors, limit=2)
    assert [(k.kind, k.value) for k in keys] == [("error_code", "1"), ("error_code", "2")]
    assert dropped == {extraction.KEY_CAPPED: 1}


def test_a_key_scan_stopped_short_is_counted_once_per_extractor() -> None:
    """A defect: key matches past the scan budget or the reads dropped with no count."""
    other = {**CODES, "id": "late_codes"}
    many = "error 1 " * (reference_rules.SCAN_FLOOR + 10)
    inp = _input(_profile(CODES, other), many)
    facts = extraction.item_facts(inp, extraction.NO_CONTAINER)
    keys, dropped = extraction.key_matches(facts, inp.extractors, limit=10)
    assert [k.value for k in keys] == ["1"]
    assert dropped == {extraction.KEY_READ_IN_PART: 2}


def test_a_deployments_key_rules_read_at_most_their_characters_of_the_body() -> None:
    """A key output's scan is bounded as the derive's is: a deployment's rule reads
    DEPLOYMENT_SCAN_CHARS of the body and is counted read in part past them, while a rule
    Loom ships reads the body whole. A defect: a deployment's rule scans a long body
    whole on the write path."""
    text = "x " * extraction.DEPLOYMENT_SCAN_CHARS + "error 62"
    inp = _input(_profile(CODES), text)
    facts = extraction.item_facts(inp, extraction.NO_CONTAINER)
    keys, dropped = extraction.key_matches(facts, inp.extractors, limit=10)
    assert keys == [] and dropped == {extraction.KEY_READ_IN_PART: 1}
    (own,) = inp.extractors
    shipped = CompiledExtractor(replace(own.spec, origin="default"), own.compiled)
    keys, dropped = extraction.key_matches(facts, [shipped], limit=10)
    assert [k.value for k in keys] == ["62"] and dropped == {}


def _keys_of(text: str, hidden: list[tuple[int, int]], *, limit: int = 10) -> Any:
    inp = _input(_profile(CODES), text)
    facts = extraction.item_facts(inp, extraction.NO_CONTAINER)
    return extraction.key_matches(facts, inp.extractors, limit=limit, hidden=hidden)


def test_a_value_hidden_first_keys_where_it_shows() -> None:
    """A match in a hidden passage is counted before the dedupe, so the same value later
    in visible text is the match that gives the key; a defect: the hidden occurrence
    wins the dedupe and the value gives no key at all."""
    text = "A held note: error 62. The deploy failed with error 62."
    keys, dropped = _keys_of(text, [(0, 22)])
    assert [(k.value, k.start) for k in keys] == [("62", text.rindex("error 62"))]
    assert dropped == {extraction.KEY_HIDDEN: 1}


def test_a_hidden_match_takes_none_of_the_limit() -> None:
    text = "error 1 error 2 error 3"
    keys, dropped = _keys_of(text, [(0, 15)], limit=1)
    assert [k.value for k in keys] == ["3"]
    assert dropped == {extraction.KEY_HIDDEN: 2}


def test_a_match_overlapping_a_passage_or_nested_ones_gives_no_key() -> None:
    """Nested and overlapping passages count as their union; a match that only touches
    one keeps its key."""
    text = "error 7 then error 8 and error 9"
    keys, dropped = _keys_of(text, [(0, 25), (5, 8), (16, 30)])
    assert keys == [] and dropped == {extraction.KEY_HIDDEN: 3}
    keys, _ = _keys_of(text, [(0, 7)])
    assert [k.value for k in keys] == ["8", "9"]
    keys, dropped = _keys_of(text, [(7, 13)])
    assert [k.value for k in keys] == ["7", "8", "9"] and dropped == {}


def test_an_extractor_for_other_kinds_or_authors_does_not_run() -> None:
    kinds = {**TICKET, "applies_to": {"kinds": ["gdrive"]}}
    authors = {**TEAM, "applies_to": {"authors": ["Bob Example"]}}
    p = _profile(kinds, authors)
    meta = {"source_kind": "linear", source_fields.AUTHOR_KEY: "Ada Example"}
    assert _run(_input(p, "ENG-1 @infra", **meta)).links == ()
    meta[source_fields.AUTHOR_KEY] = "bob example"
    assert _ends(_run(_input(p, "ENG-1 @infra", **meta))) == [
        ("mentions", "entity:team/infra", "extractor:tickets/team_mentions@1")
    ]


def test_an_item_with_no_source_key_asserts_nothing_and_counts_why() -> None:
    c = _run(_input(_profile(TICKET), "ENG-1", source=""))
    assert c.links == () and c.counts["asserter_invalid"] == 1


def test_a_preview_keeps_the_first_matches_in_text_order_per_extractor_with_context() -> None:
    p = _profile(TICKET, BARE, container=CONTAINER)
    prefix = "https://tracker.example.com/OPS/"
    c = _run(_input(p, "See #9999 and ENG-12 then #45", known={prefix: 50}), notes=2)
    assert [(n.extractor, n.text, n.outcome) for n in c.notes] == [
        ("deployment/ticket_refs@1", "ENG-12", "accepted"),
        ("deployment/bare_refs@1", "#9999", "out_of_range"),
    ]
    first = c.notes[0]
    assert (first.field, first.span, first.before, first.after) == (
        "body",
        (14, 20),
        "See #9999 and ",
        " then #45",
    )
    assert first.address == "https://tracker.example.com/ENG/12"
    assert _run(_input(p, "ENG-12")).notes == ()


def test_a_previews_notes_show_the_title_first_when_the_body_is_read_first() -> None:
    """The body's links are strong, so it is scanned first; its notes still follow the
    title's."""
    p = _profile(TICKET, trust=[{"id": "body", "rule": "ticket_refs", "field": "body"}])
    c = _run(_input(p, "Blocked by ENG-2 and ENG-3", title="ENG-1: retry"), notes=10)
    assert [(n.field, n.text) for n in c.notes] == [
        ("title", "ENG-1"),
        ("body", "ENG-2"),
        ("body", "ENG-3"),
    ]


@pytest.mark.parametrize(
    ("kind", "value", "want"),
    [
        ("team", "infra", ("entity:team/infra", "")),
        ("team", "ada@example.com", (None, "contact_dropped")),
        ("team", "/leading", (None, "address_invalid")),
    ],
)
def test_a_mention_names_an_entity_or_why_it_names_none(
    kind: str, value: str, want: tuple[str | None, str]
) -> None:
    assert extraction.mention_address(kind, value) == want


def test_a_person_end_is_dropped_while_person_edges_are_off() -> None:
    people = {**TEAM, "output": [{"type": "mention", "entity_kind": "person", "capture": "team"}]}
    off = _run(_input(_profile(people), "ping @infra"))
    assert off.links == () and off.counts["person_edges_off"] == 1
    on = _run(_input(_profile(people, person_edges=True), "ping @infra"))
    assert [a.to_address for a in on.links] == ["entity:person/infra"]


def test_a_scan_stopped_at_the_item_budget_holds_its_extractors_links() -> None:
    """Past the scan budget the references are unknown, not absent: each extractor whose
    scan stopped is held, so the write keeps the links it holds."""
    text = "ENG-1 " * (reference_rules.SCAN_FLOOR + 10) + "@infra"
    c = _run(_input(_profile(TICKET, TEAM), text), limit=10)
    assert c.held == {"extractor:tickets/ticket_refs@1", "extractor:tickets/team_mentions@1"}
    assert c.counts[extraction.READ_IN_PART] == 2
    # counted per extractor too, so a list and a preview name the rules a stop cut, and
    # apart from the drops, since it counts items
    assert c.counts[f"deployment/ticket_refs@1:{extraction.READ_IN_PART}"] == 1
    team = c.extractors["deployment/team_mentions@1"]
    assert team.read_in_part == 1 and extraction.READ_IN_PART not in team.dropped
    assert _run(_input(_profile(TICKET), "ENG-1 ENG-2")).held == frozenset()


def test_a_reference_in_the_title_and_the_body_is_one_link_at_the_better_authority() -> None:
    """The body's trusted match is strong: the title's lead of the same reference neither
    wins nor counts again."""
    p = _profile(TICKET, trust=[{"id": "body", "rule": "ticket_refs", "field": "body"}])
    c = _run(_input(p, "Blocked by ENG-12", title="ENG-12: retry loop"))
    (link,) = c.links
    assert (link.to_address, link.authority, link.authority_rule) == (
        "https://tracker.example.com/ENG/12",
        Authority.STRONG,
        "body",
    )
    assert c.extractors["deployment/ticket_refs@1"].stored_form() == {
        "matched": 1,
        "linked": 1,
        "dropped": {},
        "read_in_part": 0,
    }
    # Two matches of one extractor naming one end assert it once.
    twice = _run(_input(_profile(TICKET), "ENG-12, then ENG-12 again, and OPS-1"))
    assert [a.to_address for a in twice.links] == [
        "https://tracker.example.com/ENG/12",
        "https://tracker.example.com/OPS/1",
    ]


def test_trust_by_field_and_author_makes_only_those_links_strong() -> None:
    p = _profile(
        TICKET, trust=[{"id": "t1", "rule": "ticket_refs", "field": "body", "author": "alice"}]
    )
    alice = _run(_input(p, "Closes ENG-12", **{source_fields.AUTHOR_KEY: "Alice"}))
    assert [(a.authority, a.authority_rule) for a in alice.links] == [(Authority.STRONG, "t1")]
    bob = _run(_input(p, "Closes ENG-12", **{source_fields.AUTHOR_KEY: "bob"}))
    assert [(a.authority, a.authority_rule) for a in bob.links] == [(Authority.LEAD, "")]
    title = _run(_input(p, "", title="ENG-12", **{source_fields.AUTHOR_KEY: "alice"}))
    assert [(a.authority, a.authority_rule) for a in title.links] == [(Authority.LEAD, "")]


def test_a_container_trust_entry_makes_extracted_and_declared_links_strong_alike() -> None:
    """One entry names the owning item's container for every origin of its links."""
    p = _profile(
        TICKET,
        links=[{"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}],
        trust=[{"id": "t2", "container": "https://tracker.example.com/OPS/"}],
    )
    inp = _input(p, "See ENG-12", fixed_by="https://tracker.example.com/OPS/7")
    extracted, declared = _run(inp).links, declared_links.declared(inp).links
    assert [(a.authority, a.authority_rule) for a in extracted] == [(Authority.STRONG, "t2")]
    assert [(a.authority, a.authority_rule) for a in declared] == [(Authority.STRONG, "t2")]
    elsewhere = _input(p, "See ENG-12", owner="https://tracker.example.com/ENG/3")
    assert {a.authority for a in _run(elsewhere).links} == {Authority.LEAD}


def test_key_output_is_skipped() -> None:
    """A later build's key output, stored past this build's check, asserts nothing and
    fails nothing: the mention beside it is written."""
    rule = ReferenceRule.model_validate(
        {
            "id": "error_codes",
            "pattern": r"error (?P<code>[0-9]+)",
            "address": {"template": "https://errors.example.com/{code}", "context": "none"},
            "output": [
                {"type": "mention", "entity_kind": "error_code", "capture": "code"},
                {"type": "key", "kind": "error_code", "capture": "code"},
            ],
        }
    )
    spec = ExtractorSpec("deployment", rule)
    ce = CompiledExtractor(spec, reference_rules.compiled_json(spec.rule_json, frozenset()))
    p = SourceProfile.model_construct(extractors=[rule])
    inp = DeriveInput(
        item=ItemRef("acme", "eng", OWNER, 1, "tickets"),
        owner_address=OWNER,
        title="",
        text="failed with error 62",
        tags=(),
        metadata={},
        profile=StoredProfile(p),
        writer_is_sync=True,
        extractors=(ce,),
    )
    c = _run(inp)
    assert _ends(c) == [("mentions", "entity:error_code/62", "extractor:tickets/error_codes@1")]
    assert c.extractors["deployment/error_codes@1"].linked == 1


def test_a_deployments_rules_read_each_item_within_their_bound() -> None:
    """Past DEPLOYMENT_SCAN_CHARS a deployment's rule reads nothing more, counted and
    held: the reference past the cut is unknown. Loom's own rule reads the item whole."""
    filler = "plain words " * (extraction.DEPLOYMENT_SCAN_CHARS // 12 + 10)
    text = f"ENG-1 {filler} ENG-2 https://github.com/o/r/issues/9"
    url = {"default": "url_references"}
    c = _run(_input(_profile(TICKET, url), text))
    assert [a.to_address for a in c.links] == [
        "https://tracker.example.com/ENG/1",
        "github://o/r/issues/9",
    ]
    assert c.held == {"extractor:tickets/ticket_refs@1"}
    assert c.counts[extraction.READ_IN_PART] == 1
    # The rules share the bound: the second reads only what the first left.
    shared = _run(_input(_profile(TICKET, {**TICKET, "id": "again"}), f"{filler} ENG-1"))
    assert shared.links == () and len(shared.held) == 2


def test_a_deployments_rule_reads_a_long_items_first_references_with_their_windows() -> None:
    """The reads are paid in text order, the text up to each candidate and then its
    windows, so the references early in a long item are read whole and excluded as the
    rule says; the scan stops where the reads run out, held."""
    negated = {**TICKET, "exclusions": {"negative_patterns": ["wontfix"]}}
    filler = "plain words " * (20_000 // 12)
    text = f"Blocked by ENG-1\nENG-2 is wontfix\n{filler}ENG-3"
    c = _run(_input(_profile(negated), text))
    assert [a.to_address for a in c.links] == ["https://tracker.example.com/ENG/1"]
    assert c.counts["excluded_pattern"] == 1
    count = c.extractors["deployment/ticket_refs@1"]
    assert c.held == {"extractor:tickets/ticket_refs@1"}
    assert count.dropped == {"excluded_pattern": 1} and count.read_in_part == 1


def test_a_deployments_rules_scan_nothing_more_once_a_scan_stops_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment's rule whose scan stops at the reads scans no later section, and the
    rules after it, left the reads it did not reach, scan one at most: a body of many
    sections costs scans up to the reads, not one a section and rule."""
    filler = "words " * 10
    body = "".join(f"## Notes\nENG-{n} {filler}\n" for n in range(1, 2_001))
    scans: list[str] = []
    match = reference_rules.match

    def counting(c: Any, *args: Any, **kw: Any) -> Any:
        scans.append(c.rule.id)
        return match(c, *args, **kw)

    monkeypatch.setattr(reference_rules, "match", counting)
    rules = [
        {**TICKET, "id": f"rule_{i}", "applies_to": {"sections": ["Notes"]}} for i in (0, 1, 2)
    ]
    c = _run(_input(_profile(*rules), body))
    # each section holds the filler at least, and the scan that stops is the last
    assert 0 < scans.count("rule_0") <= extraction.DEPLOYMENT_SCAN_CHARS // len(filler) + 1
    assert scans.count("rule_1") <= 1 and scans.count("rule_2") <= 1
    assert [c.extractors[f"deployment/rule_{i}@1"].read_in_part for i in (0, 1, 2)] == [1, 1, 1]
    assert len(c.held) == 3


def test_a_deployments_rule_pays_for_its_exclusion_windows_from_the_same_bound() -> None:
    """Each candidate's negative-pattern window is read too: many candidates in a short
    text stop the scan before the scan budget does."""
    negated = {**TICKET, "exclusions": {"negative_patterns": ["wontfix"]}}
    text = " ".join(f"ENG-{n}" for n in range(1, 900))
    assert len(text) < extraction.DEPLOYMENT_SCAN_CHARS
    c = _run(_input(_profile(negated), text))
    assert c.held == {"extractor:tickets/ticket_refs@1"}
    assert 0 < len(c.links) < 899


def test_an_extractor_this_build_does_not_run_holds_every_version_of_its_links() -> None:
    p = _profile(TICKET)
    inp = _input(p, "ENG-1")
    facts = extraction.item_facts(inp, extraction.NO_CONTAINER)
    c = extraction.contribute(
        inp, facts, inp.extractors, p.trust, limit=500, unloaded=("shipped_later", "later")
    )
    assert c.held == {"extractor:tickets/shipped_later@", "extractor:tickets/later@"}
    assert [a.asserter for a in c.links] == ["extractor:tickets/ticket_refs@1"]


# ---- what an audit shows of a link ----


def test_asserted_spans_name_each_link_at_its_first_match() -> None:
    """Fails when an audit's span is taken from a later match, from the other field, or
    from an output that asserts no link."""
    p = _profile(TICKET, TEAM)
    ticket, team = _compiled(p)
    inp = _input(p, "See OPS-7, then OPS-9 and OPS-7 again; ask @infra now", title="OPS-9 fails")
    facts = extraction.item_facts(inp, extraction.NO_CONTAINER)

    spans = extraction.asserted_spans(facts, ticket, limit=500)
    assert spans == {
        ("references", "https://tracker.example.com/OPS/9"): ("title", 0, 5),
        ("references", "https://tracker.example.com/OPS/7"): ("body", 4, 9),
    }
    assert {to for (_, to) in extraction.asserted_spans(facts, team, limit=500)} == {
        "entity:team/infra"
    }
    # The same ends as the derive asserts, under this extractor alone.
    derived = {(r, to) for r, to, a in _ends(_run(inp)) if a.endswith("/ticket_refs@1")}
    assert derived == set(spans)


def _specs(*entries: dict[str, Any]) -> tuple[ExtractorSpec, ...]:
    """The extractors a profile of `entries` runs."""
    return extraction.effective(_profile(*entries).extractors, reference_rules.default_rules())


# The shipped URL rule held inline with another pattern, at the shipped version.
INLINE_URL: dict[str, Any] = {
    **reference_rules.default_rule("url_references").model_dump(mode="json"),
    "pattern": r"https?://example\.com/(?P<owner>\w+)/(?P<repo>\w+)/issues/(?P<number>\d+)",
}


def test_a_version_given_to_another_rule_is_found() -> None:
    """Fails when a changed rule keeps its version unnoticed, when a shipped rule takes an
    inline rule's id and version, or when an inline rule comes back at an audited version;
    a rule run as it was, a new version and a shipped rule brought back pass."""
    narrowed = {**TICKET, "pattern": r"\b(?P<project>OPS)-(?P<number>[0-9]{1,6})\b"}
    before = _specs(TICKET)
    assert extraction.reused_version(before, _specs(TICKET), set()) is None
    assert extraction.reused_version(before, _specs({**narrowed, "version": 2}), set()) is None
    assert extraction.reused_version(before, _specs(narrowed), set()) == _specs(narrowed)[0]
    default = _specs({"default": "url_references"})
    assert extraction.reused_version(_specs(INLINE_URL), default, set()) == default[0]
    audited = {("ticket_refs", 1), ("url_references", 1)}
    assert extraction.reused_version((), _specs(narrowed), audited) == _specs(narrowed)[0]
    # The rows at a shipped rule's id and version are its own: an inline version's go
    # with the apply that stops running it (`stopped_inline`).
    assert extraction.reused_version((), default, audited) is None


def test_an_inline_version_run_at_neither_origin_is_stopped() -> None:
    """Fails when an inline version the change stops running keeps its audit rows, or
    when a version run on, at either origin, or a shipped rule dropped loses them."""
    before = _specs(TICKET, INLINE_URL)
    assert extraction.stopped_inline(before, before) == []
    assert extraction.stopped_inline(before, _specs({**TICKET, "version": 2})) == [
        ("ticket_refs", 1),
        ("url_references", INLINE_URL["version"]),
    ]
    assert extraction.stopped_inline(before, _specs(TICKET, {"default": "url_references"})) == []
    assert extraction.stopped_inline(_specs({"default": "url_references"}), ()) == []
