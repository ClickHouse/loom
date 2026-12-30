"""Short excerpts for comparing implementation candidates in a checked local catalog."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from math import log1p
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from loom import file_linked_preview
from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_catalog import FileCatalog
from loom.file_preview_lines import _verified_opening
from loom.file_scopes import script_source
from loom.file_selection import (
    _ONE_LOCATION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    LinkedPair,
    _file_match,
    _locations,
    _requested_count,
)
from loom.file_sources import _FILE_BYTES, _claimed, _digest
from loom.pointers import _TEST_PATH


def verified_pair(
    paths: tuple[str, str],
    docs: tuple[terms.Document, ...],
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
    *,
    package: str = "",
) -> dict[str, str]:
    """Keep both endpoints and any package export inside one parse budget."""
    files = (*paths, package) if package else paths
    checked = _verified(files, docs, texts, openings)
    if (
        len(checked) != len(files)
        or sum(len(s.encode()) for s in checked.values()) > _FILE_BYTES
        or any("\r" in s.replace("\r\n", "") for s in checked.values())
    ):
        return {}
    return checked


def _same_language(path: str, other: str) -> bool:
    return PurePosixPath(path).suffix == PurePosixPath(other).suffix or (
        script_source(path) and script_source(other)
    )


def _test_matches(path: str, tests: Collection[str], catalog: FileCatalog) -> bool:
    name = PurePosixPath(path).stem
    stems = {name, "test_" + name, name + "_test", name + ".test", name + ".spec"}
    return (
        all(_same_language(path, test) for test in tests)
        and any(PurePosixPath(test).stem in stems for test in tests)
        and sum(PurePosixPath(m.path).stem == name for m in catalog._modules) == 1
    )


def _test_candidates(
    matches: list[passages.Match], tests: dict[str, str], catalog: FileCatalog
) -> list[passages.Match]:
    # With no implementation hit, ask for independent agreement between
    # the strongest passage and one unambiguous test basename.
    top = matches[0]
    if len(matches) < 2 or top.score <= matches[1].score or not top.local:
        return []
    if not _test_matches(top.path, tests, catalog):
        return []
    eligible = [m for m in matches if m.score > 0 and _same_language(top.path, m.path)]
    if len(eligible) > 3 and eligible[2].score == eligible[3].score:
        return []
    return eligible[:3]


def _candidates(
    matches: list[passages.Match], preview: dict[str, str], *, limit: int = 3
) -> list[passages.Match]:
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
    if len(order) > limit and scores[order[limit - 1]] == scores[order[limit]]:
        return []
    return [ranked[p] for p in order[:limit]]


class _Line(NamedTuple):
    number: int
    size: int
    words: set[str]
    weight: float


def _lines(
    match: passages.Match,
    lines: list[str],
    weights: dict[str, float],
    code: terms.Document | None = None,
    *,
    require_all: bool = False,
    bodies: tuple[range, ...] | None = None,
    prose: Mapping[int, bytearray] | None = None,
) -> tuple[int, ...]:
    if not match.windows:
        return ()
    window = max(match.windows, key=match.windows.__getitem__)
    width = passages.SECTION_LINES
    start = window * width
    options = []
    # Include one adjacent section on each side of a two-section passage.
    first = max(0, window - 1)
    offset = code.layout.ends[first - 1] if code and first else 0
    for i in range(first * width, min(len(lines), start + 3 * width)):
        line = lines[i].strip()
        if code:
            # The code mask counts every token before trimming or skipping a line.
            tokens = list(terms._tokens(lines[i], {}))
            mask = prose.get(i) if prose else None
            words = {
                w
                for k, (w, pos) in enumerate(tokens, offset)
                if w in weights
                and (not mask or not mask[len(lines[i][:pos].encode())])
                and (terms._body_word(code, k) if bodies is not None else code.layout.code[k] == 1)
            }
            offset += len(tokens)
        else:
            words = {w for w, _ in terms._tokens(line, {}) if w in weights}
        if not 3 <= len(line) <= 124 or not line.replace("\t", "").isprintable():
            continue
        if words and (bodies is None or any(i + 1 in area for area in bodies)):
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
    if require_all and not seen.issuperset(weights):
        return ()
    return tuple(sorted(chosen))


def _vector_head(openings: dict[str, dict[str, Any]]) -> tuple[str, int]:
    # Use the first search result, before filtering out tests and documents.
    path = next(iter(openings), "")
    row = openings.get(path, {})
    if (
        row.get("via") != "both"
        or type(row.get("lexical_rank")) is not int
        or row["lexical_rank"] < 1
        or type(row.get("vector_rank")) is not int
        or row["vector_rank"] != 1
        or any(r.get("vector_rank") == 1 for p, r in openings.items() if p != path)
    ):
        return "", 0
    # Require a visible line before taking a slot. The full text must
    # still agree with the opening before this number can be returned.
    for row_text in row["body"].removesuffix("\n").split("\n"):
        n, _, raw = row_text.partition("\t")
        line = raw.strip()
        if line.replace("\t", " ").isprintable() and 3 <= len(line.encode()) <= 124:
            return path, int(n)
    return "", 0


def _compare(
    request: file_linked_preview.Assessment,
    matches: list[passages.Match],
    *,
    compound: bool,
    vector_head: str = "",
) -> tuple[list[passages.Match], str]:
    query, sources, preview = request.query, request.sources, request.preview
    if all(_TEST_PATH.search(p) for p in preview):
        return ([] if compound else _test_candidates(matches, preview, sources.catalog)), ""
    lead = matches[0]
    if compound:
        # The sole hit still leads if another file ties it.
        if len(preview) == 1 and any(m.score == lead.score and m.path in preview for m in matches):
            return [], ""
        if request.pair:
            return [], ""
    selected = _candidates(matches, preview)
    if (
        len(selected) < 2
        or lead.path in preview
        or lead.local
        or not lead.literals
        or lead.score == matches[1].score
    ):
        # Local words can miss the operation that led both search and the vector leg.
        # Keep it for inspection without breaking a tie at the new cutoff.
        if (
            not compound
            and len(selected) == 3
            and vector_head in preview
            and all(m.path != vector_head for m in selected)
            and (head := next((m for m in matches if m.path == vector_head), None))
            and head.windows
            and (retained := _candidates(matches, preview, limit=2))
        ):
            return [*retained, head], ""
        return selected, ""

    # A quoted diagnostic can outrank the operation that raised it.
    # Reserve one slot for a clear code match supported by the full text.
    code = terms.ranked(sources._passage_docs, (query,), _digest, code_only=True)
    if len(code) < 2 or code[0].score <= code[1].score or not code[0].local:
        return selected, ""
    path = code[0].path
    if any(m.path == path for m in selected):
        return selected, ""
    if any(m.path == path and m.score * 2 >= lead.score for m in matches):
        if retained := _candidates(matches, preview, limit=2):
            return [code[0], *retained], path
    return selected, ""


def _supports_both(questions: tuple[str, str], files: list[terms.Document]) -> bool:
    left, right = (terms.terms(s, _digest) for s in questions)
    return all(
        any(not words.isdisjoint(d.positions) for d in files)
        for words in (left - right, right - left)
    )


def _verified(
    paths: tuple[str, ...],
    docs: tuple[terms.Document, ...],
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
) -> dict[str, str]:
    by_path = {d.path: d for d in docs}
    checked = {}
    for path in paths:
        source = texts.get(path)
        if type(source) is not str or len(source) > _FILE_BYTES or path not in by_path:
            return {}
        try:
            if _digest(source) != by_path[path].content_digest:
                return {}
        except UnicodeEncodeError:
            return {}
        if path in openings and not _verified_opening(openings[path], source.split("\n")):
            return {}
        checked[path] = source
    return checked


def suggest(
    request: file_linked_preview.Assessment,
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
    *,
    pair_first: bool = False,
) -> LinkedPair | tuple[tuple[str, tuple[int, ...]], ...]:
    query, sources, preview = request.query, request.sources, request.preview
    if query.count("?") == 2:
        from loom import file_question_candidates, file_test_preview

        if mixed := file_test_preview.suggest(request, texts, openings):
            return mixed
        return file_question_candidates.suggest(request, texts, openings, pair_first=pair_first)
    context, _, question = query.rpartition(". ")
    compound = len(list(passages._ASK.finditer(query))) > 1
    questions = file_linked_preview._questions(query) if compound else None
    if (
        not query.endswith("?")
        or query.count("?") != 1
        or (compound and not questions)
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
    ):
        return ()
    docs = sources._passage_docs
    if _claimed(query, sources.catalog):
        # Keep named requests out of passage ranking. A matching key can
        # support a comparison of an option and its reader, never a call.
        if not questions or "@" not in query:
            return ()
        from loom import file_registration_lines

        if not (comparison := file_registration_lines.plan(sources, query, preview)):
            return ()
        shown = comparison.reader or comparison.origin
        opening = openings[shown.path]
        if (opening["start_line"], opening["end_line"]) != (shown.start, shown.end):
            return ()
        verified = _verified(comparison.paths, docs, texts, openings)
        return file_registration_lines.suggest(sources, query, comparison, verified)
    matches = request.matches
    if not matches:
        return ()
    leader, opening_line = _vector_head(openings) if not compound else ("", 0)
    selected, code_path = _compare(request, matches, compound=compound, vector_head=leader)
    if questions and not selected and len(preview) == 1:
        from loom import file_field_comparison

        if not (field := file_field_comparison.plan(request, questions)):
            return ()
        target = field.edge.target
        visible = openings[target.path]
        if visible["symbol"] or visible["kind"] != "other":
            if (visible["start_line"], visible["end_line"]) != (target.start, target.end):
                return ()
        documents = [doc for doc in docs if doc.path in field.paths]
        if not _supports_both(questions, documents):
            return ()
        verified = _verified(field.paths, docs, texts, openings)
        evidence = file_field_comparison.suggest(sources, field, verified)
        if (
            pair_first
            and evidence
            and (
                pair := file_field_comparison.method_pair(
                    sources.catalog, field, verified, visible["kind"], visible["body"]
                )
            )
        ):
            return pair
        return evidence
    paths = tuple(m.path for m in selected)
    if len(paths) < 2 or not _locations(query, paths):
        return ()
    by_path = {d.path: d for d in docs}
    if questions and not _supports_both(questions, [by_path[p] for p in paths]):
        return ()
    weights = {}
    for word in {w for w, _ in terms._tokens(query, {})}:
        key = _digest(word)
        frequency = sum(key in d.positions for d in docs)
        weights[word] = log1p((len(docs) + 0.5) / (frequency + 0.5))
    checked = _verified(paths, docs, texts, openings)
    if not checked:
        return ()
    result: list[tuple[str, tuple[int, ...]]] = []
    for match in selected:
        lines = checked[match.path].split("\n")
        numbers = _lines(
            match, lines, weights, by_path[match.path] if match.path == code_path else None
        )
        if not numbers and len(result) == 2 and not code_path and match.path == leader:
            numbers = (opening_line,)
        if not numbers:
            return ()
        result.append((match.path, numbers))
    return tuple(result)
