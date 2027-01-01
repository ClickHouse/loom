"""knowledge.citations.check on a draft: each citation the draft holds
(`server.knowledge.domain.draft_citations`) gets a state and a reason, read in the
request's namespace alone, as the current principal.

A document citation and a link resolve when the request is served a live document at the
address, as `knowledge.get` serves it under the namespace or its derived shadow
(`citations.served_revision_heads`), or, for a link, a live document of the namespace
itself whose source link it is that the request's label scope admits; a quoted one is
then checked by `check_citations` on the folded text. A memory citation is read as
memory.get reads one version of a key, once the history policy admits that memory.get
call, so it leaves the receipt, the audit row and the exposure row that read leaves; a
read the policy refuses is not made and answers `policy`. Everything else the check
cannot read answers as an address that holds nothing. No source text is returned and
nothing is stored.

A memory read notes its row on the run's record, so the record takes the sets of the
noted rows alone; each document row the check serves, a head and a row it compares, is
noted beside them with its label columns (`citations.served_revision_heads`,
`citations.check_citations`), so the record takes the documents' sets too.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from itertools import chain

from server.assistant.domain.citation_fields import read_text
from server.core import quotes, request_work
from server.core.errors import KnownAsOfInFutureError
from server.identity.app import policy_gate
from server.knowledge.api.models_citations import (
    MAX_CITATIONS,
    Citation,
    CitationRef,
    KnowledgeCitationsCheckOutput,
    TextCitation,
)
from server.knowledge.app.citations import (
    VERDICTS,
    check_citations,
    keys_that_fit,
    served_revision_heads,
)
from server.knowledge.domain import draft_citations
from server.knowledge.domain.citations import CITATION_STATES, CitationState
from server.knowledge.domain.draft_citations import DraftCitation
from server.knowledge.store import documents as documents_repo
from server.memory.api.models_common import version_number
from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput
from server.memory.app.handlers import handle_memory_get
from server.memory.app.read_receipts import records_receipts
from server.observability.budget_shape import note_budget_shape

TEXT_NOTE = (
    "Citations are found by shape. A quote is compared after whitespace, case and markup "
    "are folded, anywhere in the cited text. `resolved` means the source holds the "
    "citation and its quote, not that it supports the claim. A document citation's "
    "section is not checked, and a live citation reads `unresolved`: Loom keeps no live "
    "result to check it against."
)

# The shape of a draft check that reads memory or looks links up by source link
# (`OP_SHAPE_BUDGETS_P99_MS`): those reads and the comparison priced together, apart from
# the structured form's.
DRAFT_SHAPE = "draft"

# memory.get as its op serves it, receipt included.
_memory_get = records_receipts()(handle_memory_get)

_Answer = tuple[CitationState, str]
_MISSING: _Answer = ("unresolved", "missing")
_OVER_BUDGET: _Answer = ("unresolved", "over_budget")
_POLICY: _Answer = ("unresolved", "policy")
_RESOLVED: _Answer = ("resolved", "")


async def check_text(
    org: str, namespace: str, text: str, *, user_id: str, session_id: str
) -> KnowledgeCitationsCheckOutput:
    """Every citation of `text` with its place, state and reason, the first
    `MAX_CITATIONS` checked and the rest counted. Memory citations name `user_id` and
    `session_id`. A store error fails the request."""
    found = draft_citations.extract(text)
    checked = found[:MAX_CITATIONS]
    answers: dict[int, _Answer] = {}
    for n, c in enumerate(checked):
        if (decided := _decided_by_input(c)) is not None:
            answers[n] = decided
    pending = [(n, c) for n, c in enumerate(checked) if n not in answers]
    looked_up = await _documents(
        org,
        namespace,
        [(n, c) for n, c in pending if c.kind == "doc"],
        [(n, c) for n, c in pending if c.kind == "link"],
        answers,
    )
    memories = [(n, c) for n, c in pending if c.kind == "memory"]
    read_memory = await _memories(
        org, namespace, memories, answers, user_id=user_id, session_id=session_id
    )

    cited = [
        TextCitation(
            kind=c.kind,
            start=c.start,
            end=c.end,
            ref=c.ref,
            quoted=bool(c.quote),
            state=answers[n][0],
            reason=answers[n][1],
        )
        for n, c in enumerate(checked)
    ]
    state_counts: dict[str, int] = dict.fromkeys(CITATION_STATES, 0)
    state_counts.update(Counter(c.state for c in cited))
    if looked_up or read_memory:
        # Noted last: a memory read and the comparison note shapes of their own, which this
        # one prices. A draft that did neither costs about what a structured check of its
        # documents costs, and keeps the shape its comparison noted.
        note_budget_shape(DRAFT_SHAPE)
    return KnowledgeCitationsCheckOutput(
        citations=[],
        verdict_counts=dict.fromkeys(VERDICTS, 0),
        reason_counts=dict(Counter(c.reason for c in cited if c.reason)),
        note=TEXT_NOTE,
        state_counts=state_counts,
        text_citations=cited,
        text_citations_over_limit=len(found) - len(checked),
    )


def _decided_by_input(c: DraftCitation) -> _Answer | None:
    """What the citation alone decides, with no read."""
    if c.kind in ("help", "code", "sql"):
        return ("unresolved", "kind_not_checked")
    if c.kind == "live":
        return ("unresolved", "live_not_retained")
    if c.quote and not quotes.quote_forms(c.quote):
        return ("unresolved", "quote_length")
    if c.kind == "memory" and c.ref.startswith("chunk:"):
        # A chunk keeps no version history to read the cited version from.
        return ("unresolved", "kind_not_checked")
    named = c.version if c.kind == "memory" else c.revision
    if named:
        try:
            version_number(named)
        except ValueError:
            # A version or revision in non-ASCII digits or of 2**64 or more names nothing,
            # as memory.get refuses such a version.
            return _MISSING
    return None


async def _documents(
    org: str,
    namespace: str,
    docs: Sequence[tuple[int, DraftCitation]],
    links: Sequence[tuple[int, DraftCitation]],
    answers: dict[int, _Answer],
) -> bool:
    """Answers the document citations and the links: one head read of every address
    cited and every link, then, for the links no head answered, one lookup by source
    link and one head read of the documents it found. The quoted document citations
    whose heads match are compared in one `check_citations` call, which reads their
    heads again before their text, as it does for the structured form. Returns whether
    the lookup by source link ran."""
    if not docs and not links:
        return False
    listed = keys_that_fit(chain((c.ref for _, c in docs), (c.ref for _, c in links)))
    heads = await served_revision_heads(org, namespace, listed)
    # The links no document's address answers: looked up by the documents' source links.
    unmatched = [c.ref for _, c in links if c.ref not in heads]
    looked_up = keys_that_fit(unmatched)
    try:
        by_link = await documents_repo.live_uris_by_link(
            org, namespace, list(looked_up), own_write=True
        )
        overflowed = False
    except documents_repo.LinkScanTooLarge:
        by_link, overflowed = {}, True
    candidates = keys_that_fit(u for u in chain.from_iterable(by_link.values()) if u not in heads)
    heads.update(await served_revision_heads(org, namespace, candidates))

    for n, c in links:
        carriers = by_link.get(c.ref, [])
        if c.ref in heads or any(u in heads for u in carriers):
            answers[n] = _RESOLVED
            continue
        # A read that could have resolved the link did not run for it: the lookup passed
        # its row bound, or the link or a document it names did not fit a statement's list.
        unread = (
            overflowed
            or c.ref not in listed
            or c.ref not in looked_up
            or any(u not in candidates for u in carriers)
        )
        answers[n] = _OVER_BUDGET if unread else _MISSING

    quoted: list[tuple[int, Citation]] = []
    for n, c in docs:
        head = heads.get(c.ref)
        if c.ref not in listed:
            answers[n] = _OVER_BUDGET
        elif head is None:
            answers[n] = _MISSING
        elif c.revision and version_number(c.revision) != head.revision:
            answers[n] = ("stale", "superseded")
        elif not c.quote:
            answers[n] = _RESOLVED
        else:
            ref = CitationRef(kind="document", key=c.ref, version=head.revision)
            quoted.append((n, Citation(ref=ref, quote=c.quote)))
    if quoted:
        compared = await check_citations(org, namespace, [q for _, q in quoted], folded=True)
        for (n, _), answer in zip(quoted, compared.citations, strict=True):
            assert answer.state is not None  # check_citations sets every answer's
            answers[n] = (answer.state, answer.reason)
    return bool(looked_up)


async def _memories(
    org: str,
    namespace: str,
    memories: Sequence[tuple[int, DraftCitation]],
    answers: dict[int, _Answer],
    *,
    user_id: str,
    session_id: str,
) -> bool:
    """Answers the memory citations: one read of each cited version, in text order, under
    any agent of the user, and one fold of its value for every quote of it. A read for a
    version leaves the key's usage counters as they are. Returns whether any version was
    read."""
    # Each cited version's answer from memory.get, or the answer of one not read.
    read: dict[tuple[str, str], MemoryGetOutput | _Answer] = {}
    # The folded value of each version read that a quote cites.
    folded: dict[tuple[str, str], str] = {}
    for n, c in memories:
        cited = (c.ref, c.version)
        if cited not in read:
            read[cited] = await _read_version(
                MemoryGetInput(
                    org=org,
                    namespace=namespace,
                    agent="-",
                    user_id=user_id,
                    session_id=session_id,
                    memory_key=c.ref,
                    version=c.version,
                )
            )
        got = read[cited]
        if not isinstance(got, MemoryGetOutput):
            answers[n] = got
            continue
        if c.quote and cited not in folded:
            # Off the loop, as a document's text is compared: a value can be long.
            folded[cited] = await asyncio.to_thread(_folded, got.value)
        answers[n] = _memory_answer(got, c.quote, folded.get(cited, ""))
    return any(isinstance(got, MemoryGetOutput) for got in read.values())


async def _read_version(model: MemoryGetInput) -> MemoryGetOutput | _Answer:
    """memory.get's answer for the version `model` names, read once the history policy
    admits the call as it admits the same memory.get call made directly
    (`policy_gate.admits_nested`), a wait the op's budget does not price; a refused read
    is not made and answers `policy`. A version memory.get refuses as stamped after now
    names nothing yet."""
    from server.operations.registry import OPERATIONS_BY_NAME  # the registry imports this plane

    with request_work.gate_wait():
        admitted = await policy_gate.admits_nested(
            OPERATIONS_BY_NAME["memory.get"], model, model.org, model.namespace
        )
    if not admitted:
        return _POLICY
    try:
        return await _memory_get(model)
    except KnownAsOfInFutureError:
        return _MISSING


def _folded(value: object) -> str:
    """A memory version's value in the form a quote is compared in: a string as it is, any
    other value as its JSON text (`read_text`)."""
    return quotes.fold(read_text({"value": value}))


def _memory_answer(got: MemoryGetOutput, quote: str, folded: str) -> _Answer:
    """The state of a memory citation from memory.get's answer for the cited version and,
    for a quoted citation, the version's value as `_folded` gives it."""
    if got.withheld == "refused":
        return ("unresolved", "withheld")
    if got.verdict in (None, "no_recorded_assertion"):
        return _MISSING
    if got.verdict != "value":
        return ("unresolved", got.verdict)
    if quote and not quotes.quote_held(quotes.quote_forms(quote), folded):
        return ("quote_not_found", "")
    if got.since in ("changed", "deleted"):
        return ("stale", got.since)
    return _RESOLVED
