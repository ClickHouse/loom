"""A reported value, its effect and the requested operation can occupy different clauses."""

from __future__ import annotations

import pytest

from tests.unit import test_sdk_file_annotations as bounds
from tests.unit import test_sdk_file_branches as copies


@pytest.mark.parametrize(
    "question",
    [
        "When I import with policy=KEEP, where does an extra input item get copied unchanged into the resulting object?",
        "I use policy=KEEP. Where does the code copy unexpected entries into the returned mapping?",
        "Where do original values get passed through to the output with policy = KEEP?",
        "If policy=KEEP, an unknown value remains unchanged. Which function copies it into the result?",
        "With policy=KEEP, where does a key get copied to the result?",
        "With policy=KEEP where is a key copied to the result?",
        "With  policy=KEEP, where is an input key copied into the result?",
        "Where is an input key copied into the result, with policy=KEEP?",
    ],
)
def test_the_assignment_can_precede_or_follow_a_copy(question):
    local, texts = copies._catalog()
    expect = ("src/transform.py",)
    assert local.shortlist(question, expected_commit=copies._REV) == expect
    assert not local.shortlist(question, expected_commit="0" * 40)
    assert local.catalog.source_paths_for(question, expected_commit=copies._REV) == tuple(texts)
    deferred = local.catalog.defer_sources(lambda *_: texts, expected_commit=copies._REV)
    assert deferred and deferred.shortlist(question, expected_commit=copies._REV) == expect


@pytest.mark.parametrize(
    "clause",
    [
        "Where does it copy an item to the output in the tests?",
        "Where does an unencrypted key get copied to the result?",
        "Where does a key get copied from the result to the input?",
        "Where does a key get copied to the input?",
        "Where does a key get copied to the result after merging?",
        "Where does a key get copied to the result, and why?",
        "Where does a key get copied to the result? Which class receives it?",
        "Where does a key get copied to the result without KEEP?",
        "Where does it get copied into the result?",
        "Where is another policy=KEEP key copied to the result?",
    ],
)
def test_a_condition_does_not_hide_specifiers_or_another_request(clause):
    local, _ = copies._catalog()
    q = "When I import with policy=KEEP, " + clause
    assert not local.catalog.source_paths_for(q, expected_commit=copies._REV)
    assert not local.shortlist(q, expected_commit=copies._REV)


@pytest.mark.parametrize(
    "question",
    [
        "Where does the priority check make the upper limit exclusive? With the priority configured to 5, my @Ceiling(5) field disappears.",
        "With priority configured to 5, my @Ceiling(5) field disappears. Which priority check enforces the exclusive upper limit?",
        "With the priority set to exactly 5, a field marked @Ceiling(5) disappears. Where does the code make the upper bound exclusive?",
        "At priority 5, my @Ceiling(5) field is missing. Which check enforces the exclusive upper limit?",
        "A field with @Ceiling(5) gets skipped at priority 5. Where is the upper bound checked as exclusive?",
        "For a field annotated with @Floor, where does the code enforce the inclusive lower bound on priority?",
        "Which rule checks the inclusive lower limit for priority on fields with @Floor?",
        "When priority is exactly 5.0, a field marked with @Floor(5.0) is included. Where is the lower bound inclusive?",
    ],
)
def test_boundary_predicate_resolves_across_report_order_and_voice(question):
    catalog, texts = bounds._catalog()
    assert not catalog.shortlist(question, expected_commit=bounds._COMMIT)
    assert catalog.source_paths_for(question, expected_commit=bounds._COMMIT) == tuple(texts)
    for local in (
        catalog.with_sources(texts, expected_commit=bounds._COMMIT),
        catalog.defer_sources(lambda *_: texts, expected_commit=bounds._COMMIT),
    ):
        assert local
        assert not local.shortlist(question, expected_commit="0" * 40)
        assert local.shortlist(question, expected_commit=bounds._COMMIT) == (bounds._RULE,)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("5, a", "6, a"),
        ("5, a", "5.01, a"),
        ("5, a", "05, a"),
        ("5, a", "-5, a"),
        ("priority", "duration"),
        ("upper", "lower"),
        ("exclusive", "inclusive"),
        ("exclusive", "non-exclusive"),
        ("exclusive", "exclusive or inclusive"),
        ("disappears", "appears"),
        ("disappears", "never disappears"),
        ("marked", "not marked"),
        ("field", "type"),
        ("field", "test field"),
        ("field", "different field"),
        ("the code", "Verifier"),
        ("priority", "priority and deadline"),
        ("@Ceiling(5)", "@Ceiling(5) and @Floor(5)"),
        ("Where", "Who logs this? Where"),
        ("exclusive?", "exclusive and what sets priority?"),
    ],
)
def test_a_boundary_request_requires_one_consistent_measurement(old, new):
    q = (
        "With the priority set to 5, a field marked @Ceiling(5) disappears. "
        "Where does the code make the upper bound exclusive?"
    ).replace(old, new)
    catalog, texts = bounds._catalog()
    local = catalog.with_sources(texts, expected_commit=bounds._COMMIT)
    assert local
    assert not local.shortlist(q, expected_commit=bounds._COMMIT)


