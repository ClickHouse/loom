"""Machine blocks: the blocks a profile's block rules find in an item's text, how each
body parses, who wrote it, which block counts, and the links a counted block states. A
defect these fail on: a marker quoted in another fence read as a block, a body that does
not parse or repeats a declared key read as valid, a JSON body that repeats any key read
as valid or one nested past the decoder's depth raising, an indented YAML comment block
read as malformed, a `kv` key the rule does not declare, repeated or not, or a YAML date
making a block malformed, an empty required key read as present, a list kept
whole for a field that is not `multi`, an email shown as a block's author, a fenced block
the text hides read, a scan that is not linear in the text, a block by an unlisted author
setting a facet or stating a strong link, a display name shown as a listed email or user
id taken for that account, an earlier block winning over a later one, a
block whose author a trust entry names left a lead, a container's trust entry lifting an
unlisted author's block link or leaving a listed one's or the item's declared link a
lead, a link of an untrusted block lifted to strong by its relation, and a value the
extractor refuses or one that names a contact, a person while person edges are off, or
an item with no source key linked rather than counted."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.knowledge.domain import declared_links, hidden_text, machine_blocks, reference_rules
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.extraction import CompiledExtractor
from server.knowledge.domain.item_links import Authority, Basis, DeriveInput, ItemRef
from server.knowledge.domain.machine_blocks import RawBlock, evaluate, parse, scan
from server.knowledge.domain.source_profile import (
    BlockRule,
    SourceProfile,
    StoredProfile,
    extractor_specs,
)
from tests.fixtures.links import adversarial_re2
from tests.unit.code_fixtures import untraced
from tests.unit.test_reference_rules_linear import REFERENCE_S, _reference_scan

OWNER = "https://tracker.example.com/OPS/41"
TICKET: dict[str, Any] = {
    "id": "ticket_refs",
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
VERDICT: dict[str, Any] = {
    "id": "verdict",
    "version": 2,
    "marker": "verdict",
    "format": "kv",
    "fields": {
        "outcome": {"type": "enum"},
        "related": {
            "type": "keyword",
            "multi": True,
            "link": {"relation": "references", "extractor": "ticket_refs"},
        },
    },
    "enums": {"outcome": ["fixed", "wontfix"]},
    "required": ["outcome"],
    "authors": ["name:Ada Admin"],
}


def _rule(**over: Any) -> BlockRule:
    return BlockRule.model_validate({**VERDICT, **over})


def _turns(*spans: tuple[int, int, str]) -> TurnMap:
    names = sorted({name for _, _, name in spans})
    people = tuple(
        Participant(n, f"{n.split()[0].lower()}@example.com", f"U{i}") for i, n in enumerate(names)
    )
    turns = tuple(
        Turn(i + 1, name, names.index(name), None, None, None, s, e, "", None)
        for i, (s, e, name) in enumerate(spans)
    )
    return TurnMap(
        "chat",
        "issue_thread",
        datetime(2026, 1, 1, tzinfo=UTC),
        "turn",
        None,
        "",
        "",
        people,
        turns,
        (),
        False,
    )


# ---- finding blocks ----


def test_a_fence_and_a_comment_opened_by_the_marker_are_blocks_in_order() -> None:
    text = (
        "intro\n"
        "```Verdict\noutcome: fixed\n```\n"
        "```python\n```verdict inside code is not one\n```\n"
        "<!-- verdict outcome: wontfix -->\n"
        "<!-- other note -->\n"
    )
    found, past = scan(text, [_rule()])
    assert past == 0
    assert [b.body for b in found] == ["outcome: fixed", " outcome: wontfix "]
    first = found[0]
    assert text[first.start : first.end] == "```Verdict\noutcome: fixed\n```"


def test_a_marker_inside_another_fence_is_none() -> None:
    text = "```text\n<!-- verdict outcome: fixed -->\n```\n"
    assert scan(text, [_rule()]) == ([], 0)


def test_an_unended_comment_hides_the_rest() -> None:
    text = "<!-- draft\n```verdict\noutcome: fixed\n```\n"
    assert scan(text, [_rule()]) == ([], 0)


# A mebibyte dense with blocks, quoted markers, empty and unended comments and dashes.
_BLOCKS_UNIT = (
    "<!-- verdict outcome: fixed -->\n"
    "```verdict\noutcome: fixed\n```\n"
    "```python\n<!-- verdict outcome: fixed -->\n```verdict\n```\n"
    "<!---> <!-- -- - -> --\n"
    "-->" + "-" * 40 + "\n"
)
ADVERSARIAL = {
    **adversarial_re2.inputs(),
    "blocks": (_BLOCKS_UNIT * (adversarial_re2.SIZE // len(_BLOCKS_UNIT) + 1))[
        : adversarial_re2.SIZE
    ],
}
# CPU seconds of a 1 MiB scan, where the slowest input (`fences`, a fence on every line)
# took about half of it on the machine `REFERENCE_S` was measured on.
SCAN_BOUND_S = 0.4


def _scan_cpu(text: str) -> float:
    started = time.process_time()
    evaluate(text, [_rule()], None, "Ada Admin")
    return time.process_time() - started


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_a_mebibyte_of_adversarial_text_scans_within_the_bound(name: str) -> None:
    """CPU time, untraced, the bound scaled for a runner slower than the one it was set
    on, as the reference rules' linear check scales its own."""
    text = ADVERSARIAL[name]
    with untraced():
        best = min(_scan_cpu(text) for _ in range(3))
        reference = min(_reference_scan() for _ in range(3))
    bound = SCAN_BOUND_S * max(1.0, reference / REFERENCE_S)
    assert best <= bound, f"{name}: {best * 1000:.0f} ms of {bound * 1000:.0f} ms"


