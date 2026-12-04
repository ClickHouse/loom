"""knowledge.citations.check: whether each quote is in the document revision it cites.

The check is an exact substring test on the live document's text in one canonical form
(`server.knowledge.domain.citations`). It calls no model, stores nothing and returns no
source text. Every path that cannot compare text answers `unchecked` with a reason: no
path answers `found` without comparing text, and none answers `not_in_cited_revision`
without holding the cited text. A store error fails the request.

`check_citations` is what a caller inside the server uses; the op's handler wraps it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from server.auth import authz
from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.core.errors import ValidationError
from server.core.hashing import canonical_document_text
from server.core.naming import is_reserved_name
from server.identity.app.restricted_access import note_restricted_access
from server.knowledge.api.models_citations import (
    Citation,
    CitationAnswer,
    CitationRef,
    KnowledgeCitationsCheckInput,
    KnowledgeCitationsCheckOutput,
)
from server.knowledge.api.models_query import MAX_LIST_BYTES, sent_bytes
from server.knowledge.domain.citations import holds, locate, text_sha256, token_length
from server.knowledge.store import documents as documents_repo
from server.memory.domain.decision_extract import MIN_SPAN_CHARS
from server.operations.base import Role

OP = "knowledge.citations.check"

# The stored text of one document, in UTF-8 bytes: a larger one is not read.
# not a setting: bounds how long one canonical form holds the interpreter
MAX_DOCUMENT_BYTES = 512 * 1024
# The stored text one request reads, in UTF-8 bytes.
MAX_TEXT_BYTES = 2 * 1024 * 1024  # not a setting: bounds one viewer call's memory and CPU
# The distinct namespaces one request's references may name, the request's included.
MAX_NAMESPACES = 4  # not a setting: bounds one viewer call's statements

NOTE = (
    "The match is exact after Unicode and whitespace are normalised, and it is made "
    "against the live document only. `found` means the words are in the cited text, not "
    "that they support the claim. A retyped or paraphrased quote reads "
    "`not_in_cited_revision`. `unchecked` means no comparison was made."
)

_VERDICTS = ("found", "not_in_cited_revision", "unchecked")


@dataclass
class _Pending:
    """A citation no input-only rule answered: its place in the request, its reference
    and what to look for (the canonical quote, or the token to check again)."""

    index: int
    ref: CitationRef
    needle: str
    token: str


@dataclass
class _Document:
    """A document some citation still needs compared: where it is, the place of its
    first citation, the bytes of its stored text and the citations that name it."""

    namespace: str
    key: str
    first: int
    text_bytes: int
    citing: list[_Pending] = field(default_factory=list)


async def handle_knowledge_citations_check(
    input: KnowledgeCitationsCheckInput,
) -> KnowledgeCitationsCheckOutput:
    return await check_citations(input.org, input.namespace, input.citations)


async def check_citations(
    org: str, namespace: str, citations: Sequence[Citation]
) -> KnowledgeCitationsCheckOutput:
    """One answer per citation, in order, for the current principal.

    `namespace` holds a reference that names none. Every namespace the references name,
    `namespace` included, is gated here as a viewer read, so a caller no transport gated
    is held to the same rule. Runs under the reader's auth context."""
    for n, citation in enumerate(citations):
        if bool(citation.quote) == bool(citation.recheck):
            raise ValidationError(f"citations.{n}: send `quote` or `recheck`, exactly one of them")
    answers: dict[int, CitationAnswer] = {}
    by_namespace = _decided_by_input(org, namespace, citations, answers)
    needed = await _identified(org, by_namespace, answers)
    await _compared(org, _within_budget(needed, answers), answers)

    in_order = [answers[n] for n in range(len(citations))]
    verdict_counts = dict.fromkeys(_VERDICTS, 0)
    reason_counts: dict[str, int] = {}
    for answer in in_order:
        verdict_counts[answer.verdict] += 1
        if answer.reason:
            reason_counts[answer.reason] = reason_counts.get(answer.reason, 0) + 1
    return KnowledgeCitationsCheckOutput(
        citations=in_order, verdict_counts=verdict_counts, reason_counts=reason_counts, note=NOTE
    )


def _unchecked(answers: dict[int, CitationAnswer], reason: str, indexes: Iterable[int]) -> None:
    for index in indexes:
        answers[index] = CitationAnswer(verdict="unchecked", reason=reason)


def _decided_by_input(
    org: str, namespace: str, citations: Sequence[Citation], answers: dict[int, CitationAnswer]
) -> dict[str, list[_Pending]]:
    """Steps 1 and 2: answer what the input alone decides, with no read and no statement,
    and group the rest by the namespace each names, in order of first citation."""
    by_namespace: dict[str, list[_Pending]] = {}
    auth = current_auth()
    for n, citation in enumerate(citations):
        ref = citation.ref
        if ref.kind != "document":
            _unchecked(answers, "kind_not_checked", [n])
            continue
        needle = canonical_document_text(citation.quote)
        length = token_length(citation.recheck) if citation.recheck else len(needle)
        if length < MIN_SPAN_CHARS:
            _unchecked(answers, "quote_too_short", [n])
            continue
        if ref.version == 0 and not ref.sha256:
            _unchecked(answers, "revision_not_recorded", [n])
            continue
        # A mirror's or a code store's name opens to no token: answered from the name
        # alone, as an address that holds nothing is.
        if is_reserved_name(ref.namespace or namespace):
            _unchecked(answers, "missing", [n])
            continue
        try:
            resolved = personal_namespace(auth, org, ref.namespace or namespace)
        except ValueError:  # `@me` from a caller with no personal namespace
            _unchecked(answers, "unreadable", [n])
            continue
        if resolved not in by_namespace and len(by_namespace) >= MAX_NAMESPACES:
            _unchecked(answers, "over_budget", [n])
            continue
        by_namespace.setdefault(resolved, []).append(_Pending(n, ref, needle, citation.recheck))
    return by_namespace