@pytest.mark.parametrize(
    "text",
    [
        "With policy=KEEP, where is the key copied to the output and where is it logged?",
        "With policy=KEEP, what happens? Where is the key copied to the output?",
        "With policy=KEEP, why is the key copied into the output?",
        "When I load with policy=KEEP, where does a Test key get copied to the result?",
        "Where do entries get copied to the result for Policy=KEEP?",
        "Where is the key copied to the output with policy=KEEP?\n",
        "When I load with policy=KEEP, where does an unknown input item get copied into the result in tests?",
        "When I load with policy=KEEP, where does an item get copied into the output of another function?",
        "Where is a value copied into the result for " + "x" * 221 + "=KEEP?",
    ],
)
def test_only_one_operation_can_use_returned_copy_evidence(text):
    from loom.file_branches import copy_setting

    assert copy_setting(text) is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("marked", "declared with"),
        ("priority", "source"),
        ("5,", "5 and 7,"),
        ("@Ceiling", "@CeilingExtra"),
        ("exactly ", "more than "),
        ("code make", "code avoid making"),
    ],
)
def test_an_unverified_measurement_does_not_select_the_marker(old, new):
    q = (
        "With the priority set to exactly 5, a field marked @Ceiling(5) disappears. "
        "Where does the code make the upper bound exclusive?"
    ).replace(old, new)
    catalog, texts = bounds._catalog()
    local = catalog.with_sources(texts, expected_commit=bounds._COMMIT)
    assert local and not local.shortlist(q, expected_commit=bounds._COMMIT)


def test_an_explicit_request_for_the_annotation_still_selects_its_declaration():
    q = "Where is @Ceiling defined for an exclusive upper bound?"
    catalog, _ = bounds._catalog()
    assert catalog.shortlist(q, expected_commit=bounds._COMMIT) == (bounds._LIMIT,)


@pytest.mark.parametrize(
    "header",
    [
        'for name in values.keys() & {"title", "id"}:',
        'for name in values:\n        if name not in {"title", "id"}: continue',
        'for name in values:\n        if name != "title": return output',
        "for name in allowed:",
        "for other in values:",
        'for name in values:\n        name = "fixed"',
        "for name in set(values) - set(values):",
        "for name in values.values():",
    ],
)
def test_a_loop_over_selected_keys_cannot_prove_an_unknown_entry_is_copied(header):
    source = copies._IMPL.replace("for name in values:", header)
    local, _ = copies._catalog(source)
    q = "When I import with policy=KEEP, where does an extra input item get copied unchanged into the resulting object?"
    assert not local.shortlist(q, expected_commit=copies._REV)


@pytest.mark.parametrize(
    "keys",
    ["values.keys()", "set(values)", "set(values) - configured", "values.keys() - configured"],
)
def test_copies_can_iterate_the_input_keys_or_exclude_known_fields(keys):
    source = copies._IMPL.replace("for name in values:", f"for name in {keys}:")
    local, _ = copies._catalog(source)
    assert local.shortlist(copies._QUERY, expected_commit=copies._REV) == ("src/transform.py",)