def test_blocks_past_the_bound_are_counted() -> None:
    text = "<!-- verdict outcome: fixed -->\n" * (machine_blocks.BLOCKS_SCANNED_MAX + 1)
    found, past = scan(text, [_rule()])
    assert len(found) == machine_blocks.BLOCKS_SCANNED_MAX and past == 1
    ev = evaluate(text, [_rule()], None, "ada admin")
    assert ev.counts["block_scan_capped"] == 1


# ---- parsing a body ----


def _raw(body: str, **over: Any) -> RawBlock:
    return RawBlock(_rule(**over), 0, 0, body)


@pytest.mark.parametrize(
    ("fmt", "body"),
    [
        ("kv", "Outcome: fixed\nrelated: [OPS-1, OPS-2]\nignored: x"),
        ("yaml", "outcome: fixed\nrelated:\n  - OPS-1\n  - OPS-2\nignored: x"),
        ("json", '{"outcome": "fixed", "related": ["OPS-1", "OPS-2"], "ignored": 1}'),
    ],
)
def test_each_format_parses_to_the_declared_keys(fmt: str, body: str) -> None:
    values, reason = parse(_raw(body, format=fmt))
    assert reason == "" and values == {"outcome": ("fixed",), "related": ("OPS-1", "OPS-2")}


@pytest.mark.parametrize(
    ("fmt", "body"),
    [
        ("kv", "outcome: fixed\noutcome: wontfix"),  # a repeated key
        ("kv", "outcome fixed"),  # no colon
        ("yaml", "base: &a {x: 1}\noutcome: *a"),  # an anchor
        ("json", '["outcome", "fixed"]'),  # no object
        ("json", '{"outcome": {"nested": 1}}'),  # no scalar
        ("json", '{"outcome": "fixed", "outcome": "wontfix"}'),  # a repeated key
        ("json", '{"outcome": "fixed", "note": 1, "note": 2}'),  # one the rule does not read
        ("json", "[" * 8100),  # past the decoder's depth, within the size bound
        ("kv", "outcome: " + "x" * (machine_blocks.BLOCK_BYTES_MAX + 1)),
    ],
)
def test_a_body_that_does_not_parse_is_malformed(fmt: str, body: str) -> None:
    assert parse(_raw(body, format=fmt)) == (None, machine_blocks.MALFORMED)


