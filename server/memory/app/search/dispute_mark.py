"""Whether a definition a read served is disputed, and the other claims of its name.

A served definition is compared with the other live namespace-wide definitions of the
namespace the read addresses, by the read `memory.definitions.disputes` makes
(`disputes_holding`), for the keys this response served. Nothing is stored: the mark is
derived at each response, a later page's when that page is served. A search marks its
hits (`read_marks`, `apply_marks`); a read that lists rows marks the rows it serves
(`row_marks`, `marked`).

A definition reads `none` only on proof: the revision served is the claim that was
compared and the namespace's definitions were all located. Every other outcome is
`unknown`.

A search that keeps reviewed rows only serves another claim's body only when a person
other than its writer attested the claim's current content; any other claim is listed
without its body and the object reads `incomplete`. A stack whose recent section
withholds `medium` rows lists no other claim labelled `medium`, as its recent entries
list no such row, and the object reads `incomplete` (`without_medium_claims`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from server.core import cut_deadline
from server.core.datetimes import naive_utc_now
from server.identity.app.request_scope import request_scope
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit

# The module, not its names: it imports this package, which may be loading it.
from server.memory.app import definition_disputes, read_receipts
from server.memory.domain import recheck
from server.memory.domain.copy_rules import verified_by_another
from server.memory.domain.definition_disputes import (
    ALLOWED,
    ALTERNATIVES,
    BOTH_STAND,
    SUSPECTED,
    Claim,
    State,
)
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.memory_types import DEFINITION, is_namespace_definition
from server.memory.domain.search_types import is_shared_row
from server.memory.domain.use_guidance import (
    DISPUTE_NAMES,
    OTHER_BODY_CHARS,
    OTHER_CLAIMS,
    RESPONSE_BODIES,
    DefinitionDisputeDetail,
    Dispute,
    OtherClaim,
    UseGuidance,
    with_dispute,
)
from server.memory.store.rows import MemoryRow
from server.observability import degradations

if TYPE_CHECKING:
    from server.memory.app.definition_disputes import KeyDisputes

log = logging.getLogger(__name__)

_NAMESPACE_WIDE = ("-", "-", "-")
# The deadline of a response's guidance reads, the mark among them. A mark that misses
# it reads `unknown`. A listing under its caller's cut gives the mark less (`row_marks`).
# not a setting: a share of one read's time, kept well under a search's own deadline
MARK_TIMEOUT_S = 0.2


@dataclass(frozen=True)
class Mark:
    """What one served definition's guidance says about its dispute."""

    dispute: Dispute
    detail: DefinitionDisputeDetail | None = None
    # The heads of the other claims `detail` lists: rows this read served.
    heads: tuple[MemoryRow, ...] = ()


@dataclass(frozen=True)
class _Served:
    """One definition a response served: its key, the search hit that served it (None
    for a row a listing read) and the version of the head whose body it served."""

    key: str
    hit: _MemorySearchHit | None
    version: int | None


def _copy(hit: _MemorySearchHit) -> bool:
    return bool(hit.governed) or is_shared_row(hit)


def _definition_hit(input: MemorySearchInput, hit: _MemorySearchHit) -> bool:
    """Whether `hit` is a definition the namespace compares: a whole fact row of the
    addressed namespace, governed, shared or saved for the whole namespace."""
    return (
        hit.source in ("fact", "anchor")
        and hit._row_chunk is None
        and not hit._chunk_typed
        and hit.memory_type == DEFINITION
        and hit.memory_key.startswith(DEFINITION_KEY_PREFIX)
        and (hit.namespace or input.namespace) == input.namespace
        and (_copy(hit) or hit._row_identity == _NAMESPACE_WIDE)
    )


async def read_marks(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    served_versions: dict[int, int],
    *,
    timeout_s: float,
    reviewed_only: bool = False,
) -> dict[int, Mark]:
    """The mark of each definition hit, by its index in `hits`; a hit with none reads
    `unknown`. `served_versions` holds, by index, the version of the head whose body a
    hit served. Never raises: a failed or late read marks nothing and notes it. No
    statement runs for a search that served no definition hit, nor for a token narrowed
    to one user or session, which is shown no other claim. `reviewed_only` is set for a
    page of a search that kept reviewed rows only, whatever the page's own call sends:
    the marks then carry no body of a claim whose review is not confirmed, as under
    `input.reviewed_only`."""
    wanted = {
        i: _Served(hit.memory_key, hit, served_versions.get(i))
        for i, hit in enumerate(hits)
        if _definition_hit(input, hit) and (_copy(hit) or i in served_versions)
    }
    return await _marks_of(
        input.org,
        input.namespace,
        wanted,
        timeout_s=timeout_s,
        reviewed_only=input.reviewed_only or reviewed_only,
    )


