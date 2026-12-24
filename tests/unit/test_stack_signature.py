"""Stack signature and block facet rules: the frames a signature reads, how one frame is
normalised, which section or fence it reads, and the values a block facet takes from the
item's counted block. A defect these fail on: two traces that differ only in addresses,
line numbers or template arguments signed apart, a frame index or `at` read as part of
the frame, a fence of another info string read, a frame filter ignored, a frame read
from a passage the text hides or from a line a cut falls inside, a signature dropped for
a passage cut out beside its frames or given across one cut out between them, a
normaliser that is not linear in its input, and a block by an unlisted author setting a
facet."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import pytest
import re2
from pydantic import ValidationError

from server.knowledge.domain import facets
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.facets import (
    FacetInput,
    FacetRule,
    extract,
    normal_frame,
    patterned,
    stack_signature,
)
from server.knowledge.domain.machine_blocks import evaluate
from server.knowledge.domain.section_split import detect_sections
from server.knowledge.domain.source_profile import BlockRule
from tests.unit.code_fixtures import untraced
from tests.unit.test_machine_blocks import _turns


@pytest.mark.parametrize(
    ("line", "frame"),
    [
        (
            "#3 0x7f3a00ff in foo::bar<int, long>(char*) /src/a.cc:123:45",
            "0x_ in foo::bar /src/a.cc",
        ),
        ("  at com.example.Parser.read(Parser.java:88)", "com.example.Parser.read"),
        ('File "x.py", line 12, in foo', 'File "x.py", , in foo'),
        ("[4] handler deadbeefcafe", "handler _"),
        ("12. main()", "main"),
        ("x<unclosed tail", "x"),
        ("", ""),
    ],
)
def test_a_frame_drops_what_changes_between_runs(line: str, frame: str) -> None:
    assert normal_frame(line) == frame


def test_two_traces_that_differ_only_in_addresses_and_lines_sign_alike() -> None:
    rule = _rule("sig", {"kind": "stack_signature", "fence": "trace", "frames": 5})

    def signed(*frames: str) -> Any:
        (v,) = _run("```trace\n" + "\n".join(frames) + "\n```\n", rule).values
        return v.value

    a = signed("#0 0x0001 in run<int>(x) a.cc:10", "#1 0x0002 in main() a.cc:20")
    b = signed("#0 0x00ff in run<long>(y, z) a.cc:99", "#1 0x0abc in main() a.cc:7")
    assert a == b and len(a) == 16
    assert signed("#0 0x0001 in stop<int>(x) a.cc:10", "#1 0x0002 in main() a.cc:20") != a


TRACE = (
    "Summary\n\n"
    "## Stack trace\n\n"
    "Thread 1 crashed:\n"
    "#0 0x01 in parse(a) p.cc:1\n"
    "#1 0x02 in load(b) l.cc:2\n"
    "#2 0x03 in main() m.cc:3\n\n"
    "## Notes\n\nnone\n\n"
    "```text\n#0 not a frame\n```\n"
    "```trace\n#0 0x09 in parse(z) p.cc:9\n#1 0x0a in load(y) l.cc:8\n```\n"
)


def _rule(rule_id: str, inner: dict[str, Any], **kw: Any) -> FacetRule:
    return FacetRule.model_validate(
        {"id": rule_id, "field": rule_id, "type": "keyword", "rule": inner, **kw}
    )


def _run(text: str, *rules: FacetRule, **blocks: Any) -> facets.FacetResult:
    item = FacetInput("t", text, {}, detect_sections(text), (), blocks=blocks)
    patterns = {r.id: re2.compile(p) for r in rules if (p := patterned(r)) is not None}
    return extract(item, rules, limit=64, compiled=patterns)


def test_a_signature_reads_its_heading_section_or_its_fence() -> None:
    by_heading = _rule(
        "sig",
        {"kind": "stack_signature", "heading": "stack  TRACE", "frames": 2, "frame_pattern": "^#"},
    )
    by_fence = _rule("fenced", {"kind": "stack_signature", "fence": "trace", "frames": 2})
    res = _run(TRACE, by_heading, by_fence)
    got = {v.field: v for v in res.values}
    assert got["sig"].value == got["fenced"].value  # parse > load in both
    start, end = got["fenced"].explain["span"]
    assert TRACE[start:end].startswith("#0 0x09")
    whole = _rule("all", {"kind": "stack_signature", "heading": "Stack trace", "frames": 2})
    (v,) = _run(TRACE, whole).values
    assert v.value != got["sig"].value  # "Thread 1 crashed:" is its first frame


def test_a_signature_with_no_section_is_unmatched() -> None:
    rule = _rule("sig", {"kind": "stack_signature", "heading": "Backtrace"})
    res = _run(TRACE, rule)
    assert res.values == [] and res.unmatched == {"sig": 1}


def test_a_line_the_text_hides_is_no_frame() -> None:
    rule = _rule("sig", {"kind": "stack_signature", "fence": "trace", "frames": 1})
    (shown,) = _run(TRACE, rule).values
    first = TRACE.index("#0 0x09")
    hidden = (first, TRACE.index("\n", first))
    item = FacetInput("t", TRACE, {}, detect_sections(TRACE), (hidden,))
    (read,) = extract(item, [rule], limit=64).values
    assert read.value != shown.value  # its top frame is the load one now
    assert read.value == stack_signature([normal_frame("#1 0x0a in load(y) l.cc:8")])


def _cut_at(rule: FacetRule, *joins: int) -> facets.FacetResult:
    """TRACE's values under `rule` with a passage cut out at each of `joins`."""
    item = FacetInput("t", TRACE, {}, detect_sections(TRACE), (), joins=joins)
    pattern = patterned(rule)
    compiled = {rule.id: re2.compile(pattern)} if pattern is not None else None
    return extract(item, [rule], limit=64, compiled=compiled)


