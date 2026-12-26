"""The shape and size checks a worker's put runs on the links and facets an upload
declares, and that only the copy's document row keeps them."""

from __future__ import annotations

import json
from datetime import datetime

from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.entry_links import (
    ATTRIBUTES_MAX,
    ENTRY_FACET_VALUES_MAX,
    ENTRY_FACETS_CHARS_MAX,
    ENTRY_LINKS_CHARS_MAX,
    EntryLink,
    clean_facets,
    clean_links,
)
from server.knowledge.store.chunks import build_chunk_rows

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


def test_the_kept_entries_stop_at_the_characters_a_copy_holds() -> None:
    """Fails when a copy keeps links or facet values past the characters its metadata
    holds for them, keeps a smaller one after the first that passed, or does not count
    each it left out."""
    attributes = {f"k{n:02}": "v" * 512 for n in range(ATTRIBUTES_MAX)}
    link = {**_LINK, "target": f"{_LINK['target']}/{'p' * 2000}", "attributes": attributes}
    kept, invalid = clean_links([*[link] * 200, _LINK])
    fit = ENTRY_LINKS_CHARS_MAX // len(json.dumps(link))
    assert (len(kept), invalid) == (fit, 201 - fit)
    values = [f"{n:03}{'v' * 252}" for n in range(ENTRY_FACET_VALUES_MAX)]
    facets, dropped = clean_facets({f"f{n:02}": values for n in range(32)})
    held = sum(map(len, facets.values()))
    spent = sum(len(json.dumps([name, *kept])) for name, kept in facets.items())
    assert list(facets) == ["f00", "f01"] and spent <= ENTRY_FACETS_CHARS_MAX
    assert dropped == 32 * ENTRY_FACET_VALUES_MAX - held


def _chunk_metadata(metadata: str) -> list[str]:
    """The document metadata each chunk row of a two-chunk copy stores."""
    chunks = [Chunk(idx=i, text=f"Part {i}.", section_path=(), section_depth=0) for i in (0, 1)]
    rows = build_chunk_rows(
        org="acme",
        namespace="docs",
        source_uri="kb://rows/1",
        title="Row 1",
        chunks=chunks,
        contexts=["", ""],
        embeddings=[[0.0], [0.0]],
        tags=[],
        metadata=metadata,
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=1,
        now=datetime(2026, 1, 1),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "derived"},
    )
    return [r["doc_metadata"] for r in rows]


def test_a_chunk_row_keeps_no_declared_entry() -> None:
    """Fails when a copy's chunk rows store its declared links or facets, which its
    document row alone keeps, or when metadata without them is rewritten."""
    declared = {"source_name": "rows", "entry_links": [_LINK], "entry_facets": {"a": ["b"]}}
    assert _chunk_metadata(json.dumps(declared)) == [json.dumps({"source_name": "rows"})] * 2
    plain = json.dumps({"source_name": "rows", "a": 1})
    assert _chunk_metadata(plain) == [plain] * 2
