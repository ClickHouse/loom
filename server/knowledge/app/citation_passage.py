"""The passage around each quote a row's stored references name, for one reader.

`passages` checks the stored tokens again under the current principal, as
`citations.recheck_pointers` does, and answers each with the text around its quote. The
passage is cut from the text the check compared, so it exists only beside a `found`
verdict of the same read, and no document is read twice. A reader who cannot read a
document gets its verdict and no text. `masked` masks each passage for the reader,
as a fetch of the document would. Nothing is stored.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from server.core.field_classes import Cut, MaskedText
from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.app import citations, field_masking
from server.knowledge.domain import citation_pointer


class Passage(NamedTuple):
    """One stored token as the reader's check answered it: the `answer`, and for a
    `found` one the `passage` of compared text around the quote with the quote's
    `[start, end]` in code points of it. Any other verdict carries neither."""

    answer: CitationAnswer
    passage: str
    quote_spans: list[list[int]]


_OVER_BUDGET = CitationAnswer(verdict="unchecked", reason="over_budget")


async def passages(
    org: str, namespace: str, references: Sequence[Mapping[str, Any]]
) -> list[Passage]:
    """One entry per stored token of `references`, in the order of
    `citation_pointer.rechecks`, from one quote check under the current principal,
    inside that check's limits on a document's size, on the text of one call and on
    the namespaces it names. The check takes `citation_pointer.MAX_TOKENS` tokens: the
    references are taken in order while their tokens fit, and the tokens of every
    reference after them answer `over_budget`. No token, no check."""
    taken: list[Mapping[str, Any]] = []
    held = 0
    for reference in references:
        if held + len(reference["recheck"]) > citation_pointer.MAX_TOKENS:
            break
        held += len(reference["recheck"])
        taken.append(reference)
    answers = await citations.recheck_pointers(org, namespace, taken, passages=True)
    left = sum(len(r["recheck"]) for r in references) - held
    return [
        *(Passage(a, a._passage, a._quote_spans) for a in answers),
        *(Passage(_OVER_BUDGET, "", []) for _ in range(left)),
    ]


async def masked(
    org: str, checks: Sequence[Sequence[Passage]], *, written: bool
) -> list[list[Passage]]:
    """`checks` with each passage masked for the current principal under the document row
    it was cut from (`field_masking.masked_texts`, `written` as it takes it), its quote
    spans moved into the masked text. A passage is cut out of the document's text on both
    sides, so a value it begins or ends inside is masked too."""
    texts = [(at, c.passage) for own in checks for c in own if (at := _cut_from(c)) is not None]
    served = iter(
        await field_masking.masked_texts(org, texts, "corrections", cut=Cut.BOTH, written=written)
    )
    return [
        [_moved(c, next(served)) if _cut_from(c) is not None else c for c in own] for own in checks
    ]


def _cut_from(check: Passage) -> tuple[str, str] | None:
    """Where the document row a check's passage was cut from is stored; None with no
    passage."""
    return check.answer._stored_at if check.passage else None


def _moved(check: Passage, text: MaskedText) -> Passage:
    if not text.cuts:
        return check
    spans = [[text.at(start), text.at(end, end=True)] for start, end in check.quote_spans]
    return check._replace(passage=text.text, quote_spans=spans)