def test_a_passage_cut_out_beside_the_frames_keeps_the_signature() -> None:
    """A defect: the signature's span was its whole section's, so a passage cut out
    anywhere in it (a comment above the trace, a hidden element after it) dropped the
    value, though no hidden text gives it, and the item stopped matching a facet filter
    on its signature, which reads stored values with no span check. The span runs from
    the first frame line read to the last."""
    fenced = _rule("sig", {"kind": "stack_signature", "fence": "trace", "frames": 1})
    (whole,) = _cut_at(fenced).values
    first = TRACE.index("#0 0x09")
    assert whole.explain["span"] == [first, TRACE.index("\n", first)]
    (after,) = _cut_at(fenced, TRACE.index("#1 0x0a"), TRACE.index("```", first)).values
    assert after.value == whole.value and after.explain == whole.explain
    inner = {"kind": "stack_signature", "heading": "Stack trace", "frames": 2}
    titled = _rule("sig", {**inner, "frame_pattern": "^#"})
    (shown,) = _cut_at(titled).values
    (above,) = _cut_at(titled, TRACE.index("Thread 1"), TRACE.index("#2 0x03")).values
    assert above.value == shown.value and above.explain == shown.explain
    start, end = above.explain["span"]
    assert TRACE[start:end] == "#0 0x01 in parse(a) p.cc:1\n#1 0x02 in load(b) l.cc:2"


def test_a_passage_cut_out_between_frames_signs_nothing() -> None:
    """The span of a signature whose frames a cut lies between would cover the cut
    passage once stored, and `knowledge.get` serves no value whose span covers a
    passage its answer leaves out, so the derive gives none."""
    fenced = _rule("sig", {"kind": "stack_signature", "fence": "trace", "frames": 2})
    res = _cut_at(fenced, TRACE.index("#1 0x0a"))
    assert res.values == [] and res.unmatched == {"sig": 1}
    titled = _rule("sig", {"kind": "stack_signature", "heading": "Stack trace", "frames": 3})
    assert _cut_at(titled, TRACE.index("#1 0x02") - 1).values == []
    assert len(_cut_at(titled, TRACE.index("#2 0x03")).values) == 1


def _line_at(start: int) -> tuple[str, int, int]:
    """TRACE's line that starts at `start`, with its span."""
    end = TRACE.index("\n", start)
    return TRACE[start:end], start, end


