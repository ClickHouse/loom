"""The shape checks a worker's put runs on the links and facets an upload declares."""

from __future__ import annotations

from server.knowledge.domain.entry_links import (
    ATTRIBUTES_MAX,
    ENTRY_FACET_VALUES_MAX,
    EntryLink,
    clean_facets,
    clean_links,
)

_LINK = {"relation": "cites", "target": "https://acme.example.com/spec"}


def test_a_link_is_kept_with_its_relation_target_and_string_attributes() -> None:
    """Fails when a well-formed link is dropped, as one whose attributes are null, when
    its text is kept with the space around it, or when the order of the kept links
    changes."""
    second = {"relation": "parent", "target": "ACME-7", "attributes": {"role": " owner "}}
    third = {**_LINK, "attributes": None}
    kept, invalid = clean_links([{**_LINK, "relation": " cites "}, second, third])
    assert invalid == 0
    assert kept == [
        EntryLink("cites", _LINK["target"], {}),
        EntryLink("parent", "ACME-7", {"role": "owner"}),
        EntryLink("cites", _LINK["target"], {}),
    ]


def test_each_malformed_link_counts_one_and_costs_no_other() -> None:
    """Fails when a link without a relation or a target, with text past its bound, half
    of a surrogate pair, attributes that are not strings or too many of them is kept, or
    when it is not counted once."""
    wide = {f"k{n}": "v" for n in range(ATTRIBUTES_MAX + 1)}
    broken: list[object] = [
        {"target": "x"},
        {"relation": "cites"},
        {**_LINK, "relation": "  "},
        {**_LINK, "relation": "r" * 65},
        {**_LINK, "target": "t" * 2049},
        {**_LINK, "target": "\ud800"},
        {**_LINK, "attributes": {"k": 1}},
        {**_LINK, "attributes": ["k"]},
        {**_LINK, "attributes": wide},
        {**_LINK, "attributes": {"k" * 65: "v"}},
        7,
    ]
    kept, invalid = clean_links([*broken, _LINK])
    assert (kept, invalid) == ([EntryLink("cites", _LINK["target"], {})], len(broken))


def test_facet_values_are_kept_once_in_order_and_the_rest_counted() -> None:
    """Fails when a string value is dropped or kept twice, when a value that is not a
    string or is past its bound is kept or not counted, when a field with a name that is
    blank, padded or too long is kept, or when a field past its value bound keeps more."""
    many = [f"v{n}" for n in range(ENTRY_FACET_VALUES_MAX + 2)]
    raw: dict[str, object] = {
        "team": ["core", "core", " web ", 3, "x" * 257],
        "region": many,
        " padded": ["a", "b"],
        "": ["a"],
        "n" * 65: ["a"],
        "single": "emea",
        "empty": [],
        "none_kept": [None],
    }
    kept, invalid = clean_facets(raw)
    assert kept == {"team": ["core", "web"], "region": many[:ENTRY_FACET_VALUES_MAX]}
    # 2 in team, 2 past the bound, 2 + 1 + 1 for the names, 1 for the string, 1 for None.
    assert invalid == 10
