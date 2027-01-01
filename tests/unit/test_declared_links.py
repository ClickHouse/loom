"""The links a source's profile declares of a stored item, and the URLs its text states.
A defect these fail on: two forms of one URL stated as two links, an item linked to
itself, a URL in fenced code or the frontmatter stated, a URL that keeps the Markdown
emphasis closing it, a contact in a person field or in a URL written as a link, plain or
percent-encoded, a contact URL counted again each time the text repeats it, a link to a
person written while person edges are off, whatever the rule's `to`, a field's values
cut past their bound with no count, a URL past the address bound linked, or dropped
with no count, a scan that is not linear in the text, and a metadata field named `text`
sharing an asserter with the links the text states."""

from __future__ import annotations

import signal
import time
from typing import Any

import pytest

from server.knowledge.domain import source_fields
from server.knowledge.domain.addresses import ADDRESS_CHARS_MAX
from server.knowledge.domain.declared_links import STATED_URLS_MAX, declared, stated
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    Contribution,
    DeriveInput,
    ItemRef,
    LinkAssertion,
    owned_key,
)
from server.knowledge.domain.source_profile import (
    FIELD_VALUES_MAX,
    SourceProfile,
    StoredProfile,
)
from tests.fixtures.links.adversarial_re2 import SIZE, inputs
from tests.unit.code_fixtures import assert_linear, untraced

OWNER = "https://tracker.example.com/acme/41"
CHANGE = "https://code.example.com/acme/app/changes/9"


def _input(text: str = "", metadata: dict[str, Any] | None = None, **profile: Any) -> DeriveInput:
    return DeriveInput(
        item=ItemRef("acme", "eng", OWNER, 1, "tickets"),
        owner_address=OWNER,
        title="",
        text=text,
        tags=(),
        metadata=metadata or {},
        profile=StoredProfile(SourceProfile.model_validate(profile)),
        writer_is_sync=True,
    )


def _ends(links: tuple[LinkAssertion, ...]) -> list[tuple[str, str, str]]:
    return [(a.relation, a.from_address, a.to_address) for a in links]


def test_ticket_citing_a_change_url_gets_one_reference_link() -> None:
    text = f"Fixed by {CHANGE}.\nSee also {CHANGE}/ and {CHANGE}#files, then <{CHANGE}>."
    got = stated(_input(text))
    assert _ends(got.links) == [("references", OWNER, CHANGE)]
    (link,) = got.links
    assert (link.basis, link.authority, link.asserter) == (
        Basis.STATED,
        Authority.LEAD,
        "stated:text",
    )


def test_an_edit_and_a_view_link_of_one_document_are_one_link() -> None:
    base = "https://docs.google.com/document/d/abc123"
    got = stated(_input(f"{base}/edit?usp=sharing and {base}/view"))
    assert len(got.links) == 1


def test_two_links_that_differ_in_their_query_are_two_links() -> None:
    got = stated(_input("https://wiki.example.com/page?id=1 https://wiki.example.com/page?id=2"))
    assert len(got.links) == 2


def test_self_reference_is_no_assertion() -> None:
    assert stated(_input(f"This is {OWNER} and {OWNER}/ and {OWNER}#comment-3")).links == ()


def test_fenced_code_and_frontmatter_urls_are_not_links() -> None:
    text = f"---\nsource: {CHANGE}/1\n---\nbody\n```\ncurl {CHANGE}/2\n```\nsee {CHANGE}/3\n"
    assert _ends(stated(_input(text)).links) == [("references", OWNER, f"{CHANGE}/3")]


@pytest.mark.parametrize("text", [f"**See {CHANGE}**", f"~~{CHANGE}~~.", f"*{CHANGE}*,"])
def test_a_url_in_markdown_emphasis_ends_before_its_marks(text: str) -> None:
    assert _ends(stated(_input(text)).links) == [("references", OWNER, CHANGE)]


def test_stated_links_stop_at_their_bound_and_count_each_address_past_it() -> None:
    urls = [f"https://wiki.example.com/p/{i}" for i in range(STATED_URLS_MAX + 2)]
    got = stated(_input(" ".join([*urls, urls[-1], f"{urls[-1]}/"])))
    assert len(got.links) == STATED_URLS_MAX and got.counts == {"urls_cut": 2}


def test_a_url_longer_than_an_address_is_counted_and_not_linked() -> None:
    """Fails when a URL past the address bound is linked, dropped with no count, or
    counted once for the two places the text states it."""
    long_url = "https://wiki.example.com/" + "a" * ADDRESS_CHARS_MAX
    got = stated(_input(f"{long_url} then {CHANGE} and {long_url} again"))
    assert _ends(got.links) == [("references", OWNER, CHANGE)]
    assert got.counts == {"address_invalid": 2}


