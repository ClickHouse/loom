"""The keep-out content test: a synced document a person erasure erased whole stays out of
later syncs while a version of it writes one of the person's forms (an email, a login, a
mention, a name), and is stored again once a version writes none
(docs/architecture/speaker-erasure.md#upstream-ids-forms-and-change-history). Pure: no I/O.

A form is hashed with `person_hash(org, "form", f)` and a name as `title_token_hash` of
its words, so an entry holds no clear form. A text is read for every form at once:
`form_hashes` hashes each identifier-shaped token and each run of up to MAX_NGRAM words,
one at a time, and the version is held at the first that is a hash an entry stores.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from server.core.keyed_hash import CONTACT_RE
from server.core.listed_names import quoted_names
from server.erasure.domain.person_hash import (
    MAX_NGRAM,
    normalize_form,
    person_hash,
    run_hashes,
    title_token_hash,
    title_token_sequences,
)
from server.erasure.domain.speaker_match import CODE_HOST_KIND, SuppressionEntry

# The migration whose build first reads an entry's upstream ids, added addresses, forms
# and unit addresses, and a namespace's keep-out bound from `erasure_keep_out_max_entries`.
# Until every live process runs it, a bound above KEEP_OUT_BEFORE_GATE is refused at save
# (`server.insights.app.setting_gates`): an older build reads such a list as unreadable.
KEEP_OUT_UIDS_MIGRATION = 296  # not a setting: the number of the migration
# The most active entries a build before KEEP_OUT_UIDS_MIGRATION reads in one namespace.
KEEP_OUT_BEFORE_GATE = 10_000  # not a setting: the bound of the previous release
# How a text writes one of the person's forms: an identifier (an email, a login, `@` and a
# login or chat member id, a raw mention), a mention of a display name, or a name's words.
FormKind = Literal["identifier", "display_name", "name"]

# The refusals of a one-document Remove (`erasure.suppressions_remove` with `address`),
# the same words on every surface; each removes nothing.
LINK_AMBIGUOUS = (
    "This link resolves to more than one address: {addresses}. Give one of them as the address."
)
# LINK_AMBIGUOUS for addresses that cannot be listed together (`quoted_names`).
LINK_AMBIGUOUS_COUNTED = (
    "This link resolves to {count} addresses, too long to list here. Give one of them as the "
    "address."
)
NOT_KEPT_OUT = "Entry {entry_id} does not keep this address out."
ADDRESS_KEEPS_UNITS = (
    "This entry keeps only the erased person's words out of this document; removing the "
    "entry lets them back."
)
CONFIRM_IS_ENTRY_ID = (
    "A one-document Remove is confirmed with the document's address, not the entry id: "
    "send the address as confirm. Nothing was removed."
)
# What a listed entry written in a namespace its preview did not search says beside it.
LIMITED_LINE = (
    "This entry keeps the person out only of the documents added to its erasure from this "
    "namespace; on its own it keeps none of their other turns here out."
)

# A chat's unrendered mention of an account, `<@U024BE7LH>` or `<@U024BE7LH|ana>`.
_RAW_MENTION = re.compile(r"<@([\w.-]+)(?:\|[^>]*)?>")
# An `@` that starts a mention: not inside an email, a raw mention or another word.
_MENTION_AT = re.compile(r"(?<![\w.+<-])@(?=\w)")
_LOGIN = re.compile(r"\w(?:[\w.-]*\w)?")
_WORD = re.compile(r"\w+")


@dataclass(frozen=True, slots=True)
class Identifiers:
    """A person's identifiers as stored texts write them."""

    emails: Sequence[str] = ()
    # Upstream ids, each `<kind>:<id>`. Only a code-host login is a form, one of digits
    # written only as an account mention; a user id (GitHub's `id:<n>`, a tracker or wiki
    # id) names no one in a text.
    upstream_ids: Sequence[str] = ()
    # A chat member id -> the display names its mentions render as.
    member_ids: Mapping[str, Sequence[str]] = field(default_factory=dict)


def link_ambiguous(addresses: Sequence[str]) -> str:
    """The `link_ambiguous` refusal naming `addresses`, each quoted (`quoted_names`): a
    failed request's ledger row keeps the message with quoted text removed, so a document's
    address, which can carry the erased person's name, never lands there. Their count when
    they cannot be listed together."""
    listed = quoted_names(addresses)
    if listed is None:
        return LINK_AMBIGUOUS_COUNTED.format(count=len(addresses))
    return LINK_AMBIGUOUS.format(addresses=listed)


def _split(identifiers: Identifiers, names: Sequence[str]) -> tuple[list[str], list[str]]:
    """(identifier forms, names), each in the order given, a repeat or a blank dropped."""
    forms = [e.strip() for e in identifiers.emails]
    for uid in identifiers.upstream_ids:
        kind, _, ident = uid.partition(":")
        ident = ident.strip()
        if kind != CODE_HOST_KIND or ":" in ident:
            continue  # a user id, which no text names an account by; no login holds a `:`
        forms += [f"<@{ident}>"] if ident.isdigit() else [ident, f"@{ident}"]
    for member, display in identifiers.member_ids.items():
        forms += [f"@{d}" for d in display] + [f"@{member}", f"<@{member}>"]
    return _distinct(forms), _distinct(names)