def _definition_row(namespace: str, row: Mapping[str, Any]) -> bool:
    """Whether `row`, a row a listing read, is a definition `namespace` compares: saved
    for the whole of that namespace under a definition key, at a version the read holds."""
    return (
        is_namespace_definition(row)
        and str(row.get("memory_key") or "").startswith(DEFINITION_KEY_PREFIX)
        and row.get("namespace") == namespace
        and row.get("version") is not None
    )


async def row_marks(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
) -> list[Mark | None]:
    """The mark of each row a listing read, aligned with `rows`; None for a row that
    reads `unknown`. `namespace` is the one the read addresses, '' for a read that
    addresses none: a row is compared when it is a definition saved for the whole of
    that namespace, and it is its claim at the version the listing read. A row of
    another namespace, a definition saved for one agent, user or session and every row
    of a read that addresses no namespace have no mark. As `read_marks`: never raises,
    and no statement runs for a listing with no such row or for a narrowed token. Under
    a caller's cut (`cut_deadline`: a code answer's lessons read, a section of a pack
    with a deadline) the comparison takes at most half of what is left, since past the
    cut the listing answers nothing at all; with none left it reads nothing. The bodies
    one comparison may carry are counted over `rows`: an answer made of several
    comparisons (a pack's two, a code answer's one for each file read) carries as many
    for each."""
    wanted = {
        # a UInt64 can reach a row as text
        i: _Served(str(row["memory_key"]), None, int(row["version"]))
        for i, row in enumerate(rows)
        if namespace and _definition_row(namespace, row)
    }
    timeout_s = min(MARK_TIMEOUT_S, cut_deadline.left_s() / 2)
    marks = await _marks_of(org, namespace, wanted, timeout_s=timeout_s, reviewed_only=False)
    return [marks.get(i) for i in range(len(rows))]