def test_link_edges_off_writes_no_link() -> None:
    rule = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}
    off = _input(f"see {CHANGE}", {"fixed_by": CHANGE}, link_edges=False, links=[rule])
    assert stated(off).links == () and declared(off).links == ()


def test_field_rule_reverse_and_template() -> None:
    rules = [
        {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by", "reverse": True},
        {
            "id": "parent",
            "field": "refs.parent",
            "relation": "child_of",
            "template": "https://tracker.example.com/acme/{value}",
            "attributes": {"via": "field"},
        },
    ]
    metadata = {"fixed_by": [CHANGE, "", 7.5, None], "refs": {"parent": [40, "39"]}}
    got = declared(_input(metadata=metadata, links=rules))
    assert _ends(got.links) == [
        ("fixed_by", CHANGE, OWNER),
        ("child_of", OWNER, "https://tracker.example.com/acme/40"),
        ("child_of", OWNER, "https://tracker.example.com/acme/39"),
    ]
    assert [a.asserter for a in got.links] == [
        "field:fixed_by",
        "field:refs.parent",
        "field:refs.parent",
    ]
    assert got.links[1].attributes == {"via": "field"}
    assert got.counts == {"field_value": 3}


def test_entity_rule() -> None:
    rule = {
        "id": "team",
        "field": "team",
        "relation": "member_of",
        "to": "entity",
        "entity_kind": "team",
    }
    got = declared(_input(metadata={"team": "Platform"}, links=[rule]))
    assert _ends(got.links) == [("member_of", OWNER, "entity:team/Platform")]


def test_person_rule_needs_person_edges() -> None:
    rule = {"id": "owner", "field": "assignee", "relation": "references", "to": "person"}
    off = declared(_input(metadata={"assignee": "Ada"}, links=[rule]))
    assert off.links == () and off.counts == {"person_edges_off": 1}
    on = declared(_input(metadata={"assignee": "Ada"}, links=[rule], person_edges=True))
    assert _ends(on.links) == [("references", OWNER, "entity:person/ada")]


@pytest.mark.parametrize(
    ("rule", "value"),
    [
        ({"to": "entity", "entity_kind": "person"}, "Ada"),
        ({"template": "Entity:Person/{value}"}, "Ada"),
        ({}, "entity:person/ada"),
    ],
)
def test_any_rule_naming_a_person_needs_person_edges(rule: dict[str, Any], value: str) -> None:
    """A person end however the rule spells it: an entity rule of kind `person`, an
    address template, or a value that is a person's address."""
    rule = {"id": "owner", "field": "assignee", "relation": "references", **rule}
    off = declared(_input(metadata={"assignee": value}, links=[rule]))
    assert off.links == () and off.counts == {"person_edges_off": 1}
    on = declared(_input(metadata={"assignee": value}, links=[rule], person_edges=True))
    assert [a.to_address.lower() for a in on.links] == ["entity:person/ada"]


def test_person_rule_drops_a_contact() -> None:
    rule = {"id": "owner", "field": "assignee", "relation": "references", "to": "person"}
    got = declared(
        _input(metadata={"assignee": "Ada@Example.com"}, links=[rule], person_edges=True)
    )
    assert got.links == () and got.counts == {"contact_dropped": 1}


def test_address_rule_drops_a_contact() -> None:
    rule = {"id": "reporter", "field": "reporter", "relation": "references"}
    held = ["ada@example.com", "<Bo@Example.com>", "ada%40example.com"]
    got = declared(_input(metadata={"reporter": held}, links=[rule]))
    assert got.links == () and got.counts == {"contact_dropped": 3}
    # A value that holds none, filled into a template that makes one.
    mailbox = {**rule, "template": "{value}@example.com"}
    formed = declared(_input(metadata={"reporter": "ada"}, links=[mailbox]))
    assert formed.links == () and formed.counts == {"contact_dropped": 1}


def test_a_url_that_holds_a_contact_is_dropped() -> None:
    text = (
        "Booked via https://cal.example.com/?to=ada@example.com and "
        "https://example.com/u/Bo@Example.com/, profile https://ada@example.com/p, "
        "invite https://cal.example.com/event?attendee=ada%40example.com, "
        "then https://wiki.example.com/page"
    )
    got = stated(_input(text))
    assert _ends(got.links) == [("references", OWNER, "https://wiki.example.com/page")]
    assert got.counts == {"contact_dropped": 4}


def test_a_url_that_holds_a_contact_is_counted_once_an_address() -> None:
    """As `urls_cut` counts: a repeated contact URL is one address. Its forms stay
    unseen, so the document's clean link still links."""
    doc = "https://docs.google.com/document/d/abc123"
    repeated = [f"{doc}/edit?invite=ada@example.com"] * 100
    got = stated(_input(" ".join([*repeated, "https://cal.example.com/?to=bo@example.com"])))
    assert got.links == () and got.counts == {"contact_dropped": 2}
    got = stated(_input(" ".join([*repeated, f"{doc}/view"])))
    assert _ends(got.links) == [("references", OWNER, f"{doc}/view")]
    assert got.counts == {"contact_dropped": 1}


def test_a_version_pinned_after_an_at_sign_reads_as_a_contact() -> None:
    """The contact rule is deliberately broad: `pkg@1.2.3` in a path is dropped too."""
    got = stated(_input("Load https://cdn.example.com/npm/pkg@1.2.3/dist/app.js"))
    assert got.links == () and got.counts == {"contact_dropped": 1}


def test_field_values_past_their_bound_are_counted() -> None:
    rule = {
        "id": "parent",
        "field": "parent",
        "relation": "references",
        "template": "https://tracker.example.com/acme/{value}",
    }
    values = list(range(FIELD_VALUES_MAX + 50))
    got = declared(_input(metadata={"parent": values}, links=[rule]))
    assert len(got.links) == FIELD_VALUES_MAX and got.counts == {"values_cut": 50}


def test_a_trusted_rule_is_strong_with_its_entry() -> None:
    rule = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}
    trust = [{"id": "own", "rule": "fixed_by"}, {"id": "ada", "author": "ADA"}]
    got = declared(_input(metadata={"fixed_by": CHANGE}, links=[rule], trust=trust))
    assert [(a.authority, a.authority_rule) for a in got.links] == [(Authority.STRONG, "own")]
    by_author = stated(_input(f"see {CHANGE}", {source_fields.AUTHOR_KEY: "ada"}, trust=trust))
    assert [(a.authority, a.authority_rule) for a in by_author.links] == [(Authority.STRONG, "ada")]


