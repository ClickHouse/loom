"""The issues a merged change closes, as the code plane stores and reads them: one `fixes`
link from the change to each issue its description closes, found by Loom's shipped
closing-reference rule (`reference_rules.default_rule("closing_references")`). Pure: no
I/O. The writer and the readers are `server.code.app.closing`.

The rule reads a closing keyword at the start of a line (after blanks or a bullet), before
`#12`, `owner/name#12` or the issue's URL, and reads nothing in a fenced block, a code
span, an HTML comment, a quoted line or after a negation such as "does not close". A bare
`#12` names the change's own repository. A reference to the change's own repository is a
strong link; one to another repository is a lead to that repository's issue, never a
link to this one's issue of the same number, and never one of the change's numbers.

A change at `github://<owner>/<repo>/pull/<n>` (`kinds.github.pull_address`, the
entry's `owner/name` lower-cased, a Forgejo entry's without its host) owns its links
under `code:closing/<change address>`, an address no document has: a knowledge source
that writes the change's document in the same namespace owns, derives and removes its
own rows at the document's address and never these. The asserter is
`extractor:code.closing/closing_references@<version>`; no knowledge source's key holds a
`.`, so none writes under it.
"""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.knowledge.domain import reference_rules
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    LinkAssertion,
    Writer,
    extractor_asserter,
    extractor_versions,
)
from server.knowledge.domain.kinds import github

CLOSING_RULE: Final = "closing_references"
# The asserter's source key: a knowledge source's name matches `SOURCE_NAME_RE` and its id
# is a uuid, neither with a `.`.
CODE_SOURCE_KEY: Final = "code.closing"
OWNER_PREFIX: Final = "code:closing/"
# The rule a same-repository reference is strong under, on each link it states.
TRUST_RULE: Final = "code:closing_same_repository"
# The class every version of the rule writes under, and the writer of its rows.
ASSERTER_CLASS: Final = extractor_versions(CODE_SOURCE_KEY, CLOSING_RULE)
CLOSING_WRITER: Final = Writer(actor="worker:code-pr-closing", source_class="derived")
# The class of a derivation record's digest part that names the rules a change was read by.
DIGEST_CLASS: Final = "closing"
RELATION: Final = "fixes"
REFS_MAX: Final = 20  # not a setting: the distinct closing references one description gives


@dataclass(frozen=True, slots=True)
class ClosingRef:
    """One issue a description closes: its number and canonical address, and whether it
    is the change's own repository's."""

    number: int
    address: str
    same_repository: bool


@functools.cache
def _compiled() -> reference_rules.Compiled:
    return reference_rules.compile(reference_rules.default_rule(CLOSING_RULE))


def asserter() -> str:
    """The asserter of the rule as this build ships it."""
    return extractor_asserter(CODE_SOURCE_KEY, CLOSING_RULE, _compiled().rule.version)


def rules_digest() -> str:
    """16 hex of sha256 over the rule's own digest (its canonical JSON, version included)
    and the trust rule: what a derivation record holds, so a changed rule derives every
    change again."""
    joined = f"{_compiled().digest}\0{TRUST_RULE}"
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _full_name(repository: str) -> str:
    """The entry's `owner/name`, lower-cased: a host-qualified `host/owner/name` (a
    Forgejo entry's) loses its host."""
    return "/".join(repository.strip().lower().split("/")[-2:])


def change_address(repository: str, number: int) -> str:
    """The canonical address of `repository`'s change `number`."""
    return github.pull_address(_full_name(repository), number)


def issue_address(repository: str, number: int) -> str:
    """The canonical address of `repository`'s issue `number`."""
    return github.address(_full_name(repository), number)


def owner_of(change: str) -> str:
    """The owner of the links of the change at the address `change`."""
    return OWNER_PREFIX + change


def change_prefix(repository: str) -> str:
    """What every owner of `repository`'s changes starts with: the key of their records."""
    return owner_of(change_address(repository, 1)).rpartition("/")[0] + "/"


def _number(address: str, repository: str, *, pull: bool) -> int | None:
    found = github.document_id(address, {})
    if found is None or github.is_pull(address) != pull:
        return None
    if f"{found['owner']}/{found['repo']}".lower() != _full_name(repository):
        return None
    return int(found["number"])


def change_number(address: str, repository: str) -> int | None:
    """The number of the change at `address` when it is `repository`'s; None otherwise."""
    return _number(address, repository, pull=True)


def issue_number(address: str, repository: str) -> int | None:
    """The number of the issue at `address` when it is `repository`'s; None otherwise."""
    return _number(address, repository, pull=False)


def closing_refs(body: str, *, repository: str) -> list[ClosingRef]:
    """The issues `body` closes, first-seen and each once, REFS_MAX at most: the rule's
    accepted references, a bare `#N` read as `repository`'s (`owner/name`, a host before
    it dropped), which a repository of one segment leaves unread."""
    full = _full_name(repository)
    owner, slash, name = full.partition("/")
    container = {"owner": owner, "repo": name} if owner and slash and name else {}
    found = reference_rules.match(
        _compiled(),
        reference_rules.prepare(body or ""),
        reference_rules.MatchContext(container=container),
        reference_rules.Budget.for_item(REFS_MAX),
    )
    out: dict[str, ClosingRef] = {}
    for m in found.links:
        # The repository is the address's: a match's container is the context's alone.
        named = github.document_id(m.address, {})
        if named is None:
            continue
        name, number = f"{named['owner']}/{named['repo']}".lower(), int(named["number"])
        ref = ClosingRef(number, github.address(name, number), bool(container) and name == full)
        out.setdefault(ref.address, ref)
    return list(out.values())


def closing_numbers(body: str, *, repository: str) -> list[int]:
    """The sorted numbers of the issues of `repository` that `body` closes: what the
    ledger's `linked_issues` column holds and whose titles join the change's lexemes."""
    return sorted(r.number for r in closing_refs(body, repository=repository) if r.same_repository)


def assertions(change: str, refs: Sequence[ClosingRef]) -> list[LinkAssertion]:
    """The `fixes` link from the change at `change` to each of `refs`: strong under
    TRUST_RULE for the change's own repository's issue, a lead to another's."""
    stated = asserter()
    return [
        LinkAssertion(
            relation=RELATION,
            from_address=change,
            to_address=r.address,
            basis=Basis.STATED,
            authority=Authority.STRONG if r.same_repository else Authority.LEAD,
            asserter=stated,
            authority_rule=TRUST_RULE if r.same_repository else "",
        )
        for r in refs
    ]


__all__ = [
    "ASSERTER_CLASS",
    "CLOSING_RULE",
    "CLOSING_WRITER",
    "CODE_SOURCE_KEY",
    "DIGEST_CLASS",
    "OWNER_PREFIX",
    "REFS_MAX",
    "RELATION",
    "TRUST_RULE",
    "ClosingRef",
    "asserter",
    "assertions",
    "change_address",
    "change_number",
    "change_prefix",
    "closing_numbers",
    "closing_refs",
    "issue_address",
    "issue_number",
    "owner_of",
    "rules_digest",
]