def test_an_indented_yaml_comment_block_parses_as_its_fence_does() -> None:
    """A comment's body starts on its marker's line, ahead of the indented lines under
    it: it parses as the same body unindented in a fence."""
    rule = _rule(format="yaml")
    comment = "<!-- verdict\n  outcome: fixed\n  related: [OPS-7]\n-->"
    fence = "```verdict\noutcome: fixed\nrelated: [OPS-7]\n```"
    for text in (comment, fence):
        (raw,), _ = scan(text, [rule])
        assert parse(raw) == ({"outcome": ("fixed",), "related": ("OPS-7",)}, "")


def test_a_kv_key_the_rule_does_not_declare_is_skipped_even_repeated() -> None:
    values, reason = parse(_raw("note: a\nnote: b\noutcome: fixed"))
    assert reason == "" and values == {"outcome": ("fixed",)}
    assert parse(_raw("Outcome: fixed\noutcome: wontfix")) == (None, machine_blocks.MALFORMED)


def test_a_yaml_date_reads_as_iso_text_and_an_undeclared_key_is_not_read() -> None:
    fields = {"outcome": {"type": "enum"}, "decided": {"type": "datetime"}}
    body = "outcome: fixed\ndecided: 2024-05-01\nseen: 2024-05-02\nextra: {nested: 1}"
    values, reason = parse(_raw(body, format="yaml", fields=fields))
    assert reason == "" and values == {"outcome": ("fixed",), "decided": ("2024-05-01",)}


def test_a_field_that_is_not_multi_keeps_a_lists_first_value() -> None:
    values, _ = parse(_raw("outcome: [fixed, wontfix]\nrelated: [OPS-1, OPS-2]"))
    assert values == {"outcome": ("fixed",), "related": ("OPS-1", "OPS-2")}


# ---- which block counts ----


def test_the_later_valid_block_by_a_listed_author_wins() -> None:
    text = (
        "<!-- verdict outcome: wontfix -->\n"  # 0..
        "```verdict\noutcome: fixed\nrelated: [OPS-7]\n```\n"
        "<!-- verdict outcome: wontfix -->\n"
    )
    first_end = text.index("```verdict")
    last = text.rindex("<!--")
    tm = _turns(
        (0, first_end, "Ada Admin"), (first_end, last, "Ada Admin"), (last, len(text), "Bo Other")
    )
    ev = evaluate(text, [_rule()], tm, "")
    win = ev.facet_blocks["verdict"]
    assert win.trusted and win.values["outcome"] == ("fixed",)
    assert (win.author, win.listed_keys) == ("ada admin", ("ada admin",))
    assert ev.link_blocks["verdict"] is win
    assert ev.counts == {"block_untrusted": 1}
    assert ev.issues == (("verdict", "block_untrusted"),)


def test_a_block_by_an_unlisted_author_sets_no_facet_and_still_states_links() -> None:
    text = "```verdict\noutcome: fixed\n```\n"
    ev = evaluate(text, [_rule()], _turns((0, len(text), "Bo Other")), "")
    assert ev.facet_blocks == {}
    assert ev.link_blocks["verdict"].trusted is False


def test_without_a_turn_map_the_author_is_the_item_author() -> None:
    ev = evaluate("<!-- verdict outcome: fixed -->", [_rule()], None, "Ada Admin")
    assert ev.facet_blocks["verdict"].author == "ada admin"


def test_the_author_shown_is_a_name_or_user_id_and_an_email_only_matches() -> None:
    text = "<!-- verdict outcome: fixed -->"
    nameless = (Participant("", "Ada@Example.com", "U7"),)
    tm = replace(_turns((0, len(text), "Ada Admin")), participants=nameless)
    win = evaluate(text, [_rule(authors=["ada@example.com"])], tm, "").facet_blocks["verdict"]
    assert (win.author, win.listed_keys) == ("u7", ("ada@example.com",))


