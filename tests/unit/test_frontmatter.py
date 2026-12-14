"""`frontmatter.read_frontmatter` and the shape rule it loads YAML under
(`server.core.yaml_shape`), and the warning a link entry that is no scalar gets. CH-free."""

from __future__ import annotations

from datetime import date

import pytest

from server.core.yaml_shape import YamlLoadError, YamlShapeError, load_mapping
from server.knowledge.app import link_targets
from server.knowledge.domain.frontmatter import (
    NO_FRONTMATTER,
    PROPERTIES_MAX,
    PROPERTY_VALUE_CHARS_MAX,
    TOO_LARGE,
    entries,
    property_text,
    read_frontmatter,
)


def _fm(yaml: str, body: str = "body\n") -> str:
    return f"---\n{yaml}\n---\n{body}"


def test_no_frontmatter() -> None:
    assert read_frontmatter("# Title\n") is NO_FRONTMATTER


def test_anchor_keys_in_yaml_order_with_both_list_forms() -> None:
    text = _fm("globs: src/{a,b}/**, docs/x.md\npaths:\n  - src/c.py\n  - ' '")
    fm = read_frontmatter(text)
    assert fm.anchors == (("globs", ("src/{a,b}/**", "docs/x.md")), ("paths", ("src/c.py",)))
    assert fm.body_offset == text.index("body")


def test_loom_keys_and_bad_values() -> None:
    fm = read_frontmatter(
        _fm("loom-repo: acme/billing\nloom-auto-anchors: false\nloom-check: maybe")
    )
    assert fm.repo == "acme/billing"
    assert fm.auto_anchors is False
    assert fm.check is None
    assert fm.bad_entries == (("loom-check", "not_a_boolean"),)
    assert read_frontmatter(_fm("loom-repo: [a]")).bad_entries == (("loom-repo", "not_a_string"),)


def test_links_are_never_properties() -> None:
    fm = read_frontmatter(_fm("replaces: doc://old.md\nsupersedes: [a, b]\nowner: ada"))
    assert fm.links == (("replaces", "doc://old.md"), ("supersedes", "a"), ("supersedes", "b"))
    assert dict(fm.properties) == {"owner": "ada"}


def test_a_link_key_takes_a_list_or_one_comma_separated_value_and_never_a_bad_entry() -> None:
    fm = read_frontmatter(_fm("replaces: kb/a.md, kb/b.md ,\nsupersedes: 7"))
    assert fm.links == (("replaces", "kb/a.md"), ("replaces", "kb/b.md"), ("supersedes", "7"))
    assert fm.bad_entries == ()
    empty = read_frontmatter(_fm("replaces:\nsupersedes: []"))
    assert empty.links == () and empty.bad_entries == ()


async def test_a_link_item_that_is_no_scalar_is_an_empty_entry_that_warns_bad_syntax() -> None:
    mixed = read_frontmatter(_fm("replaces: [{a: 1}, kb/a.md]"))
    assert mixed.links == (("replaces", ""), ("replaces", "kb/a.md"))
    fm = read_frontmatter(_fm("replaces:\n  - {a: 1}\nsupersedes: [[x]]"))
    assert fm.links == (("replaces", ""), ("supersedes", ""))
    doc = link_targets.Declared(("docs", "kb/new.md"), (), fm.links)
    got = await link_targets.frontmatter_targets("acme", [doc], {})
    assert got.resolved[doc.key] == []
    assert [(w.code, w.key, w.declared, w.detail) for w in got.warnings[doc.key]] == [
        ("bad_syntax", "replaces", "", "empty"),
        ("bad_syntax", "supersedes", "", "empty"),
    ]


