"""The issues a merged change closes, as links
(docs/features/code-index/history-and-prs.md#which-changes-close-an-issue).

Loom's shipped closing rule (`closing_references`) reads a merged change's description:
a closing keyword that starts its line, then `#12`, `owner/name#12` or the issue's URL. A
reference inside fenced or inline code, an HTML comment or a quoted line, or after a
negation such as "does not close", names nothing. A bare `#12` names the change's own
repository. Each reference becomes a `fixes` link from the change to the issue, asserted in
the code namespace by the closing extractor and owned by `owner_of(<change address>)`, an
address where no document is written (`document_review.refuse_reserved_address`), so a
source's derive of the change's own document never meets these rows, and a document an
exempt route stored there leaves them as they are (`item_links_write._beside`). A
reference into the change's own repository is strong (the one trust entry); a
reference to another repository's issue is a lead to that issue, never closure of an issue
of this repository. Pure: no I/O.
"""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from server.knowledge.domain import reference_rules, trust_policy
from server.knowledge.domain.item_links import (
    Basis,
    LinkAssertion,
    Writer,
    extractor_asserter,
    extractor_versions,
)
from server.knowledge.domain.kinds import github
from server.knowledge.domain.source_profile import TrustEntry
from server.memory.domain.provenance import source_class_for

CLOSING_RULE: Final = "closing_references"
CLOSING_RELATION: Final = "fixes"
# The asserter's source key. No knowledge source's key equals it: a source's name matches
# `SOURCE_NAME_RE` and its id is a uuid, neither of which holds a '.'.
CODE_SOURCE_KEY: Final = "code.closing"
# The owners of the links and records: an address where no document is written.
OWNER_PREFIX: Final = "code:closing/"
# The class a change's derivation record digests the closing rule under.
CLOSING_CLASS: Final = "closing"
# The class, at EXCERPT, of the record of a change whose links were read from its cut
# excerpt alone: a pass that can read the description again derives it once more.
TEXT_CLASS: Final = "text"
EXCERPT: Final = "excerpt"
# The trust entry that makes a reference into the change's own repository strong, named
# apart from any source profile's trust entry (a rule id holds no ':').
TRUST_ID: Final = "code_closing_same_repository"
CLOSING_WRITER: Final = Writer(
    actor="worker:code-pr-closing", source_class=source_class_for(default="derived")
)
# Every version of the closing extractor: what the code plane writes, retracts and reads.
ASSERTER_CLASS: Final = extractor_versions(CODE_SOURCE_KEY, CLOSING_RULE)
_FIELD: Final = "body"
# not a setting: the issues one change's description is read for, as the ledger held them
_REFS_MAX: Final = 20


@dataclass(frozen=True, slots=True)
class ClosingRef:
    """One issue a change's description closes."""

    full_name: str  # the issue's repository, `owner/name` lower-cased
    number: int
    address: str  # the issue's address
    same_repository: bool  # the issue is the change's own repository's


def asserter(version: int) -> str:
    """`extractor:code.closing/closing_references@<version>`."""
    return extractor_asserter(CODE_SOURCE_KEY, CLOSING_RULE, version)


def owner_of(change_address: str) -> str:
    """The owner of a change's closing links and of its derivation record."""
    return OWNER_PREFIX + change_address


def change_address(repository: str, number: int) -> str:
    """The address of change `number` of `repository` (`owner/name`, any case)."""
    return github.pull_address(repository.lower(), number)


def issue_address(repository: str, number: int) -> str:
    """The address of issue `number` of `repository` (`owner/name`, any case)."""
    return github.address(repository.lower(), number)


def closable(repository: str) -> bool:
    """Whether `repository` names its owner (`owner/name`, or `host/owner/name` off
    GitHub), so its changes' and issues' addresses name it: closure is written and read
    for such an entry alone, never for one with a bare name."""
    parts = repository.split("/")
    return len(parts) > 1 and all(parts)


def _prefix(address: str) -> str:
    """`address` up to its number."""
    return address.rpartition("/")[0] + "/"


def change_prefix(repository: str) -> str:
    """What every owner of `repository`'s changes starts with:
    `code:closing/github://<owner>/<name>/pull/`."""
    return owner_of(_prefix(change_address(repository, 1)))