def _distinct(values: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for v in values:
        if v.strip():
            seen.setdefault(v.strip(), None)
    return list(seen)


def forms_of(identifiers: Identifiers, names: Sequence[str]) -> tuple[str, ...]:
    """Every form a search for the person reads, each once, emails then ids then names: an
    email or code-host login as written; a chat member id as `@` and each display name,
    `@` and the id, and its raw mention; a login of digits only as its raw mention, since
    the bare number names no account in a text, and a user id not at all; each name
    given."""
    forms, given = _split(identifiers, names)
    return (*forms, *given)


def form_kinds(org: str, identifiers: Identifiers, names: Sequence[str]) -> dict[str, FormKind]:
    """`form_sha256` with how each form writes the person: a name's run hash as `name`, `@`
    and a display name as `display_name`, every other form as `identifier`. A display
    name that hashes as an identifier form does (`@octo-ana`, the login `octo-ana`'s
    mention) is that identifier."""

    def hashed(written: Iterable[str], kind: FormKind) -> dict[str, FormKind]:
        return {person_hash(org, "form", f): kind for f in written if normalize_form(f)}

    bare = Identifiers(
        identifiers.emails, identifiers.upstream_ids, dict.fromkeys(identifiers.member_ids, ())
    )
    forms, given = _split(bare, names)
    shown = _distinct(f"@{d}" for display in identifiers.member_ids.values() for d in display)
    runs: dict[str, FormKind] = {
        title_token_hash(org, t): "name" for t in title_token_sequences(given, ())
    }
    return runs | hashed(shown, "display_name") | hashed(forms, "identifier")


def form_sha256(org: str, identifiers: Identifiers, names: Sequence[str]) -> frozenset[str]:
    """What an entry stores of the person's forms: `person_hash(org, "form", f)` of each
    identifier form and the run hash of each name's words (a name too short to search
    for, as `title_token_sequences` judges it, adds none)."""
    return frozenset(form_kinds(org, identifiers, names))


def _mention_runs(text: str, at: int) -> Iterable[str]:
    """`@` and each run of 1 to MAX_NGRAM words that starts right after the `@` at `at`."""
    words: list[str] = []
    for m in _WORD.finditer(text, at + 1):
        if not words and m.start() != at + 1:
            return
        words.append(m.group())
        yield "@" + " ".join(words)
        if len(words) == MAX_NGRAM:
            return


def _text_forms(text: str) -> Iterator[str]:
    """Every identifier-shaped token of `text`, as often as it is written: each email, raw
    mention, mention (`@` and up to MAX_NGRAM words) and login-shaped token."""
    yield from (m.group() for m in CONTACT_RE.finditer(text))
    yield from (f"<@{m.group(1)}>" for m in _RAW_MENTION.finditer(text))
    for m in _MENTION_AT.finditer(text):
        yield from _mention_runs(text, m.start())
    yield from (m.group() for m in _LOGIN.finditer(text))


def form_hashes(org: str, text: str) -> Iterator[str]:
    """The hash of every form `text` may write the person by: each identifier-shaped token
    as `person_hash(org, "form", ...)` hashes it, then each run of up to MAX_NGRAM words as
    a name's run hash (`run_hashes`). Lazy and unsorted, so a test stops at its first hit
    and a long text is never held as a set of hashes."""
    for f in _text_forms(text):
        if normalize_form(f):
            yield person_hash(org, "form", f)
    yield from run_hashes(org, text)


def _erased(
    entries: Iterable[SuppressionEntry], address_sha256: str
) -> tuple[list[SuppressionEntry], frozenset[str]]:
    """Those of `entries` that erased the document at `address_sha256` whole and hold a
    form, in their order, and every form they hold."""
    erased = [e for e in entries if address_sha256 in e.added and e.forms]
    return erased, frozenset().union(*(e.forms for e in erased))


def holders(
    org: str, entries: Iterable[SuppressionEntry], address_sha256: str, title: str, text: str
) -> tuple[SuppressionEntry, ...]:
    """Those of `entries` that keep this version of the document at `address_sha256` out,
    in their order: each erased the document whole, and the title or text writes one of
    its forms. The text is hashed once for every such entry, until each holds a form it
    writes; a document no entry erased whole is never read."""
    erased, forms = _erased(entries, address_sha256)
    if not erased:
        return ()
    found: set[int] = set()
    for h in form_hashes(org, f"{title}\n{text}"):
        if h in forms:
            found.update(i for i, e in enumerate(erased) if h in e.forms)
            if len(found) == len(erased):
                break
    return tuple(e for i, e in enumerate(erased) if i in found)


def version_held(
    org: str, entries: Iterable[SuppressionEntry], address_sha256: str, title: str, text: str
) -> SuppressionEntry | None:
    """The first of `entries` that keeps this version of the document at `address_sha256`
    out, else None: it erased the document whole and the title or text writes one of its
    forms. The text is hashed once for every such entry, until the first form one of them
    holds; a document no entry erased whole is never read."""
    erased, forms = _erased(entries, address_sha256)
    if not erased:
        return None
    hit = next((h for h in form_hashes(org, f"{title}\n{text}") if h in forms), None)
    return None if hit is None else next(e for e in erased if hit in e.forms)


__all__ = [
    "ADDRESS_KEEPS_UNITS",
    "CONFIRM_IS_ENTRY_ID",
    "KEEP_OUT_BEFORE_GATE",
    "KEEP_OUT_UIDS_MIGRATION",
    "LIMITED_LINE",
    "LINK_AMBIGUOUS",
    "LINK_AMBIGUOUS_COUNTED",
    "NOT_KEPT_OUT",
    "FormKind",
    "Identifiers",
    "form_hashes",
    "form_kinds",
    "form_sha256",
    "forms_of",
    "holders",
    "link_ambiguous",
    "version_held",
]