def test_a_line_a_cut_falls_inside_is_no_frame() -> None:
    """A line a passage was cut out of is skipped, as a line the text hides is: with the
    cut inside the top frame line, the value comes from the frames after it; inside the
    last frame line, with no frame after it, the value covers fewer frames. Neither span
    covers the cut, so no hidden text reaches the value."""
    inner = {"kind": "stack_signature", "heading": "Stack trace", "frames": 2}
    titled = _rule("sig", {**inner, "frame_pattern": "^#"})
    (after,) = _cut_at(titled, TRACE.index("#0 0x01") + 3).values
    load, start, _ = _line_at(TRACE.index("#1 0x02"))
    main, _, end = _line_at(TRACE.index("#2 0x03"))
    assert after.value == stack_signature([normal_frame(load), normal_frame(main)])
    assert after.explain["span"] == [start, end]
    fenced = _rule("sig", {"kind": "stack_signature", "fence": "trace", "frames": 2})
    (fewer,) = _cut_at(fenced, TRACE.index("#1 0x0a") + 3).values
    parse, start, end = _line_at(TRACE.index("#0 0x09"))
    assert fewer.value == stack_signature([normal_frame(parse)])
    assert fewer.explain["span"] == [start, end]


def test_a_mebibyte_of_nested_brackets_normalises_in_linear_time() -> None:
    """CPU time, untraced: a frame is cut to FRAME_CHARS_MAX before its scan, so a
    mebibyte of nesting, on one line or over a trace's lines, costs a bounded scan."""
    nested = "<(" * (1 << 18) + ")>" * (1 << 18)
    line = nested[: (1 << 20) // facets.STACK_LINES_MAX]
    text = "```trace\n" + "\n".join(f"#{i} frame{i} {line}" for i in range(400)) + "\n```\n"
    sig = _rule("sig", {"kind": "stack_signature", "fence": "trace", "frames": 20})
    with untraced():
        started = time.process_time()
        one = normal_frame(f"main {nested} tail")
        (v,) = _run(text, sig).values
        spent = time.process_time() - started
    assert one == "main"  # the opener is never closed within the bound
    assert v.value == stack_signature([f"frame{i}" for i in range(20)])
    assert spent < 0.2


def test_a_signature_reads_one_heading_or_one_fence() -> None:
    for inner in ({}, {"heading": "a", "fence": "b"}):
        with pytest.raises(ValidationError):
            _rule("sig", {"kind": "stack_signature", **inner})


# ---- block facets ----

VERDICT = BlockRule.model_validate(
    {
        "id": "verdict",
        "version": 3,
        "marker": "verdict",
        "format": "kv",
        "fields": {"outcome": {"type": "enum"}, "owners": {"type": "keyword", "multi": True}},
        "authors": ["ada@example.com"],
    }
)


def test_a_block_facet_takes_the_counted_blocks_values_and_names_its_author() -> None:
    text = "```verdict\noutcome: Fixed\nowners: [ops, web]\n```\n"
    nameless = (Participant("", "ada@example.com", ""),)
    tm = replace(_turns((0, len(text), "Ada Admin")), participants=nameless)
    ev = evaluate(text, [VERDICT], tm, "")
    outcome = _rule(
        "outcome", {"kind": "block", "block": "verdict", "key": "outcome"}, type="enum",
        values=["fixed", "wontfix"],
    )  # fmt: skip
    owners = _rule("owners", {"kind": "block", "block": "verdict", "key": "owners"}, multi=True)
    res = _run(text, outcome, owners, **ev.facet_blocks)
    assert [(v.field, v.value) for v in res.values] == [
        ("outcome", "fixed"),
        ("owners", "ops"),
        ("owners", "web"),
    ]
    ex = res.values[0].explain
    # the email matched the rule's list, and stays out of what is served
    assert ex["block"] == "verdict@3" and ex["author"] == ""
    assert text[ex["span"][0] : ex["span"][1]].startswith("```verdict")


def test_a_block_by_an_unlisted_author_sets_no_facet() -> None:
    text = "```verdict\noutcome: fixed\n```\n"
    ev = evaluate(text, [VERDICT], None, "Bo Other")
    rule = _rule("outcome", {"kind": "block", "block": "verdict", "key": "outcome"})
    assert _run(text, rule, **ev.facet_blocks).values == []