def numbers_in(addresses: Iterable[str], repository: str, *, changes: bool) -> set[int]:
    """The numbers of `repository`'s changes (`changes`), else of its issues, that
    `addresses` name."""
    prefix = _prefix(change_address(repository, 1) if changes else issue_address(repository, 1))
    return {
        int(rest)
        for a in addresses
        if a.startswith(prefix) and (rest := a[len(prefix) :]).isascii() and rest.isdigit()
    }


@functools.cache
def _compiled() -> reference_rules.Compiled:
    return reference_rules.compile(reference_rules.default_rule(CLOSING_RULE))


def rules_digest() -> str:
    """16 hex of SHA-256 over the closing rule as compiled and the trust entry: a new
    rule version or trust rule makes every change's record behind, and the catch-up
    derives each again."""
    return hashlib.sha256(f"{_compiled().digest}\n{TRUST_ID}".encode()).hexdigest()[:16]


def record_digests(*, excerpt: bool = False) -> dict[str, str]:
    """The classes of a change's derivation record: the closing rule's digest, and
    TEXT_CLASS when its links were read from a cut excerpt alone (`excerpt`)."""
    return {CLOSING_CLASS: rules_digest()} | ({TEXT_CLASS: EXCERPT} if excerpt else {})


def closing_refs(body: str, *, repository: str) -> list[ClosingRef]:
    """The issues `body`, a change's description without its Loom decisions block,
    closes: the shipped closing rule's link matches, a bare `#N` in `repository`, in text
    order, each issue once, at most `_REFS_MAX`."""
    own = repository.lower()
    owner, _, name = own.partition("/")
    found = reference_rules.match(
        _compiled(),
        reference_rules.prepare(body),
        reference_rules.MatchContext(container={"owner": owner, "repo": name}),
        reference_rules.Budget.for_item(_REFS_MAX),
    )
    return [
        ClosingRef(m.container, number, issue_address(m.container, number), m.container == own)
        for m in found.links
        if (number := int(m.captures["number"]))
    ]


def closing_numbers(body: str, *, repository: str) -> list[int]:
    """The numbers of `repository`'s issues `body` closes, sorted: what the ledger's
    `linked_issues` column holds and whose titles join the change's lexemes."""
    return sorted(
        {r.number for r in closing_refs(body, repository=repository) if r.same_repository}
    )


def trust(repository: str) -> tuple[TrustEntry, ...]:
    """The one trust entry: a reference whose issue is `repository`'s is strong."""
    issues = _prefix(issue_address(repository, 1))
    return (
        TrustEntry(id=TRUST_ID, rule=CLOSING_RULE, field=_FIELD, container=issues, author=None),
    )


def assertions(
    change: str, refs: Sequence[ClosingRef], *, repository: str, author: str
) -> list[LinkAssertion]:
    """A `fixes` link from the change at `change` to each issue of `refs`, stated in its
    description. The trust policy reads the issue's address as the origin's container, so a
    link into `repository` is strong and any other a lead."""
    policy = trust(repository)
    version = _compiled().rule.version
    out = []
    for r in refs:
        origin = trust_policy.Origin(
            rule=CLOSING_RULE, field=_FIELD, container=r.address, author=author.casefold()
        )
        authority, rule_id = trust_policy.decide(policy, origin)
        out.append(
            LinkAssertion(
                relation=CLOSING_RELATION,
                from_address=change,
                to_address=r.address,
                basis=Basis.STATED,
                authority=authority,
                asserter=asserter(version),
                authority_rule=rule_id,
            )
        )
    return out


__all__ = [
    "ASSERTER_CLASS",
    "CLOSING_CLASS",
    "CLOSING_RELATION",
    "CLOSING_RULE",
    "CLOSING_WRITER",
    "CODE_SOURCE_KEY",
    "EXCERPT",
    "OWNER_PREFIX",
    "TEXT_CLASS",
    "TRUST_ID",
    "ClosingRef",
    "assertions",
    "asserter",
    "change_address",
    "change_prefix",
    "closable",
    "closing_numbers",
    "closing_refs",
    "issue_address",
    "numbers_in",
    "owner_of",
    "record_digests",
    "rules_digest",
    "trust",
]
