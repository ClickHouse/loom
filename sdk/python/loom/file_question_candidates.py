"""Compare the two operations in a report before filling a short preview."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom import file_preview_evidence
from loom.file_candidate_lines import _lines, _verified
from loom.file_linked_preview import Assessment
from loom.file_passages import Match
from loom.file_selection import LinkedPair, _file_match, _locations
from loom.file_sources import _claimed, _digest
from loom.pointers import _TEST_PATH


def _leader(request: Assessment, part: str, other: str, observation: str) -> Match | None:
    ranked = terms.ranked(request.sources._passage_docs, (part,), _digest, code_only=True)
    if len(ranked) < 2 or ranked[0].score <= ranked[1].score:
        return None
    # A shared noun can put the same file first for unrelated operations.
    distinct = terms.terms(passages.action_text(part), _digest) - terms.terms(other, _digest)
    lead = ranked[0]
    # Adding a file needs evidence beyond a repeated symptom. A live hit
    # can stay in the comparison on the subject the question repeats.
    if lead.path not in request.preview:
        distinct -= terms.terms(observation, _digest)
    doc = next(d for d in request.sources._passage_docs if d.path == lead.path)
    return lead if terms.in_body(doc, lead, distinct, active=False) else None


def suggest(
    request: Assessment,
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
    *,
    pair_first: bool = False,
) -> LinkedPair | tuple[tuple[str, tuple[int, ...]], ...]:
    query, sources, preview = request.query, request.sources, request.preview
    intent = passages.inspection_intent(query)
    parts = passages.questions(intent)
    if (
        not parts
        or len(preview) < 2
        or any(_TEST_PATH.search(p) for p in preview)
        or _claimed(query, sources.catalog)
        or _file_match(query, preview)
        or request.pair
    ):
        return ()
    observation, first, second = parts
    docs = sources._passage_docs
    overall = terms.ranked(docs, (query,), _digest, code_only=True)
    if pair_first:
        from loom import file_question_links

        if pair := file_question_links.suggest(request, parts, overall, intent, texts, openings):
            return pair
    a = _leader(request, first, second, observation)
    b = _leader(request, second, first, observation)
    if not a or not b or a.path == b.path:
        return ()
    paths = a.path, b.path
    # Anchor the comparison in the live preview. If both are already
    # visible, the host can still inspect names in the original order.
    if len(set(paths).intersection(preview)) != 1 or not _locations(query, paths):
        return ()
    by_path = {d.path: d for d in docs}
    if any(by_path[p].type_only for p in paths):
        return ()
    if not terms.observed_names((by_path[a.path], by_path[b.path]), observation, _digest):
        return ()
    if len(overall) < 2 or {m.path for m in overall[:2]} != set(paths):
        return ()
    if len(overall) > 2 and overall[1].score <= overall[2].score:
        return ()
    question = file_preview_evidence.weigh(parts, sources)
    if not question:
        return ()
    checked = _verified(tuple(dict.fromkeys((*preview, *paths))), docs, texts, openings)
    if not checked:
        return ()
    result = []
    for hit in (a, b):
        lines = checked[hit.path].split("\n")
        numbers = _lines(hit, lines, question.weights, by_path[hit.path])
        if not numbers:
            return ()
        result.append((hit.path, numbers))
    return tuple(result)