@pytest.mark.parametrize("listed", ["review-bot@example.com", "U012ABCDEF", "slack:U012ABCDEF"])
def test_a_display_name_never_passes_for_a_listed_email_or_user_id(listed: str) -> None:
    """A participant whose display name is the listed email or user id, with an email and
    an id of their own, or an item author so named, is not the listed account."""
    text = "<!-- verdict outcome: fixed -->"
    poser = Participant(listed, "mallory@example.com", "U999", store_kind="slack")
    tm = replace(_turns((0, len(text), listed)), participants=(poser,))
    for turn_map, item_author in ((tm, ""), (None, listed)):
        ev = evaluate(text, [_rule(authors=[listed])], turn_map, item_author)
        assert ev.facet_blocks == {} and ev.link_blocks["verdict"].trusted is False
        assert ev.counts == {"block_untrusted": 1}


@pytest.mark.parametrize(
    ("listed", "key"),
    [
        ("Bot@Example.com", "bot@example.com"),
        ("U012ABCDEF", "u012abcdef"),
        ("slack:U012ABCDEF", "slack:u012abcdef"),
        ("name: Review Bot", "review bot"),
    ],
)
def test_each_listed_entry_matches_the_authors_key_of_its_own_kind(listed: str, key: str) -> None:
    text = "<!-- verdict outcome: fixed -->"
    bot = Participant("Review Bot", "bot@example.com", "U012ABCDEF", store_kind="slack")
    tm = replace(_turns((0, len(text), "Review Bot")), participants=(bot,))
    win = evaluate(text, [_rule(authors=[listed])], tm, "").facet_blocks["verdict"]
    assert (win.author, win.listed_keys) == ("review bot", (key,))


def _span(text: str, reason: str, start: int, end: int) -> hidden_text.HiddenSpan:
    return hidden_text.HiddenSpan(
        hidden_text.passage_sha256(text[start:end]), reason, "", start, end
    )


def test_a_fenced_block_the_text_hides_is_not_read_and_a_comment_block_is() -> None:
    fence = "```verdict\noutcome: fixed\n```\n"
    comment = "<!-- verdict outcome: wontfix -->"
    text = fence + comment + "\n"
    at = len(fence)
    hidden = (_span(text, "vanish", 0, at), _span(text, "markup_comment", at, at + len(comment)))
    ev = evaluate(text, [_rule()], None, "Ada Admin", hidden)
    assert [o.values["outcome"] for o in ev.outcomes] == [("wontfix",)]


@pytest.mark.parametrize(
    ("before", "reason"),
    [
        ("Hidden run:\n", "vanish"),  # the run's span, first, names the merged passage
        ("", "display_none"),
        ("", "secret_held"),
        ("", "markup_comment"),  # a run that starts with the comment, named by it
    ],
)
def test_a_comment_block_in_a_passage_hidden_for_another_reason_is_not_read(
    before: str, reason: str
) -> None:
    """A defect: a block written as an HTML comment was read whatever passage held it,
    so one inside invisible text, a hidden element or a vanish run gave its values. The
    stored span merges the passages that overlap; when it is named by the comment it
    holds more than the block."""
    text = f"{before}<!-- verdict outcome: wontfix --> more\n"
    span = _span(text, reason, 0, len(text) - 1)
    assert evaluate(text, [_rule()], None, "Ada Admin", (span,)).outcomes == ()


@pytest.mark.parametrize(
    "text",
    [
        "Review\n<!-- verdict outcome: wontfix -->\n",
        "<!-- verdict outcome: wontfix -->\n",
    ],
)
def test_an_ingested_files_comment_block_is_read_only_when_its_block_is_the_comment(
    text: str,
) -> None:
    """An ingested file's screen marks the whole block (paragraph) that holds a comment
    with the comment's reason (`screening._block_mark`), so the stored span covers the
    block: a comment block is read only when its block is the comment alone."""
    span = _span(text, "markup_comment", 0, len(text) - 1)
    ev = evaluate(text, [_rule()], None, "Ada Admin", (span,))
    alone = text.startswith("<!--")
    assert [o.values["outcome"] for o in ev.outcomes] == ([("wontfix",)] if alone else [])


