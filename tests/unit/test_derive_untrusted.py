"""The derive of an item whose source quoted pages after its text: the contributors read
the item's own text with the pages blanked, a contributor that reads text reads the
pages apart, and every link it finds there joins as a lead, never a strong link."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import UTC, datetime

import pytest

from server.knowledge.app import item_links_write, source_profile
from server.knowledge.domain import hidden_text
from server.knowledge.domain.item_links import (
    AliasAssertion,
    AliasReason,
    Authority,
    Basis,
    Contribution,
    Contributor,
    DeriveInput,
    ItemRef,
    LinkAssertion,
)
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile
from server.knowledge.domain.unfurl import Sections, append, carried
from tests.unit.test_item_links_write import ORG, doc

AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
PROFILE = StoredProfile(SourceProfile())
_REF = re.compile(r"ref:([a-z]+)")


def _refs(i: DeriveInput) -> Contribution:
    """Each `ref:<name>` of the text, stated strong, and an alias for the item."""
    return Contribution(
        links=tuple(
            LinkAssertion(
                "references",
                i.owner_address,
                f"kb://docs/{name}.md",
                Basis.DECLARED,
                Authority.STRONG,
                "field:refs",
                authority_rule="declared",
            )
            for name in _REF.findall(i.text)
        ),
        aliases=(
            AliasAssertion(
                f"kb://docs/alias-{len(i.text)}.md", i.owner_address, AliasReason.LOOKUP_FORM
            ),
        )
        if "alias" in i.text
        else (),
    )


def _derived(item_text: str, page: str) -> item_links_write._Derived:
    content, sections = append(
        item_text, [("https://docs.example.com/p", AT, page)], item_sha256="i", skipped={}
    )
    row = doc("kb://docs/a.md", content=content).model_copy(
        update={"unfurl_json": sections.json(row_sha256="r")}
    )
    item = ItemRef(ORG, row.namespace, row.source_uri, 1, "docs")
    return item_links_write._Derived(row, row.actor, item, (row.namespace, "docs"))


def test_the_item_text_is_read_with_its_quoted_pages_blanked_and_the_pages_apart() -> None:
    d = _derived("Item ref:alpha", "Page ref:beta")
    own, pages = item_links_write._derive_inputs(d, PROFILE)
    assert pages is not None
    assert len(own.text) == len(pages.text) == len(d.row.content)
    assert "ref:alpha" in own.text and "ref:beta" not in own.text
    assert "ref:beta" in pages.text and "ref:alpha" not in pages.text
    assert pages.tags == () and dict(pages.metadata) == {}


def test_a_row_that_quotes_nothing_is_read_whole() -> None:
    row = doc("kb://docs/a.md", content="Item ref:alpha")
    item = ItemRef(ORG, row.namespace, row.source_uri, 1, "docs")
    d = item_links_write._Derived(row, row.actor, item, (row.namespace, "docs"))
    own, pages = item_links_write._derive_inputs(d, PROFILE)
    assert own.text == row.content and pages is None


def test_links_read_from_quoted_pages_are_leads_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        item_links_write,
        "_CONTRIBUTORS",
        (Contributor("links", ("field:",), _refs, reads_text=True),),
    )
    d = _derived("Item ref:alpha", "Page ref:beta ref:alpha alias")
    own, pages = item_links_write._derive_inputs(d, PROFILE)
    (made,) = asyncio.run(item_links_write.contribute([own], [pages]))
    by_target = {a.to_address: a for a in made.links}
    assert by_target["kb://docs/alpha.md"].authority is Authority.STRONG
    lead = by_target["kb://docs/beta.md"]
    assert (lead.authority, lead.ceiling, lead.authority_rule) == (Authority.LEAD, "lead", "")
    assert len(made.links) == 2  # alpha, stated by the item itself, is not doubled
    assert made.aliases == ()  # a quoted page names no alias for the item
    assert made.counts["untrusted_links"] == 1


def test_a_contributor_that_reads_no_text_never_reads_the_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    def spy(i: DeriveInput) -> Contribution:
        read.append(i.text)
        return _refs(i)

    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", (Contributor("links", ("field:",), spy),)
    )
    d = _derived("Item ref:alpha", "Page ref:beta")
    own, pages = item_links_write._derive_inputs(d, PROFILE)
    (made,) = asyncio.run(item_links_write.contribute([own], [pages]))
    assert len(read) == 1 and "ref:beta" not in read[0]
    assert [a.to_address for a in made.links] == ["kb://docs/alpha.md"]
    assert "untrusted_links" not in made.counts


def test_a_page_whose_header_an_edit_removed_still_states_only_leads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rest of a quoted page whose header line an edit with no map removed,
    with the item's text, is read as the item's own text: its link would be stated strong
    for the item."""
    monkeypatch.setattr(
        item_links_write,
        "_CONTRIBUTORS",
        (Contributor("links", ("field:",), _refs, reads_text=True),),
    )
    d = _derived("Item ref:alpha, quoting https://docs.example.com/p", "Page ref:beta")
    sections = Sections.from_json(d.row.unfurl_json, d.row.content)
    assert sections is not None
    start = sections.sections[0].start
    rest = d.row.content[start:].split("\n", 1)[1]
    edited = "The item ref:alpha" + d.row.content[len("Item ref:alpha") : start] + rest
    kept = carried(d.row, edited)
    assert kept is not None
    row = d.row.model_copy(update={"content": edited, "unfurl_json": kept.json(row_sha256="r")})
    own, pages = item_links_write._derive_inputs(dataclasses.replace(d, row=row), PROFILE)
    (made,) = asyncio.run(item_links_write.contribute([own], [pages]))
    assert {a.to_address: a.authority for a in made.links} == {
        "kb://docs/alpha.md": Authority.STRONG,
        "kb://docs/beta.md": Authority.LEAD,
    }


def test_a_preview_reads_pages_quoted_after_a_hidden_passage_as_the_derive_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a dry run, which reads a row as a read serves it, reads the pages quoted
    after a passage that read leaves out as the item's own text: their links would count
    strong there, and the preview would plan other links than the derive it previews."""
    monkeypatch.setattr(
        item_links_write,
        "_CONTRIBUTORS",
        (Contributor("links", ("field:",), _refs, reads_text=True),),
    )
    comment = "<!-- ref:gamma -->"
    d = _derived(f"Item ref:alpha {comment} end", "Page ref:beta")
    at = d.row.content.index(comment)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(comment), "markup_comment", "", at, at + len(comment)
    )
    row = d.row.model_copy(
        update={"hidden_json": hidden_text.spans_json([span], checked=True), "hidden_checked": 1}
    )
    applied = item_links_write._derive_inputs(dataclasses.replace(d, row=row), PROFILE)
    served_row, served = source_profile._as_served(row)
    assert served is not None and comment not in served_row.content
    previewed = item_links_write._derive_inputs(
        dataclasses.replace(d, row=served_row), PROFILE, served=served
    )
    assert previewed[1] is not None and "ref:beta" not in previewed[0].text
    derive, preview = asyncio.run(
        item_links_write.contribute([applied[0], previewed[0]], [applied[1], previewed[1]])
    )
    assert (preview.links, preview.counts) == (derive.links, derive.counts)
    assert {a.to_address: a.authority for a in preview.links} == {
        "kb://docs/alpha.md": Authority.STRONG,
        "kb://docs/beta.md": Authority.LEAD,
    }
    assert preview.counts["untrusted_links"] == 1
