"""The links a source's profile declares of a stored item
(docs/architecture/links.md#profiles-and-trust): field rules read stored metadata
(`declared`, asserter `field:<name>`), and absolute URLs in the text are `references`
links (`stated`, asserter `stated:text`). Both are link writer contributors: they read
the stored row only, never a fetch, and answer links that carry the trust policy's
authority. Pure: no I/O."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Final
from urllib.parse import unquote

from server.core.keyed_hash import contains_contact
from server.knowledge.domain.addresses import (
    canonical,
    entity_address,
    is_person_address,
    person_address,
)
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Basis,
    Contribution,
    DeriveInput,
    LinkAssertion,
    field_asserter,
)
from server.knowledge.domain.section_split import frontmatter_end, prose_lines
from server.knowledge.domain.source_links import document_addresses
from server.knowledge.domain.source_profile import FIELD_VALUES_MAX, LinkFieldRule
from server.knowledge.domain.trust_policy import decide, origin_of

# not a setting: the URLs one item's text states links to, as md_links.LINKS_MAX
STATED_URLS_MAX: Final = 500
# One character class after a fixed prefix: a scan is linear in the text.
URL_RE: Final = re.compile(r"https?://[^\s<>\"'`()\[\]{}|\\^]+")
# What closes a sentence or Markdown emphasis (`**`, `~~`) after a URL and is not part
# of it. Not `_`, which ends a path segment often enough (`__init__`).
_TRAILING: Final = ".,;:!?*~"
STATED_RULE: Final = "text"
STATED_RELATION: Final = "references"


def _holds_contact(text: str) -> bool:
    """Whether `text` holds a contact as it stands or percent-decoded once: an address
    keeps its query byte for byte, and an email in a query value is most often encoded
    (`?attendee=ada%40example.com`)."""
    return contains_contact(text) or ("%" in text and contains_contact(unquote(text)))


def _values(metadata: Mapping[str, Any], path: str) -> list[Any]:
    """The values at a dotted metadata path: a list's items, flattened once; [] when a
    part is missing."""
    value: Any = metadata
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return []
        value = value[part]
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _target(rule: LinkFieldRule, value: str) -> str:
    """The address a field value names under `rule`. ValueError("contact_in_clear") for a
    value that, in the rule's template, holds a contact, plain or percent-encoded, whatever
    the rule's `to`: the value's own, or one the template forms (`{value}@example.com`).
    An address keeps its value in clear, so no link may carry one.
    ValueError("address_invalid") for a key no entity address takes."""
    filled = rule.template.replace("{value}", value)
    if _holds_contact(filled):  # the value's own contact is still one in the template
        raise ValueError("contact_in_clear")
    if rule.to == "person":
        return person_address(value)
    if rule.to == "entity":
        return entity_address(rule.entity_kind or "", filled)
    return filled


def declared(inp: DeriveInput) -> Contribution:
    """The links the profile's field rules declare of `inp`: one per value of each rule's
    field, at most FIELD_VALUES_MAX, from the item to the value's address (`reverse`: the
    other way). A value that is no text or integer, names no address or holds a contact
    is counted, never asserted, and so are the values past the bound (`values_cut`) and,
    while `person_edges` is off, a value whose address is a person's, whatever the rule's
    `to` (`person_edges_off`)."""
    p = inp.profile.profile
    if not p.link_edges:
        return Contribution()
    counts: Counter[str] = Counter()
    links: list[LinkAssertion] = []
    for rule in p.links:
        auth, entry = decide(p.trust, origin_of(inp, rule=rule.id, field=rule.field))
        values = _values(inp.metadata, rule.field)
        if (cut := len(values) - FIELD_VALUES_MAX) > 0:
            counts["values_cut"] += cut
        for v in values[:FIELD_VALUES_MAX]:
            text = str(v).strip() if isinstance(v, str | int) and not isinstance(v, bool) else ""
            if not text:
                counts["field_value"] += 1
                continue
            try:
                target = _target(rule, text)
            except ValueError as e:
                counts[
                    "contact_dropped" if str(e) == "contact_in_clear" else "address_invalid"
                ] += 1
                continue
            if not p.person_edges and is_person_address(target):
                counts["person_edges_off"] += 1
                continue
            ends = (target, inp.owner_address) if rule.reverse else (inp.owner_address, target)
            links.append(
                LinkAssertion(
                    relation=rule.relation,
                    from_address=ends[0],
                    to_address=ends[1],
                    basis=Basis.DECLARED,
                    authority=auth,
                    asserter=field_asserter(rule.field),
                    attributes=dict(rule.attributes),
                    authority_rule=entry,
                )
            )
    return Contribution(links=tuple(links), counts=dict(counts))


def _forms(address: str, *, bare: bool = False) -> set[str]:
    """The forms one address is told apart by, canonical and without a closing `/`: the
    address and the other stored forms a person may paste of the same document (an edit
    and a view link, `document_addresses`). With `bare`, the form without its query too,
    which names the same item only for the item's own address: two links that differ in
    their query may name two items."""
    typed = address.strip()
    query_less = typed.split("#", 1)[0].split("?", 1)[0]
    out = set()
    for a in document_addresses(typed) or [typed]:
        if a == query_less and a != typed and not bare:
            continue
        try:
            out.add(canonical(a).rstrip("/"))
        except ValueError:
            continue
    return out


def _urls(text: str) -> Iterable[str]:
    """The absolute URLs of `text`'s prose, in text order: fenced code and the
    frontmatter are skipped, and a closing punctuation or emphasis mark is not part of a
    URL."""
    for _, _, line in prose_lines(text, start=frontmatter_end(text)):
        for m in URL_RE.finditer(line):
            yield m.group(0).rstrip(_TRAILING)


def stated(inp: DeriveInput) -> Contribution:
    """One `references` link from `inp` to each address its text states a URL of, at most
    STATED_URLS_MAX, and each address past them counted (`urls_cut`): each form of an
    address (an edit and a view link, with and without a closing `/`) once, and none to
    the item itself. A URL that holds a contact, plain or percent-encoded, in its user,
    path or query, is counted (`contact_dropped`, each address once, as `urls_cut`), never
    asserted, as a field value's is."""
    p = inp.profile.profile
    if not p.link_edges:
        return Contribution()
    counts: Counter[str] = Counter()
    seen = _forms(inp.item.owner_uri, bare=True) | _forms(inp.owner_address, bare=True)
    dropped: set[str] = set()  # the forms of each URL that holds a contact
    links: list[LinkAssertion] = []
    auth, entry = decide(p.trust, origin_of(inp, rule=STATED_RULE, field=""))
    for url in _urls(inp.text):
        try:
            target = canonical(url)
        except ValueError:
            counts["address_invalid"] += 1
            continue
        forms = _forms(target)
        if forms & seen:
            continue  # a form already linked or cut, or the item itself
        if _holds_contact(target):
            # its forms stay unseen, so a later URL of the document without one still links
            if not forms & dropped:
                counts["contact_dropped"] += 1
            dropped |= forms
            continue
        seen |= forms
        if len(links) == STATED_URLS_MAX:
            # each distinct address past the bound once; the scan stays linear in the
            # text, as one that repeats an address already reads it whole
            counts["urls_cut"] += 1
            continue
        links.append(
            LinkAssertion(
                relation=STATED_RELATION,
                from_address=inp.owner_address,
                to_address=target,
                basis=Basis.STATED,
                authority=auth,
                asserter=STATED_ASSERTER,
                authority_rule=entry,
            )
        )
    return Contribution(links=tuple(links), counts=dict(counts))