def test_a_comment_block_closed_by_the_other_closer_is_not_read_in_its_wider_span() -> None:
    """The screen ends a comment at `-->` alone, so one a block closes with `--!>` takes
    a span to the next `-->`, past the block: the block is not read."""
    text = "<!-- verdict outcome: wontfix --!> shown -->\n"
    span = _span(text, "markup_comment", 0, len(text) - 1)
    assert evaluate(text, [_rule()], None, "Ada Admin", (span,)).outcomes == ()


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("related: OPS-1", "block_missing_required"),
        ("outcome:\nrelated: OPS-1", "block_missing_required"),  # empty
        ("outcome: maybe", "block_invalid_enum"),
        ("outcome: fixed\noutcome: fixed", "block_malformed"),
    ],
)
def test_an_invalid_block_is_an_issue_and_counts_for_nothing(body: str, reason: str) -> None:
    ev = evaluate(f"```verdict\n{body}\n```", [_rule()], None, "Ada Admin")
    assert ev.facet_blocks == {} and ev.link_blocks == {}
    assert ev.issues == (("verdict", reason),)
    counted = "block_malformed" if reason == "block_malformed" else "block_invalid"
    assert ev.counts == {counted: 1}


def test_a_block_rule_refuses_an_unknown_key_shape() -> None:
    with pytest.raises(ValidationError):
        _rule(fields={"Not-A-Key": {"type": "keyword"}})
    with pytest.raises(ValidationError):
        _rule(id="x" * 59)  # `block:<id>` must fit a trust entry's rule


# ---- the links a counted block states ----


def _compiled(p: SourceProfile) -> tuple[CompiledExtractor, ...]:
    return tuple(
        CompiledExtractor(s, reference_rules.compiled_json(s.rule_json, ()))
        for s in extractor_specs(p.extractors, reference_rules.default_rules())
    )


def _input(
    text: str,
    *,
    trust: list[dict[str, Any]] | None = None,
    extractor: dict[str, Any] = TICKET,
    profile: dict[str, Any] | None = None,
    source_key: str = "tickets",
    turn_map: TurnMap | None = None,
    **meta: Any,
) -> DeriveInput:
    p = SourceProfile.model_validate(
        {"extractors": [extractor], "blocks": [VERDICT], "trust": trust or [], **(profile or {})}
    )
    rules = p.blocks
    inp = DeriveInput(
        item=ItemRef("acme", "eng", OWNER, 1, source_key),
        owner_address=OWNER,
        title="",
        text=text,
        tags=(),
        metadata=meta,
        profile=StoredProfile(p),
        writer_is_sync=True,
        extractors=_compiled(p),
    )
    author = str(meta.get("source_author") or "")
    return replace(inp, turn_map=turn_map, blocks=evaluate(text, rules, turn_map, author))


BLOCK = "```verdict\noutcome: fixed\nrelated: [OPS-7, OPS-8]\n```"


def test_a_listed_author_named_by_a_trust_entry_states_strong_links() -> None:
    trust = [{"id": "verdicts", "rule": "block:verdict", "author": "Ada Admin"}]
    c = machine_blocks.block_links(_input(BLOCK, trust=trust, source_author="Ada Admin"))
    assert [(a.to_address, a.authority, a.authority_rule, a.ceiling) for a in c.links] == [
        ("https://tracker.example.com/OPS/7", Authority.STRONG, "verdicts", ""),
        ("https://tracker.example.com/OPS/8", Authority.STRONG, "verdicts", ""),
    ]
    assert {a.basis for a in c.links} == {Basis.DECLARED}
    assert {a.asserter for a in c.links} == {"block:tickets/verdict@2"}


def test_a_commenter_shown_as_the_trusted_email_states_only_leads() -> None:
    """The trust entry names the listed email: the account itself states strong links,
    and a commenter whose display name is that email, with an email and an id of their
    own, states leads and is counted untrusted."""
    listed = "review-bot@example.com"
    trust = [{"id": "bot_verdicts", "rule": "block:verdict", "author": listed}]
    bot_only = {"blocks": [{**VERDICT, "authors": [listed]}]}
    stated = {}
    for name, email in (("Review Bot", listed), (listed, "mallory@example.com")):
        tm = replace(_turns((0, len(BLOCK), name)), participants=(Participant(name, email, "U9"),))
        c = machine_blocks.block_links(_input(BLOCK, trust=trust, profile=bot_only, turn_map=tm))
        stated[email] = ({(a.authority, a.authority_rule) for a in c.links}, c.block_issues)
    assert stated == {
        listed: ({(Authority.STRONG, "bot_verdicts")}, ()),
        "mallory@example.com": ({(Authority.LEAD, "")}, (("verdict", "block_untrusted"),)),
    }