_SINGLE = """def convert(values, name, *, policy):
    output = {}
    if policy == KEEP:
        output[name] = values[name]
    return output
"""
_EXTRA = "With policy=KEEP, where is an unknown input key copied into the output?"


def test_plain_single_key_evidence_is_preserved_but_has_no_unknown_key_claim():
    local, _ = copies._catalog(source=_SINGLE)
    assert local.shortlist(copies._QUERY, expected_commit=copies._REV) == ("src/transform.py",)
    assert not local.shortlist(_EXTRA, expected_commit=copies._REV)


@pytest.mark.parametrize(
    "competing", [_SINGLE, copies._IMPL.replace("in values:", "in sorted(values):")]
)
def test_every_candidate_competes_even_if_its_iteration_is_unproven(competing):
    local, _ = copies._catalog(other=competing.replace("convert", "configure"))
    for query in (copies._QUERY, _EXTRA):
        assert not local.shortlist(query, expected_commit=copies._REV)


@pytest.mark.parametrize(
    "binding",
    [
        "def set(values): return {'id'}",
        "from helpers import restrict as set",
        "set = restrict",
        "from tools import *",
    ],
)
def test_a_shadowed_set_can_restrict_the_keys_copied(binding):
    src = binding + "\n" + copies._IMPL.replace("in values:", "in set(values):")
    local, _ = copies._catalog(source=src)
    assert not local.shortlist(_EXTRA, expected_commit=copies._REV)


def test_unknown_key_evidence_also_applies_to_a_report_followed_by_a_pronoun():
    local, _ = copies._catalog(source=_SINGLE)
    query = copies._QUERY.replace("a key in", "an unexpected key in")
    assert not local.shortlist(query, expected_commit=copies._REV)


@pytest.mark.parametrize(
    "binding",
    [
        'excluded = values.keys() - {"id", "title"}',
        "excluded = set(values)",
        "alias = values\n    excluded = set(alias)",
        "excluded = {key for key in values}",
        "excluded = other(values)",
    ],
)
def test_subtracting_input_derived_keys_does_not_prove_an_unrecognized_entry(binding):
    src = copies._IMPL.replace(
        "    for name in values:", f"    {binding}\n    for name in values.keys() - excluded:"
    )
    local, texts = copies._catalog(source=src)
    deferred = local.catalog.defer_sources(lambda *_: texts, expected_commit=copies._REV)
    assert deferred
    for client in (local, deferred):
        assert not client.shortlist(_EXTRA, expected_commit=copies._REV)


@pytest.mark.parametrize(
    "binding",
    [
        'excluded = {"title","id"}',
        "excluded = {k for k in self.fields}",
        "excluded = {v.key or k for k,v in self.rules.items()}",
    ],
)
def test_a_declared_field_set_can_be_excluded_from_an_input_copy(binding):
    src = copies._IMPL.replace("convert(values,", "convert(self, values,").replace(
        "    for name in values:", f"    {binding}\n    for name in set(values) - excluded:"
    )
    local, _ = copies._catalog(source=src)
    assert local.shortlist(_EXTRA, expected_commit=copies._REV) == ("src/transform.py",)


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        (
            "My rate is 3.10. Can you follow api.Reader's input?",
            [("My rate is 3.10", False), ("Can you follow api.Reader's input", True)],
        ),
        (
            "Who drops this? I’m still debugging it.",
            [("Who drops this", True), ("I'm still debugging it", False)],
        ),
        (
            "What fails?  Where is it checked? Which value wins?",
            [("What fails", True), ("Where is it checked", True), ("Which value wins", True)],
        ),
        ("Parse read_item(a.b, 1.0)", [("Parse read_item(a.b, 1.0)", False)]),
    ],
)
def test_sentence_roles_preserve_code_and_requested_actions(text, parts):
    from loom.file_intent import sentences

    assert [(s.text, s.asked) for s in sentences(text)] == parts


