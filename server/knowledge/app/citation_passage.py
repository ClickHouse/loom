"""The passage around each quote a row's stored references name, for one reader.

`passages` checks the stored tokens again under the current principal, as
`citations.recheck_pointers` does, and answers each with the text around its quote. The
passage is cut from the text the check compared, so it exists only beside a `found`
verdict of the same read, and no document is read twice. A reader who cannot read a
document gets its verdict and no text. `masked` masks each passage for the reader,
and `masked_joined` the passages of several quotes joined into one: a value is found on
whole words of the passage and of the stored words the passage was cut from, and a
passage that does not read as those words do reads `masked` whole
(`field_masking.ItemMasking.as_cut`). Nothing is stored.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from server.core.field_classes import MaskedText
from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.app import citations, field_masking
from server.knowledge.domain import citation_pointer
from server.knowledge.domain.citations import EXCERPT_BREAK, CutFrom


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
    spans moved into the masked text. A passage is cut out of the document's compared
    text on both sides, so a value it begins or ends inside is masked too, and its word
    edges are also read in the stored words the check kept for it
    (`CitationAnswer._passage_source`): a passage that does not read as they do, or
    whose stored words are not known, reads `masked` whole, its quote's span the mask."""
    cut = [(at, c) for own in checks for c in own if (at := _cut_from(c)) is not None]
    served = iter(
        await field_masking.masked_texts(
            org,
            [(at, c.passage) for at, c in cut],
            "corrections",
            written=written,
            cut_from=[[(0, len(c.passage), c.answer._passage_source)] for _, c in cut],
        )
    )
    return [
        [_moved(c, next(served)) if _cut_from(c) is not None else c for c in own] for own in checks
    ]


class Joined(NamedTuple):
    """The quotes of one document in one passage (`citations.joined_passages`): where the
    document row it was cut from is stored (None with no passage), the passage, each
    quote's `[start, end]` in code points of it, and where each quote's own passage
    stands in it with the stored words that passage was cut from."""

    stored_at: tuple[str, str] | None
    passage: str
    quote_spans: list[list[int]]
    cut_from: Sequence[CutFrom]


async def masked_joined(org: str, joined: Sequence[Joined]) -> list[Joined]:
    """`joined` with each passage masked for the current principal under the document row
    it was cut from, in one read of those rows' values, its quote spans moved into the
    masked text. The passages are joined from the text as stored and masked after: a
    mask is not its value's length, so excerpts masked before the join would no longer
    line up. Each excerpt is masked by itself, cut on both sides: a value an inner
    excerpt begins or ends inside stands at no edge of the joined passage. An excerpt's
    word edges are also read in the stored words of each passage it was joined from
    (`Joined.cut_from`): one that does not read as they do, or holds a passage whose
    stored words are not known, reads `masked` whole, and the other excerpts are served."""
    cut: list[tuple[tuple[str, str], str]] = []
    cuts: list[list[CutFrom]] = []
    for j in joined:
        if j.stored_at is None or not j.passage:
            continue
        for low, excerpt in _excerpts(j.passage):
            cut.append((j.stored_at, excerpt))
            # The passages that lie inside the excerpt, from the excerpt's start.
            cuts.append(
                [
                    (start - low, end - low, source)
                    for start, end, source in j.cut_from
                    if low <= start and end <= low + len(excerpt)
                ]
            )
    served = iter(await field_masking.masked_texts(org, cut, "corrections", cut_from=cuts))
    return [
        _joined_again(j, [(low, excerpt, next(served)) for low, excerpt in _excerpts(j.passage)])
        if j.stored_at is not None and j.passage
        else j
        for j in joined
    ]


def _excerpts(passage: str) -> Iterator[tuple[int, str]]:
    """Each excerpt of a joined `passage` with where it starts in the passage."""
    low = 0
    for excerpt in passage.split(EXCERPT_BREAK):
        yield low, excerpt
        low += len(excerpt) + len(EXCERPT_BREAK)


def _joined_again(joined: Joined, excerpts: Sequence[tuple[int, str, MaskedText]]) -> Joined:
    """`joined` from its excerpts, each with where it started in the passage as joined
    before and its masked text: a quote's span moves by what the masks before it in its
    own excerpt changed, and by where that excerpt now starts. Spans that share a
    character once moved (two quotes under one `masked`) are one span, as
    `citations.joined_passages` makes one of quotes that overlap. Two that only touch
    once moved stay two; `citations.joined_passages` makes one of two that touch in the
    text."""
    passage = ""
    spans: list[list[int]] = []
    for n, (low, excerpt, text) in enumerate(excerpts):
        passage += EXCERPT_BREAK * bool(n)
        at, high = len(passage), low + len(excerpt)
        passage += text.text
        for start, end in joined.quote_spans:
            if low <= start and end <= high:
                first, last = at + text.at(start - low), at + text.at(end - low, end=True)
                if spans and first < spans[-1][1]:
                    spans[-1][1] = max(spans[-1][1], last)
                else:
                    spans.append([first, last])
    return joined._replace(passage=passage, quote_spans=spans)


def _cut_from(check: Passage) -> tuple[str, str] | None:
    """Where the document row a check's passage was cut from is stored; None with no
    passage."""
    return check.answer._stored_at if check.passage else None


def _moved(check: Passage, text: MaskedText) -> Passage:
    if not text.cuts:
        return check
    spans = [[text.at(start), text.at(end, end=True)] for start, end in check.quote_spans]
    return check._replace(passage=text.text, quote_spans=spans)
