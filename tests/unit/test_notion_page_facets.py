"""A page's properties as its copy's tags and leading lines (`kinds.notion.page_facets`):
which property types give what, how a value becomes a tag value, the bounds and what
they drop, and that every tag passes the tag shape a reader filters by."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.knowledge.domain import catalog_card
from server.knowledge.domain.kinds import notion as kind


def _rt(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "plain_text": text}]


def _status(name: str | None) -> dict[str, Any]:
    return {"id": "s", "type": "status", "status": {"name": name} if name is not None else None}


def _select(name: str | None, pid: str = "x") -> dict[str, Any]:
    return {"id": pid, "type": "select", "select": {"name": name} if name is not None else None}


def _multi(*names: str) -> dict[str, Any]:
    return {"id": "m", "type": "multi_select", "multi_select": [{"name": n} for n in names]}


def _text(text: str) -> dict[str, Any]:
    return {"id": "r", "type": "rich_text", "rich_text": _rt(text)}


def test_each_property_type_gives_its_tag_or_line_and_the_rest_give_nothing() -> None:
    facets = kind.page_facets(
        {
            "Name": {"id": "title", "type": "title", "title": _rt("Release plan")},
            "Status": _status("In progress"),
            "Team": _select("Platform"),
            "Labels": _multi("backend", "Q3 goals"),
            "Summary": _text("Ships the new\nimporter."),
            "Points": {"id": "n", "type": "number", "number": 3},
            "Due": {"id": "d", "type": "date", "date": {"start": "2026-02-01"}},
            "Owner": {"id": "p", "type": "people", "people": [{"id": "u1"}]},
            "Docs": {"id": "l", "type": "relation", "relation": [{"id": "p2"}]},
        }
    )
    # The status is the state; selects and options by property, in name order.
    assert facets.tags == (
        "state:in-progress",
        "prop-labels:backend",
        "prop-labels:q3-goals",
        "prop-team:platform",
    )
    assert facets.lead == ("Summary: Ships the new importer.",)
    assert facets.dropped == {}


def test_with_no_status_the_first_select_in_name_order_is_the_state() -> None:
    facets = kind.page_facets(
        {"Stage": _select("Review", "b"), "Area": _select("Search", "a"), "Status": _status(None)}
    )
    assert facets.tags == ("state:search", "prop-area:search", "prop-stage:review")
    # An unset status and an unset select give nothing and drop nothing.
    assert kind.page_facets({"Status": _status(None), "Area": _select(None)}).dropped == {}


def test_a_value_becomes_one_tag_value_a_reader_can_filter_by() -> None:
    long = "x" * 150
    facets = kind.page_facets(
        {
            "Labels": _multi(
                "  Needs, review ",  # spaces and commas: one `-` each run, ends trimmed
                "Zero\u200bwidth",  # a character that renders as nothing is dropped
                "tab\there\x07bell",  # control characters break like spaces
                long,
                "needs review",  # the same value as the first: one tag
            ),
        }
    )
    assert facets.tags == (
        "prop-labels:needs-review",
        "prop-labels:zerowidth",
        "prop-labels:tab-here-bell",
        f"prop-labels:{'x' * catalog_card.TAG_VALUE_MAX}",
    )
    findings = catalog_card.check_tags(facets.tags, field="tags")
    # Only the reserved prefix is noted: Loom writes these tags itself.
    assert {f.rule for f in findings} == {"reserved_prefix"}


def test_a_value_with_nothing_left_is_dropped_and_counted() -> None:
    facets = kind.page_facets({"Labels": _multi(" , ", "\u200b", "kept"), "Status": _status("")})
    assert facets.tags == ("prop-labels:kept",)
    assert facets.dropped == {"value_empty": 3}


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("Release Train (EU)", "release-train-eu"),
        ("A very long property names past the bound", "a-very-long-property-names"),
        ("優先度", "p" + sha256_text("優先度")[:8]),
    ],
)
def test_a_property_name_is_a_bounded_ascii_slug_else_a_hash(name: str, slug: str) -> None:
    facets = kind.page_facets({name: _select("High")})
    assert facets.tags == ("state:high", f"prop-{slug}:high")
    assert catalog_card.TAG_RE.fullmatch(facets.tags[1])
    # The longest slug fills a tag's prefix after the reserved start no admin sets.
    prefix = facets.tags[1].split(":")[0]
    assert prefix.startswith(catalog_card.RESERVED_PREFIX_START)
    assert len(prefix) <= catalog_card.TAG_PREFIX_MAX


def test_tags_past_the_bound_are_dropped_and_counted_the_state_among_them() -> None:
    options = [f"opt{n:02d}" for n in range(25)]
    facets = kind.page_facets({"Status": _status("Done"), "Labels": _multi(*options)})
    assert len(facets.tags) == kind.MAX_PROPERTY_TAGS
    assert facets.tags[0] == "state:done"
    assert facets.tags[1:] == tuple(f"prop-labels:{o}" for o in options[:19])
    assert facets.dropped == {"tags_over_limit": 6}


def test_leading_lines_are_one_line_each_bounded_in_number_and_length() -> None:
    properties = {f"Note {n:02d}": _text(f"line {n}") for n in range(23)}
    properties["Body"] = _text("word " * 400)
    facets = kind.page_facets(properties)
    assert len(facets.lead) == kind.MAX_LEAD_LINES
    assert facets.lead[0].startswith("Body: word word")
    assert len(facets.lead[0]) == len("Body: ") + kind.MAX_LEAD_CHARS
    assert all("\n" not in line for line in facets.lead)
    assert facets.dropped == {"lead_over_limit": 4}
    # A rich-text property with no text gives no line.
    assert kind.page_facets({"Empty": _text("  \n ")}).lead == ()


def test_the_order_is_by_property_name_whatever_the_store_sends() -> None:
    a = {"b": _select("two", "2"), "A": _select("one", "1"), "c": _text("three")}
    b = dict(reversed(list(a.items())))
    assert kind.page_facets(a) == kind.page_facets(b)
    assert kind.page_facets(a).tags == ("state:one", "prop-a:one", "prop-b:two")