@pytest.mark.parametrize(
    "text",
    [
        "",
        "?",
        "a. b. c. d.",
        "Where??",
        "x" * 257,
        "b\na",
        "a\tb",
        "b?c",
        "a...",
        "In café",
        " . a",
    ],
)
def test_unsupported_queries_have_no_sentence_roles(text):
    from loom.file_intent import sentences

    assert not sentences(text)


def test_a_negative_condition_stays_with_its_operand():
    from loom.file_intent import sentences

    question, report = sentences(
        "Which item comes first? I don’t want read_item after an invalid write."
    )
    assert question.has("item") and not question.has("items")
    assert report.lower.startswith("i don't")
    assert report.words == ("I", "don't", "want", "read_item", "after", "an", "invalid", "write")
    assert report.has("before", "after") and not report.has("read")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Could you trace Pi’s value?", "trace Pi's value"),
        ("I'm trying to follow the arguments.", "follow the arguments"),
        ("Please check the default of Output.", "check the default of Output"),
        ("Can you please not include a method?", "not include a method"),
        ("I can't trace the arguments.", "I can't trace the arguments"),
        ("Only show the end.", "Only show the end"),
        ("Can you save only the alias?", "save only the alias"),
        ("I'm trying to see why Input changes.", "see why Input changes"),
        ("I'd like to check item.value.", "check item.value"),
    ],
)
def test_a_request_prefix_cannot_remove_a_condition(text, expected):
    from loom.file_intent import sentences

    (part,) = sentences(text)
    assert part.action == expected


@pytest.mark.parametrize("opener", ["Which file", "Which method", "Which module"])
def test_a_reference_repeats_the_requested_role_only(opener):
    from loom.file_intent import paired_locations

    request = paired_locations(
        f"One value is missing. {opener} writes the key, and which one reads it?"
    )
    assert request == ("One value is missing", opener + " writes the key", opener + " reads it")


@pytest.mark.parametrize(
    "text",
    [
        "Where is the key and which one reads it?",
        "Which one writes the key and which one reads it?",
        "Which file writes the key and which one reads it and where is it stored?",
        "Does caching help? Which file writes the key and which one reads it?",
        "Which file reads and writes this key?",
    ],
)
def test_a_missing_or_ambiguous_role_leaves_the_pair_unresolved(text):
    from loom.file_intent import paired_locations

    assert paired_locations(text) is None


@pytest.mark.parametrize(
    ("source", "changed"),
    [
        ("priority check", "deadline check"),
        ("priority check", "Priority check"),
        ("priority configured", "deadline configured"),
        ("configured to 5", "configured to 6"),
        ("configured to", "not configured to"),
        ("upper limit", "upper duration limit"),
        ("exclusive", "inclusive"),
        ("disappears", "appears"),
    ],
)
def test_an_explicit_property_must_agree_with_the_measured_boundary(source, changed):
    question = (
        "Where does the priority check make the upper limit exclusive? "
        "With the priority configured to 5, my @Ceiling(5) field disappears."
    ).replace(source, changed)
    catalog, texts = bounds._catalog()
    for local in (
        catalog.with_sources(texts, expected_commit=bounds._COMMIT),
        catalog.defer_sources(lambda *_: texts, expected_commit=bounds._COMMIT),
    ):
        assert local
        assert not local.shortlist(question, expected_commit=bounds._COMMIT)


@pytest.mark.parametrize(
    ("query", "plain"),
    [
        ("Trace `readItem` from here.", "Trace readItem from here."),
        ("Where is `read_item`?", "Where is read_item?"),
        ("Please trace `HTTPWriter`, then `readItem`.", "trace HTTPWriter, then readItem."),
        ("I’m using `readItem` now.", "I’m using readItem now."),
        ("`readItem` does not call `read_item`", "readItem does not call read_item"),
    ],
)
def test_known_identifiers_keep_case_and_modifiers_in_source_questions(query, plain):
    from loom.file_selection import source_command

    assert source_command(query, {"readItem", "read_item", "HTTPWriter"}) == plain


