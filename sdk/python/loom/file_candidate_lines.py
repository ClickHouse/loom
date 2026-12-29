"""Short excerpts for comparing implementation candidates in a checked local catalog."""

from __future__ import annotations

from collections.abc import Mapping
from math import log1p
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_catalog import FileCatalog
from loom.file_preview_lines import _verified_opening
from loom.file_scopes import script_source
from loom.file_selection import (
    _ONE_LOCATION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _file_match,
    _locations,
    _requested_count,
)
from loom.file_sources import _FILE_BYTES, SourceCatalog, _claimed, _digest
from loom.pointers import _TEST_PATH


def _test_candidates(
    matches: list[passages.Match], tests: dict[str, str], catalog: FileCatalog
) -> list[passages.Match]:
    # With no implementation hit, ask for independent agreement between
    # the strongest passage and one unambiguous test basename.
    top = matches[0]
    if len(matches) < 2 or top.score <= matches[1].score or not top.local:
        return []
    path = PurePosixPath(top.path)
    name = path.stem
    if sum(PurePosixPath(m.path).stem == name for m in catalog._modules) != 1:
        return []

    def same_language(p: str) -> bool:
        return PurePosixPath(p).suffix == path.suffix or (
            script_source(p) and script_source(top.path)
        )

    if not all(map(same_language, tests)):
        return []
    stems = {name, "test_" + name, name + "_test", name + ".test", name + ".spec"}
    if not any(PurePosixPath(p).stem in stems for p in tests):
        return []
    eligible = [m for m in matches if m.score > 0 and same_language(m.path)]
    if len(eligible) > 3 and eligible[2].score == eligible[3].score:
        return []
    return eligible[:3]


def _candidates(matches: list[passages.Match], preview: dict[str, str]) -> list[passages.Match]:
    if not matches or matches[0].score <= 0:
        return []
    ranked = {m.path: m for m in matches if m.score > 0}
    if not preview.keys() <= ranked.keys():
        return []
    best = matches[0]
    # Leave a sole hit alone when the local index also puts it well ahead.
    if (
        len(preview) == 1
        and best.path in preview
        and (len(ranked) == 1 or best.score > 1.5 * matches[1].score)
    ):
        return []
    supported = [p for p in preview if ranked[p].score * 2 >= best.score]
    if next(iter(preview)) not in supported:
        # The first hit has little support. Keep corroborated alternatives
        # in their original order before filling from local passages.
        order = list(dict.fromkeys([*supported, *ranked]))
        scores = {p: m.score for p, m in ranked.items()}
    else:
        # A preview hit gives a local passage a boost of at most one half.
        prior = {p: 1 / (i + 2) for i, p in enumerate(preview)}
        scores = {p: m.score * (1 + prior.get(p, 0)) for p, m in ranked.items()}
        order = sorted(ranked, key=lambda p: -scores[p])
    if len(order) > 3 and scores[order[2]] == scores[order[3]]:
        return []
    return [ranked[p] for p in order[:3]]


class _Line(NamedTuple):
    number: int
    size: int
    words: set[str]
    weight: float


def _lines(match: passages.Match, lines: list[str], weights: dict[str, float]) -> tuple[int, ...]:
    if not match.windows:
        return ()
    window = max(match.windows, key=match.windows.__getitem__)
    width = passages.SECTION_LINES
    start = window * width
    options = []
    # Include one adjacent section on each side of a two-section passage.
    for i in range(max(0, start - width), min(len(lines), start + 3 * width)):
        line = lines[i].strip()
        if not 3 <= len(line) <= 124 or not line.replace("\t", "").isprintable():
            continue
        words = {w for w, _ in terms._tokens(line, {}) if w in weights}
        if words:
            nearby = 1.0 if start <= i < start + 2 * width else 0.6
            options.append(_Line(i + 1, len(line.encode()), words, nearby / (1 + len(line) / 110)))

    seen: set[str] = set()
    chosen: list[int] = []
    remaining = 124

    def value(row: _Line) -> float:
        return row.weight * sum(weights[w] / (6 if w in seen else 1) for w in sorted(row.words))

    while len(chosen) < 3 and (available := [r for r in options if r.size <= remaining]):
        best = max(available, key=value)
        chosen.append(best.number)
        seen.update(best.words)
        remaining -= best.size
        options.remove(best)
    return tuple(sorted(chosen))


def suggest(
    query: str,
    sources: SourceCatalog,
    preview: dict[str, str],
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    context, _, question = query.rpartition(". ")
    if (
        not query.endswith("?")
        or query.count("?") != 1
        or len(list(passages._ASK.finditer(query))) > 1
        or any(c in query for c in ("/", "\\", "\x60"))
        or passages._limited(query)
        or passages._DIFFERENT_REQUEST.search(question)
        or passages._SEARCH_SCOPE.search(query)
        or not passages._observed(context)
        or passages._SCOPE.search(question)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _file_match(query, preview)
        or _ONE_LOCATION.search(query)
        or _requested_count(query)
        or _claimed(query, sources.catalog)
    ):
        return ()
    docs = sources._passage_docs
    matches = terms.ranked(docs, (query,), _digest)
    if not matches:
        return ()
    selected = (
        _test_candidates(matches, preview, sources.catalog)
        if all(_TEST_PATH.search(p) for p in preview)
        else _candidates(matches, preview)
    )
    paths = tuple(m.path for m in selected)
    if len(paths) < 2 or not _locations(query, paths):
        return ()
    by_path = {d.path: d for d in docs}
    weights = {}
    for word in {w for w, _ in terms._tokens(query, {})}:
        key = _digest(word)
        frequency = sum(key in d.positions for d in docs)
        weights[word] = log1p((len(docs) + 0.5) / (frequency + 0.5))
    result = []
    for match in selected:
        source = texts.get(match.path)
        if type(source) is not str or len(source) > _FILE_BYTES:
            return ()
        try:
            if _digest(source) != by_path[match.path].content_digest:
                return ()
        except UnicodeEncodeError:
            return ()
        lines = source.split("\n")
        if match.path in openings and not _verified_opening(openings[match.path], lines):
            return ()
        numbers = _lines(match, lines, weights)
        if not numbers:
            return ()
        result.append((match.path, numbers))
    return tuple(result)