async def _identified(
    org: str, by_namespace: dict[str, list[_Pending]], answers: dict[int, CitationAnswer]
) -> dict[tuple[str, str], _Document]:
    """Step 3: one identifier read per readable namespace, no text. Returns the documents
    whose live row may be the cited text, with the citations that name each."""
    needed: dict[tuple[str, str], _Document] = {}
    for ns, pending in by_namespace.items():
        if not await _readable(org, ns):
            _unchecked(answers, "unreadable", (p.index for p in pending))
            continue
        listed = _keys_that_fit(pending)
        heads = await documents_repo.revision_heads(org, ns, list(listed))
        for p in pending:
            head = heads.get(p.ref.key)
            if p.ref.key not in listed:
                _unchecked(answers, "over_budget", [p.index])
            elif head is None:
                _unchecked(answers, "missing", [p.index])
            elif not p.ref.sha256 and p.ref.version != head.revision:
                _unchecked(answers, "superseded", [p.index])
            else:
                needed.setdefault(
                    (ns, p.ref.key), _Document(ns, p.ref.key, p.index, head.text_bytes)
                ).citing.append(p)
    return needed


def _within_budget(
    needed: dict[tuple[str, str], _Document], answers: dict[int, CitationAnswer]
) -> dict[str, list[_Document]]:
    """Step 4: the documents to read, by namespace: first fit against the request's text
    budget, in order of first citation."""
    left = MAX_TEXT_BYTES
    chosen: dict[str, list[_Document]] = {}
    for document in sorted(needed.values(), key=lambda d: d.first):
        if document.text_bytes > MAX_DOCUMENT_BYTES:
            _unchecked(answers, "too_large", (p.index for p in document.citing))
        elif document.text_bytes > left:
            _unchecked(answers, "over_budget", (p.index for p in document.citing))
        else:
            left -= document.text_bytes
            chosen.setdefault(document.namespace, []).append(document)
    return chosen


async def _compared(
    org: str, chosen: dict[str, list[_Document]], answers: dict[int, CitationAnswer]
) -> None:
    """Steps 5 and 6: one text read per namespace, then the verdict on the row that
    carried the text."""
    for ns, documents in chosen.items():
        rows = {
            row.source_uri: row
            for row in await documents_repo.get_many_by_uris(org, ns, [d.key for d in documents])
        }
        for document in documents:
            row = rows.pop(document.key, None)
            if row is None:
                _unchecked(answers, "missing", (p.index for p in document.citing))
                continue
            # A write since the identifier read can have replaced it with a larger one.
            if len(row.content) > MAX_DOCUMENT_BYTES:
                _unchecked(answers, "too_large", (p.index for p in document.citing))
                continue
            # One document at a time: the canonical form holds the interpreter.
            canonical, sha = await asyncio.to_thread(_canonical, row.content)
            for p in document.citing:
                answers[p.index] = _verdict(p, canonical, sha, row.revision)


async def _readable(org: str, namespace: str) -> bool:
    """Whether the current principal reads `namespace` as a viewer: the one gate for
    every namespace a reference names. A refusal that could not be verified marks the
    request, since it decides the citation's answer. A restricted namespace that passes
    leaves one audit row."""
    if not await authz.row_in_scope(org, namespace, Role.VIEWER):
        return False
    await note_restricted_access(
        current_auth(), op=OP, org=org, namespace=namespace, transport="citation"
    )
    return True


def _keys_that_fit(pending: Sequence[_Pending]) -> dict[str, None]:
    """The distinct keys of one namespace's citations, in order, that fit one list
    parameter of a statement (`MAX_LIST_BYTES`). A key past it is left out, and a
    later, shorter one may still fit."""
    listed: dict[str, None] = {}
    left_out: set[str] = set()
    sent = 0
    for p in pending:
        key = p.ref.key
        if key in listed or key in left_out:
            continue
        cost = sent_bytes(key)
        if sent + cost > MAX_LIST_BYTES:
            left_out.add(key)
        else:
            sent += cost
            listed[key] = None
    return listed


def _canonical(content: str) -> tuple[str, str]:
    """A document's text in the form quotes are compared in, and the hash that names it."""
    canonical = canonical_document_text(content)
    return canonical, text_sha256(canonical)


def _verdict(p: _Pending, canonical: str, sha: str, revision: int) -> CitationAnswer:
    """The answer for one citation of a text that was read. The text hash decides
    whether it is the cited text when the reference carries one, else the revision."""
    cited = sha == p.ref.sha256 if p.ref.sha256 else revision == p.ref.version
    if not cited:
        return CitationAnswer(verdict="unchecked", reason="superseded")
    if p.token:
        token = p.token if holds(canonical, p.token) else ""
    else:
        token = locate(canonical, p.needle)
    if not token:
        return CitationAnswer(verdict="not_in_cited_revision")
    return CitationAnswer(verdict="found", recheck=token, text_sha256=sha)