def test_properties_are_bounded_and_say_what_they_skipped() -> None:
    many = "\n".join(f"k{i}: {i}" for i in range(PROPERTIES_MAX + 1))
    fm = read_frontmatter(
        _fm(f"{many}\nlist: [1, 2]\nlong: {'x' * (PROPERTY_VALUE_CHARS_MAX + 1)}")
    )
    assert len(fm.properties) == PROPERTIES_MAX
    assert f"k{PROPERTIES_MAX}: more than {PROPERTIES_MAX} properties" in fm.skipped
    assert "list: not a single value" in fm.skipped
    assert f"long: value over {PROPERTY_VALUE_CHARS_MAX} characters" in fm.skipped


def test_property_text_forms() -> None:
    assert property_text(True) == "true"
    assert property_text(3) == "3"
    assert property_text(2.50) == "2.5"
    assert property_text(date(2026, 1, 2)) == "2026-01-02"
    assert property_text(None) is None
    assert property_text({"a": 1}) is None


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (0.1234567, "0.1234567"),
        (1e-7, "0.0000001"),
        (3.14159265, "3.14159265"),
        (1500.0, "1500"),
        (1e16, "10000000000000000"),
    ],
)
def test_a_float_is_served_in_every_digit_of_its_repr(value: float, text: str) -> None:
    assert property_text(value) == text


def test_an_unquoted_value_is_read_as_yaml_1_1() -> None:
    """The feature page's examples; a quoted value keeps its text."""
    fm = read_frontmatter(_fm("n: 1.5e+3\nt: 12:30\nzip: 01234\nok: no\nquoted: '12:30'"))
    assert dict(fm.properties) == {
        "n": "1500",
        "t": "750",
        "zip": "668",
        "ok": "false",
        "quoted": "12:30",
    }


def test_entries_faults() -> None:
    assert entries(3) == ((), "not_a_list")
    assert entries(["a", 1]) == (("a",), "not_a_string")


def test_an_empty_block_is_found_with_nothing_in_it() -> None:
    fm = read_frontmatter("---\n---\nbody")
    assert fm.found and not fm.anchors and not fm.fault


def test_a_frontmatter_the_shape_rule_refuses_yields_only_its_fault() -> None:
    fm = read_frontmatter(_fm("a: &x 1\nb: *x\npaths: src/a.py"))
    assert fm.found and fm.fault.startswith("the frontmatter holds")
    assert fm.anchors == ()


def test_an_unloadable_frontmatter_yields_its_rule_and_line() -> None:
    fm = read_frontmatter(_fm("title: a: b"))
    assert fm.fault == "a colon inside a value that is not quoted; quote the value"
    assert fm.fault_line == 0


def test_an_oversized_frontmatter_is_not_read() -> None:
    fm = read_frontmatter(_fm("k: " + "x" * 9000))
    assert fm.fault == TOO_LARGE


@pytest.mark.parametrize(
    ("yaml", "holds", "line"),
    [
        ("a: &x 1", "an anchor", 0),
        ("a: !!str 1", "an explicit tag", 0),
        ("- 1", "no mapping at its root", 0),
        ("a: 1\na: 2", "a key written twice in one mapping", 1),
        ("a:\n  b:\n    c:\n      d: 1", "nesting deeper than 2 levels", 2),
    ],
)
def test_the_shape_rule(yaml: str, holds: str, line: int) -> None:
    with pytest.raises(YamlShapeError) as refused:
        load_mapping(yaml, max_depth=2)
    assert (refused.value.rule, refused.value.line) == (f"the frontmatter holds {holds}", line)


def test_a_load_error_names_no_parser_text() -> None:
    with pytest.raises(YamlLoadError) as refused:
        load_mapping("a: [unclosed")
    assert refused.value.rule.startswith("the YAML parser raised ")
    assert refused.value.refusal.startswith("the frontmatter does not load: ")


def test_load_mapping_answers_the_root_node_and_the_mapping() -> None:
    root, data = load_mapping("b: 1\na: two")
    assert [k.value for k, _ in root.value] == ["b", "a"]
    assert data == {"b": 1, "a": "two"}