def test_field_text_and_stated_text_are_two_rows() -> None:
    rule = {"id": "cites", "field": "text", "relation": "references"}
    inp = _input(f"see {CHANGE}", {"text": CHANGE}, links=[rule])
    links = [*declared(inp).links, *stated(inp).links]
    assert sorted(a.asserter for a in links) == ["field:text", "stated:text"]
    assert len({owned_key(a, "acme") for a in links}) == 2


# Far longer than a linear scan of a mebibyte takes on a loaded runner; a pattern that
# backtracks would otherwise hang the job instead of failing the case.
_CAP_S = 60.0


def _timed_out(signum: int, frame: object) -> None:
    raise TimeoutError(f"one scan took over {_CAP_S}s")


def _scan(text: str) -> tuple[Contribution, float]:
    """The links `text` states and this process's CPU seconds for the one read of them,
    which is stopped past `_CAP_S`."""
    inp = _input(text)
    previous = signal.signal(signal.SIGALRM, _timed_out)
    try:
        signal.setitimer(signal.ITIMER_REAL, _CAP_S)
        started = time.process_time()
        got = stated(inp)
        return got, time.process_time() - started
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_contact_check_is_linear_over_long_urls() -> None:
    """Every URL at the address bound, each with an `@` that names no contact: a contact
    search that backtracks over a URL's leading run reads each one quadratically. A bound
    in CPU seconds, timed untraced: this cost grows with a URL's length, which a ratio
    over the text's size does not see."""
    url = "https://example.com/{:04d}/" + "a" * 2_000 + "@"
    n = SIZE // len(url)
    text = " ".join(url.format(i) for i in range(n))
    with untraced():
        got, spent = _scan(text)
    assert spent < 1.0
    assert len(got.links) == STATED_URLS_MAX and got.counts == {"urls_cut": n - STATED_URLS_MAX}


def _distinct(url: str) -> str:
    """`SIZE` characters of `url` formatted with each number from 0, one to a word."""
    return "".join(url.format(i) + " " for i in range(SIZE // len(url) + 1))[:SIZE]


# The adversarial inputs, one URL as long as the text, and short URLs that are each
# another address: a set of the addresses read so far that is copied at each URL costs
# the square of their number. The first fills the linked and cut addresses, the second
# the ones dropped for a contact.
_SCANNED = {
    **inputs(),
    "one_url": "https://" + "a" * (SIZE - 8),
    "distinct_urls": _distinct("https://w.example/{:07d}"),
    "distinct_contact_urls": _distinct("https://w.example/{:07d}?to=a@b.example"),
}


@pytest.mark.parametrize("name", sorted(_SCANNED))
def test_url_scan_is_linear_on_1_mib_adversarial_input(name: str) -> None:
    """Fails when a mebibyte costs at least 8 times its first quarter to scan, and at
    least 50 ms. No bound in seconds: an input of 200,000 short lines is read a line at
    a time, which takes several times as long on a slow runner as on a fast one."""
    text = _SCANNED[name]
    assert len(text) == SIZE
    assert_linear(lambda n: _scan(text[:n])[1], SIZE // 4, SIZE, floor=0.05)