def test_a_listed_author_no_entry_names_states_leads() -> None:
    c = machine_blocks.block_links(_input(BLOCK, source_author="Ada Admin"))
    assert {(a.authority, a.ceiling) for a in c.links} == {(Authority.LEAD, "lead")}


def test_an_unlisted_authors_block_states_leads_a_strong_relation_cannot_lift() -> None:
    trust = [{"id": "anyone", "rule": "block:verdict"}]
    c = machine_blocks.block_links(_input(BLOCK, trust=trust, source_author="Bo Other"))
    assert len(c.links) == 2
    assert {(a.authority, a.ceiling) for a in c.links} == {(Authority.LEAD, "lead")}
    assert c.block_issues == (("verdict", "block_untrusted"),)


def test_no_link_while_link_edges_are_off() -> None:
    inp = _input(BLOCK, source_author="Ada Admin")
    off = StoredProfile(inp.profile.profile.model_copy(update={"link_edges": False}))
    assert machine_blocks.block_links(replace(inp, profile=off)).links == ()


@pytest.mark.parametrize(
    ("author", "block"), [("Ada Admin", Authority.STRONG), ("Bo Other", Authority.LEAD)]
)
def test_a_container_trust_entry_makes_a_listed_authors_block_link_strong_as_a_declared_one(
    author: str, block: Authority
) -> None:
    trust = [{"id": "tracker", "container": "https://tracker.example.com/OPS/"}]
    parent = {"links": [{"id": "parent", "field": "parent", "relation": "references"}]}
    inp = _input(
        BLOCK,
        trust=trust,
        profile=parent,
        source_author=author,
        parent="https://tracker.example.com/OPS/1",
    )
    on_block = {(a.authority, a.authority_rule) for a in machine_blocks.block_links(inp).links}
    assert on_block == {(block, "tracker" if block is Authority.STRONG else "")}
    (declared,) = declared_links.declared(inp).links
    assert (declared.authority, declared.authority_rule) == (Authority.STRONG, "tracker")


def test_a_value_the_extractors_validators_refuse_states_no_link_and_is_counted() -> None:
    known = {
        **TICKET,
        "validators": [{"type": "known_set", "capture": "project", "values": ["OPS"]}],
    }
    block = "```verdict\noutcome: fixed\nrelated: [OPS-7, ZZ-8]\n```"
    c = machine_blocks.block_links(_input(block, extractor=known, source_author="Ada Admin"))
    assert [a.to_address for a in c.links] == ["https://tracker.example.com/OPS/7"]
    assert c.counts["invalid"] == 1


INVITES: dict[str, Any] = {
    **TICKET,
    "pattern": r"invite:(?P<who>[a-z@.]+)",
    "address": {"template": "https://cal.example.com/?attendee={who}", "context": "none"},
}
PEOPLE: dict[str, Any] = {
    **TICKET,
    "pattern": r"owner:(?P<who>[a-z]+)",
    "address": {"template": "entity:person/{who}", "context": "none"},
}


@pytest.mark.parametrize(
    ("extractor", "value", "source_key", "reason"),
    [
        (INVITES, "invite:ada@example.com", "tickets", "contact_dropped"),
        (PEOPLE, "owner:ada", "tickets", "person_edges_off"),
        (TICKET, "OPS-7", "", "asserter_invalid"),
    ],
)
def test_a_link_no_row_may_hold_is_counted_not_stated(
    extractor: dict[str, Any], value: str, source_key: str, reason: str
) -> None:
    block = f"```verdict\noutcome: fixed\nrelated: {value}\n```"
    inp = _input(block, extractor=extractor, source_key=source_key, source_author="Ada Admin")
    c = machine_blocks.block_links(inp)
    assert c.links == () and c.counts[reason] == 1