async def _marks_of(
    org: str,
    namespace: str,
    wanted: dict[int, _Served],
    *,
    timeout_s: float,
    reviewed_only: bool,
) -> dict[int, Mark]:
    """The mark of each definition of `namespace` in `wanted`, by its index there. Never
    raises: a failed or late read marks nothing and notes it. No statement runs when
    nothing is wanted, nor for a token narrowed to one user or session, which is shown
    no other claim."""
    if not wanted or request_scope().narrowed:
        return {}
    try:
        found = await asyncio.wait_for(
            definition_disputes.disputes_holding(
                org, namespace, {served.key for served in wanted.values()}, timeout_s=timeout_s
            ),
            timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 — an unread mark leaves its definitions at unknown
        degradations.partial("use_guidance", "dispute_mark_unread", exc)
        log.debug("Dispute mark unavailable: %s", type(exc).__name__)
        return {}
    marks: dict[int, Mark] = {}
    bodies = RESPONSE_BODIES
    for i, served in wanted.items():
        mark = _mark(served.hit, served.key, served.version, found, bodies, reviewed_only)
        if mark is not None:
            marks[i] = mark
            if mark.detail is not None:
                bodies -= sum(1 for other in mark.detail.others if other.body is not None)
    return marks


def marked(guidance: UseGuidance, mark: Mark | None) -> UseGuidance:
    """`guidance` decided again with `mark`, the other claims it now carries noted as
    rows this read served, each a revision the answer names by its version: a listed row
    of the same key keeps the revision its listing read. `guidance` as it is for a
    definition with no mark."""
    if mark is None:
        return guidance
    for head in mark.heads:
        read_receipts.note_row(head, by_version=True)
    return with_dispute(guidance, mark.dispute, mark.detail)


def without_medium_claims(mark: Mark | None) -> Mark | None:
    """`mark` as a listing that withholds `medium` rows serves it: another claim whose
    head is labelled `medium` is left out whole, as a recent entry of that label is (the
    label is read over the whole value, so its term and its note are withheld with its
    body), and the object then reads `incomplete`. The claim was counted before it was
    left out: it holds one of the places and one of the bodies of its comparison, so the
    object may list fewer claims than it has places for. `mark` as it is when it lists no
    such claim."""
    if mark is None or mark.detail is None:
        return mark
    listed = [
        (other, head)
        for other, head in zip(mark.detail.others, mark.heads, strict=True)
        if head.sensitivity != "medium"
    ]
    if len(listed) == len(mark.heads):
        return mark
    detail = mark.detail.model_copy(
        update={"others": [other for other, _ in listed], "incomplete": True}
    )
    return replace(mark, detail=detail, heads=tuple(head for _, head in listed))


def apply_marks(hits: list[_MemorySearchHit], marks: dict[int, Mark]) -> None:
    """Decide each marked hit's guidance again with its mark (`marked`)."""
    for i, mark in marks.items():
        guidance = hits[i].use_guidance
        if guidance is not None:
            hits[i].use_guidance = marked(guidance, mark)


def _served_claim(hit: _MemorySearchHit | None, served_version: int | None, claim: Claim) -> bool:
    """Whether the revision served is `claim`: a copy `hit` served by the hash of its
    value, a row saved for the namespace (a search hit, or with no `hit` a row a listing
    read) by the version of the head that holds its body."""
    if hit is not None and hit.governed:
        return bool(hit._claim_sha256) and hit._claim_sha256 == claim.content_sha256
    if hit is not None and is_shared_row(hit):
        digest = hit._guidance_content_sha256
        return bool(digest) and digest == claim.content_sha256
    return served_version is not None and served_version == claim.version


def _mark(
    hit: _MemorySearchHit | None,
    key: str,
    served_version: int | None,
    found: KeyDisputes,
    bodies: int,
    reviewed_only: bool,
) -> Mark | None:
    """The mark of one served definition, a search hit or a row a listing read, or None
    for `unknown`. `bodies` is how many more claim bodies the comparison may carry.
    Under `reviewed_only` a claim keeps its body only when another person attested its
    head's current content."""
    entry = found.claims.get(key)
    if key in found.unread or entry is None or not _served_claim(hit, served_version, entry[0]):
        return None
    mine = [(d, state) for d, state in found.disputes if any(c.memory_key == key for c in d.claims)]
    if not mine:
        return None if found.capped else Mark("none")
    others = {c.memory_key: c for d, _ in mine for c in d.claims if c.memory_key != key}
    listed: list[OtherClaim] = []
    cut = False
    now = naive_utc_now()
    for other_key in sorted(others)[:OTHER_CLAIMS]:
        claim, head = found.claims[other_key]
        body = claim.body
        if body is not None and reviewed_only and not verified_by_another(head):
            cut = True
            body = None
        if body is not None and (bodies <= 0 or len(body) > OTHER_BODY_CHARS):
            cut = True
            body = body[:OTHER_BODY_CHARS] if bodies > 0 else None
        if body is not None:
            bodies -= 1
        other = OtherClaim(
            memory_key=claim.memory_key,
            memory_id=claim.memory_id,
            version=claim.version,
            content_sha256=claim.content_sha256,
            actor=head.actor,
            term=claim.term,
            applies_to=dict(claim.applies_to),
            body=body,
            source_class=claim.source_class,
        )
        other._recheck_due = recheck.read_fields(head, now)["recheck_due"]
        listed.append(other)
    state = _state([state for _, state in mine])
    detail = DefinitionDisputeDetail(
        state=state,
        names=sorted({n for d, _ in mine for n in d.names})[:DISPUTE_NAMES],
        applies_to=dict(entry[0].applies_to),
        others=listed,
        incomplete=cut or len(others) > OTHER_CLAIMS or found.capped or found.moved(key),
    )
    return Mark(
        "none" if state in BOTH_STAND else "unresolved",
        detail,
        tuple(found.claims[o.memory_key][1] for o in listed),
    )


def _state(states: list[State]) -> State:
    """The state one object serves for a key in several disputes: the worst of them."""
    if SUSPECTED in states:
        return SUSPECTED
    open_states = [s for s in states if s not in BOTH_STAND]
    if open_states:
        return open_states[0]
    return ALLOWED if ALLOWED in states else ALTERNATIVES