@pytest.mark.parametrize(
    "text",
    [
        "Use `readItem` alongside `readIt`.",
        "Use `ReadItem`.",
        "Where is `version`?",
        "Where is `Version`?",
        "Find `readItem()`.",
        "Use `readItem.first`.",
        "Use `readItem`.first.",
        "Use `readItem`(a).",
        "Find `readItem`-specific logic.",
        "Write `readItem` + other.",
        "Use `readItem or read_item`.",
        "Find `12`.",
        "Use `readItem.",
        "Use ``readItem``.",
        "Use ```readItem```.",
        "Use a`readItem`.",
        "Use `readItem`s.",
        r"Use \`readItem`.",
        'Find "text `readItem` today".',
        "Find 'text `readItem` today'.",
        "Use `readItem` to match 'read_item'.",
        "Use `readItem` here.\nDo it.",
        "Use `readItem` to read π.",
        "Use `readItem` " + "a" * 243,
    ],
)
def test_literals_expressions_and_unverified_spans_are_intact(text):
    from loom.file_selection import source_command

    assert source_command(text, {"readItem", "read_item", "Version", "version", "12"}) == text


@pytest.mark.parametrize(
    "separator", ["? Which ", "? And which ", "; which ", ",  and which  ", "  and   which "]
)
def test_two_sentences_can_still_request_one_verified_handoff(separator):
    from tests.unit import test_sdk_file_handoffs as calls

    text = calls._CREATION.replace(" and which ", separator)
    assert text != calls._CREATION
    calls._check(calls._SOURCE, text, calls._FILES)
    calls._check(calls._SOURCE, text.replace("delivery zone", "invoice subtotal"), ())
    calls._check(calls._SOURCE, text.replace("validates", "never validates"), ())
    calls._check(calls._SOURCE, text, (), links=())


@pytest.mark.parametrize("second", ["How", "What", "Where", "Which"])
@pytest.mark.parametrize("end", ["?", "."])
def test_only_the_boundary_changes_in_a_paired_request(second, end):
    from loom.file_selection import source_command

    lead = 'My record has id="2.1". Show me both where the entry writes KeyID'
    assert (
        source_command(lead + "? " + second + " code reads it" + end, {"KeyID"})
        == lead + " and " + second.lower() + " code reads it" + end
    )


@pytest.mark.parametrize(
    "text",
    [
        "Does the message arrive? Where is the match?",
        "How does a host accept a port? Where does the matcher strip the port?",
        "Where is the label? Which file validates it?",
        "Where is the match? Why is it missing?",
        "Where is the match? If needed, what should I change?",
        "Show the result. Where is the match? Where does it go?",
        "Where is the match? Where does it go? What removes it?",
        "Where is the match and who made it? What removes it?",
        "Where does the key go? Where is it converted and which helper checks it?",
        'Where is the string "a? Where b" stored?',
        "Where is the value 'a; which b' written?",
        "What does `a? Where b` mean?",
        "Where does x go?\nWhere does it return?",
        "Which file writes it? Where does it go? " + "a" * 225,
        "Where does id=1.2 change? Where is the π key?",
        "Where is the value? Which one copies it?",
    ],
)
def test_a_pair_must_have_two_complete_location_requests(text):
    from loom.file_selection import source_command

    assert source_command(text, set()) == text


def test_an_embedded_infinitive_stays_with_its_verb():
    from loom.file_selection import source_command

    text = (
        "The key survives a restart. Where is the choice recorded? What decides how to restore it?"
    )
    assert (
        source_command(text, set())
        == "The key survives a restart. Where is the choice recorded and what decides how to restore it?"
    )


@pytest.mark.parametrize("links", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "A shipment contains fragile items. Where does prepare_shipment prepare the label? Which functions call validate_zone?",
        "A shipment contains fragile items. Where does prepare_shipment prepare the label? What calls validate_zone?",
        "I am tracing prepare_shipment and validate_zone. Where is the single file? Which helper validates delivery?",
    ],
)
def test_separate_constraints_still_apply_when_both_operations_are_named(text, links):
    from tests.unit import test_sdk_file_handoffs as calls

    edges = ((0, 0, 1, 0),) if links else ()
    catalog = calls._catalog(calls._SOURCE, edges)
    assert not catalog.shortlist(text, expected_commit=calls._REV)
    calls._check(calls._SOURCE, text, (), links=edges)
