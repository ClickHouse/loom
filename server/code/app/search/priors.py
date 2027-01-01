"""The post-fusion rank priors, deterministic and LLM-free: the fusion signals
(path noise, stem affinity, embedded identifiers, file coherence, the fan-in
prior, the settings-catalogue penalty), the chunk-kind prior, the outcome boost
and the personal tie-break. Each multiplies a relevance score by a bounded
factor, except the `functions_first` kind prior's order of a long question; none
decides abstention."""

from __future__ import annotations

import logging
import math
import re
from collections import deque
from collections.abc import Iterable, Iterator
from functools import lru_cache
from typing import Any

from server.code.app import fan_in as code_fan_in
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.extract.treesitter import lang_for_path
from server.code.domain.idents import embedded_idents
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.query_trim import text_outside_citations
from server.code.domain.index.test_conventions import (
    TS_TEST_VARIANT,
    in_type_test_dir,
    is_test_unit_path,
)
from server.code.domain.search_scope import glob_to_re2, split_globs
from server.code.domain.units import CodeUnit
from server.code.store.index import is_generated_path
from server.core.datetimes import naive_utc_now
from server.core.diagnostics import public_diagnostics
from server.core.errors import ValidationError
from server.settings import settings

logger = logging.getLogger(__name__)


def _catalogue_penalty(work: dict[str, Any], *, prose: bool) -> float:
    """The fusion-signal multiplier for a settings-catalogue unit on this question —
    `code_search_catalogue_penalty` for the kinds in `code_search_catalogue_kinds`, else
    1.0 (untouched)."""
    from server.code.domain.index.question_kind import kind_allowed

    pen = float(settings.code_search_catalogue_penalty)
    if (
        pen == 1.0
        or not prose
        or not kind_allowed(
            str(work.get("question_kind") or "other"),
            settings.code_search_catalogue_kinds,
        )
    ):
        return 1.0
    work["catalogue_penalty_milli"] = int(round(pen * 1000))
    return pen


def _user_tiebreak(units: list[CodeUnit], recent_dirs: list[str]) -> tuple[list[CodeUnit], bool]:
    """Stable-sort adjacent near-ties (<5% relative score gap) toward paths
    sharing a directory prefix with the user's recent work. Never reorders
    across a real score gap."""
    applied = False
    out = list(units)
    i = 0
    while i < len(out) - 1:
        a, b = out[i], out[i + 1]
        gap = abs(a.score - b.score) / max(abs(a.score), 1e-9)
        if gap < 0.05:
            a_match = _dir_match(a.path, recent_dirs)
            b_match = _dir_match(b.path, recent_dirs)
            if b_match and not a_match:
                out[i], out[i + 1] = b, a
                applied = True
                i += 2
                continue
        i += 1
    return out, applied


def _dir_match(path: str, recent_dirs: list[str]) -> bool:
    parent = path.rsplit("/", 1)[0] if "/" in path else path
    return any(parent.startswith(d) or d.startswith(parent) for d in recent_dirs)


# ---- fusion rank priors: post-fusion path / definition signals that lift
# recall@10 over plain RRF, all deterministic and LLM-free. Path-noise prior:
# test/example/fuzzer code is indexed on purpose (agents ask "how is X tested"), but for
# a conceptual question the implementation should outrank its tests — demote, never
# drop.
_NOISE_DIR_RE = re.compile(r"(?:^|/)(?:tests?|examples?|fuzzers|benchmarks)(?:/|$)")
_NOISE_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]+|[^/]+_(?:test|fuzz))\.(?:h|hpp|cpp|cc|cxx)$")
_PROSE_NOISE_DIR_RE = re.compile(r"(?:^|/)(?:bench|benches|__tests__|__mocks__)(?:/|$)")
# Test runners can use any source extension. Also protect mirrored test modules.
_TEST_SUPPORT = re.compile(
    r"(?:^|/)(?:e2e|cypress|__tests__|(?:[^/]+[_-])?(?:tests?|specs?))(?:/|\.[^/]+$)", re.I
)
_PROSE_NOISE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_(?:test|fuzz))\.(?:py|go|rs|ts|js)$"
    r"|\.(?:test|spec|servertest|clienttest|stories|bench)\.(?:ts|tsx|js|jsx|mjs|cjs)$"
)


def _noise_path(path: str, *, prose: bool = False, preview_match: bool = False) -> bool:
    """Tests and benchmarks alongside the implementation lose rank on prose searches."""
    if _NOISE_DIR_RE.search(path) or _NOISE_FILE_RE.search(path):
        return True
    if not prose:
        return False
    if _PROSE_NOISE_DIR_RE.search(path) or in_type_test_dir(path):
        return True
    if not (_PROSE_NOISE_RE.search(path) or TS_TEST_VARIANT.search(path)):
        return False
    # A test beside the source can identify the implementation even when its name differs.
    return not (
        preview_match
        and is_test_unit_path(path)
        and not _TEST_SUPPORT.search(path, 0, path.rfind("/") + 1)
    )


# A tour is about the repository, not its license, its locale tables or its scripts.
_ORIENT_PERIPHERAL_RE = re.compile(
    r"(?:^|/)(?:LICENSE|COPYING|NOTICE|AUTHORS)(?:\.[^/]+)?$"
    r"|(?:^|/)(?:locales?|i18n|scripts)(?:/|$)",
    re.I,
)
_LOCKFILE_RE = re.compile(
    r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|bun\.lockb?|go\.sum|"
    r"(?:yarn|Cargo|poetry|uv|pdm|Pipfile|composer|Gemfile|deno|flake|mix|pubspec)\.lock|"
    r"Package\.resolved|packages\.lock\.json|gradle\.lockfile)$"
)
_LOCK_PENALTY = 0.1
_AUX_PENALTY = 0.25
_ORIENT_AUX = 0.1
_ENTRY_LIFT = 0.2
_SYMBOL_LIFT = 0.35
_BUNDLE_INTENT = frozenset(
    "bundle bundles bundled bundler compiled generated minify minified minifier minification "
    "dist distribution".split()
)
_BENCH_INTENT = frozenset({"bench", "benches", "benchmark", "benchmarks", "benchmarking"})
_LOCK_INTENT = frozenset({"lockfile", "lockfiles", "yarn", "pnpm", "shrinkwrap"})
# Read from the text: `code_tokens` drops "a" and repeated words, so "lock a file" would match.
_LOCK_FILE_PHRASE_RE = re.compile(r"\block[\s_-]+files?\b", re.IGNORECASE)
_PROJECT = r"(?:(?:this|the|our|a) )?(?:codebase|repository|repo|project)"
_ORIENTATION_RE = re.compile(
    rf"(?:please )?(?:(?:can|could) you )?(?:"
    rf"(?:(?:(?:give|show) me |provide )?(?:an? )?(?:tour|overview|orientation)(?: of| to| for)?"
    rf"|walk me through) {_PROJECT}"
    rf"|where does {_PROJECT} (?:start|begin)"
    rf"|how is {_PROJECT} (?:organized|structured)"
    rf"|(?:(?:what|where) is )?{_PROJECT}(?:'s)? (?:tour|overview|orientation|entry point|layout)"
    rf"|(?:what|where) is the entry point (?:of|for) {_PROJECT}"
    r")[.?!]*",
    re.I,
)


def _project_question(query: str) -> bool:
    # A suffix such as "this project start?" can follow a specific subject.
    return bool(_ORIENTATION_RE.fullmatch(" ".join(query.split())))


# 0.35 with tests/ and ci/ in the corpus: a grid on the C++ conceptual fixture (penalty
# {0.5, 0.35, 0.25}) read r@5 0.741/0.769/0.769, r@10 0.801/0.810/0.810 — knee at 0.35,
# recovering most of the dilution the larger corpus caused (0.778 without tests/ and
# ci/). Test-intent queries skip this penalty, so the multilang lane is unaffected
# (0.500 either way).
_NOISE_PENALTY = 0.35


# Settings catalogues — one definition per setting, every domain word of the repository
# on one file. For a responsibility question they are the nearest text and never the
# mechanism.
_CATALOGUE_FILE_RE = re.compile(
    r"(?:^|/)(?:Settings|SettingsChangesHistory|ServerSettings|MergeTreeSettings|"
    r"FormatFactorySettings|SettingsEnums|SettingsObsoleteMacros)\.(?:cpp|h)$"
)


# Prose files — documentation, release notes, changelogs — by extension or by a
# changelog-style name. Only published HTML uses the directory name.
# A bug report's words are the ones the release notes repeat, so prose
# outranks the source it describes: asked with public bug reports, a prose file
# ranked first on a quarter of them although every fix changed only source.
_PROSE_EXT_RE = re.compile(r"\.(?:md|mdx|markdown|rst|adoc|txt)$", re.I)
# The same markup in a template or a hand-written page can be the implementation.
_PUBLISHED_HTML_RE = re.compile(r"(?:^|/)(?:_site|_build/(?:dir)?html)/.+\.html?$", re.I)
_PROSE_NAME_RE = re.compile(
    r"(?:^|/)(?:CHANGELOG|CHANGES|HISTORY|NEWS|RELEASE[-_]?NOTES)(?:\.[a-z]+)?$", re.I
)
_CODE_EXT_RE = re.compile(r"\.(?:py|pyi|h|hpp|c|cc|cpp|cxx|go|rs|ts|tsx|js|jsx|java|kt|sql|sh)$")

# Query tokens that mean the asker wants documentation; the prose penalty skips them
# (see asks_for_docs).
_DOC_INTENT_TOKENS = frozenset(
    {
        "doc",
        "docs",
        "documentation",
        "documented",
        "readme",
        "changelog",
        "release",
        "releases",
        "guide",
        "tutorial",
        "manual",
    }
)


def is_prose_path(path: str) -> bool:
    """True for a documentation or release-notes file (`CMakeLists.txt` is build code)."""
    if path.rsplit("/", 1)[-1].lower() == "cmakelists.txt":
        return False
    if _PROSE_EXT_RE.search(path) or _PUBLISHED_HTML_RE.search(path):
        return True
    return bool(_PROSE_NAME_RE.search(path)) and not _CODE_EXT_RE.search(path)


def _prose_penalty(*, eligible: bool) -> float:
    """The fusion-signal multiplier for a prose file on this question:
    `code_search_prose_penalty` unless the search is constrained to paths or is a
    symbol lookup (the caller chose what to read), else 1.0."""
    pen = float(settings.code_search_prose_penalty)
    return pen if eligible else 1.0


def _generated_penalty(*, eligible: bool) -> float:
    """The fusion-signal multiplier for a generated file on this question:
    `code_search_generated_penalty` unless the search is constrained to paths or is a
    symbol lookup (the caller chose what to read), else 1.0."""
    pen = float(settings.code_search_generated_penalty)
    return pen if eligible else 1.0


@lru_cache(maxsize=4)
def _compiled_globs(csv: str) -> tuple[tuple[re.Pattern[str], ...], tuple[str, ...]]:
    """`code_search_generated_globs` compiled, and the reason for each glob `glob_to_re2`
    refuses, which is left out so a typo in the setting does not fail every search. An
    unclosed `{` leaves out the globs after it too."""
    out: list[re.Pattern[str]] = []
    refused: list[str] = []
    for glob in split_globs(csv):
        try:
            out.append(re.compile(glob_to_re2(glob)))
        except (ValidationError, re.error) as e:
            refused.append(f"{glob!r} left out: {e}")
    return tuple(out), tuple(refused)


# The last four values whose refused globs were logged, as many as `_compiled_globs`
# keeps. A search where diagnostics are not public logs none and adds none, so the next
# public search logs them.
_GLOBS_SAID: deque[str] = deque(maxlen=4)


def _generated_globs(csv: str) -> tuple[re.Pattern[str], ...]:
    """`_compiled_globs`, its refused globs logged once per value while it is one of the
    last four logged."""
    patterns, refused = _compiled_globs(csv)
    if refused and csv not in _GLOBS_SAID and public_diagnostics():
        _GLOBS_SAID.append(csv)
        for line in refused:
            logger.warning("code_search_generated_globs: %s", line)
    return patterns


def is_generated_file(path: str) -> bool:
    """A generated file: a path shape `is_generated_path` knows (the rule code.symbol
    ranks by) or a path one of `code_search_generated_globs` matches."""
    if is_generated_path(path):
        return True
    return any(p.search(path) for p in _generated_globs(settings.code_search_generated_globs))


# Stem affinity: rank-time prior for query keywords matching the file stem /
# parent directory. The BM25 leg already indexes path tokens, but diluted
# among content lexemes; this rewards the path match at ranking strength.
_STEM_BOOST_CAP = 0.25  # x(1+cap) at full keyword<->path overlap


_QUERY_STOPWORDS = frozenset(
    "the a an and or of in on for to is are was does do how what when where "
    "why which who with that this its from into code files".split()
)


# File coherence: several independent chunks of one file scoring means the
# FILE is about the query; concentrate that evidence on its best chunk
# (the mirror image of _diversify, which spreads slots across units).
_COHERENCE_FRAC = 0.25  # best chunk of the strongest file gains <=25% of max


# Embedded-symbol affinity: an NL query that names an identifier inline ("how does PipelineExecutor
# schedule ...") should prefer units BELONGING to that symbol (u.symbol is the unit's qualified
# scope — real metadata, not a content regex). Measured ~neutral on the n=36 bench (the lexical leg
# + stem affinity already cover the common case); kept half-strength for corpora/configs where path
# tokens are weaker lexical evidence.
_EMBEDDED_SYMBOL_BOOST = 0.30  # x(1+boost) when the unit's scope matches


# Query tokens that mean the asker WANTS test/CI code. The path-noise penalty exists
# because test files drown out implementation answers for implementation questions — but
# with tests/ and ci/ indexed, a question ABOUT the tests would have its best candidates
# halved (on the multilang lane, r@10 goes 1/5 -> 4/5 with the penalty disabled for
# these queries).
_TEST_INTENT_TOKENS = frozenset(
    {
        "test",
        "tests",
        "testing",
        "pytest",
        "fixture",
        "fixtures",
        "integration",
        "stateless",
        "regression",
        "flaky",
        "harness",
        "suite",
        "ci",
        "workflow",
        "workflows",
        "praktika",
        "runner",
        "pipeline",
    }
)


# A question with more lexemes than `code_search_query_max_tokens` is an issue body. A
# pasted report holds a test or a documentation word for where the fault showed (an
# application called `test1`, a traceback path, `pytest: 7.1` in a version listing, a
# `docs.` host, "the following test fails"), so only its opening can ask for tests or
# documentation: the title of a report, or the request a long prompt starts with. A
# title fits in 16 lexemes. The opening is of the question as sent: a template heading
# before the title (`Describe what's wrong`) spends lexemes of it, where the long
# question trim reads the text without its headings, so a templated body is more often
# ranked as a report. The prose of a report is searched in its place only when its
# opening asks for the same (`pipeline._search_text`).
_INTENT_HEAD_LEXEMES = 16


def _is_long(tokens: list[str]) -> bool:
    """True when a question's lexemes (`tokens`) outnumber `code_search_query_max_tokens`:
    it is long enough to be an issue body. The length is all that is read: a design
    question or a task prompt of that length is long too."""
    cap = int(settings.code_search_query_max_tokens)
    return 0 < cap < len(tokens)


_CI_REPORT = re.compile(
    r"^(?:\[ci(?= (?:crash|error|failure)\][ \t]+\S)"
    r"|(?=[^.!?\r\n]*\blocally,? (?:but|yet) )"
    r"[^.!?\r\n]*\b(?:in|on) ci(?=[.!][ \t]+(?:how|what|when|where|which|why)\b))",
    re.IGNORECASE | re.ASCII,
)
_CI_TOPIC = re.compile(
    r"^_*(?:(?:re|unit|doc|py|g|conf|server|client)?test|"
    r"(?:ci|jobs?|builds?|stages?|steps?|actions?|checks?|logs?|runners?|pipelines?|"
    r"suites?|harness(?:es)?|workflows?|specs?|assertions?|mocks?|coverage|"
    r"jest|vitest|mocha|junit|rspec|cypress|playwright|e2e)_*$)"
)


def _intent_head(tokens: list[str]) -> frozenset[str]:
    """Those of a question's lexemes (`tokens`) that can say what it asks for: all of
    them, or the first `_INTENT_HEAD_LEXEMES` when the question is long enough to be an
    issue body. The length is the question's own: a request's `extra_terms`, which the
    long question trim counts with it, say nothing of what is asked."""
    return frozenset(tokens[:_INTENT_HEAD_LEXEMES] if _is_long(tokens) else tokens)


def _intent_lexemes(query: str, tokens: list[str]) -> frozenset[str]:
    if "ci" in tokens and not _is_long(tokens) and (report := _CI_REPORT.match(query)):
        # Only the matched occurrence names the setting. A second CI reference,
        # even inside an identifier, can still ask for the job itself.
        end = report.end()
        rest = code_tokens(query[: end - 2] + query[end:])
        if not any(_CI_TOPIC.match(word) for word in rest):
            return frozenset(tokens) - {"ci"}
    head = _intent_head(tokens)
    # A documentation word that a long report only writes inside a link is a
    # citation of a page, which is where the fault was described.
    if _is_long(tokens) and head & _DOC_INTENT_TOKENS:
        outside = frozenset(code_tokens(text_outside_citations(query)))
        head = frozenset(t for t in head if t not in _DOC_INTENT_TOKENS or t in outside)
    return head


def asks_for_tests(query: str) -> bool:
    """True when `query` asks for test or CI code (see `_TEST_INTENT_TOKENS`)."""
    return bool(_intent_lexemes(query, code_tokens(query)) & _TEST_INTENT_TOKENS)


def asks_for_docs(query: str) -> bool:
    """True when `query` asks for documentation (see `_DOC_INTENT_TOKENS`)."""
    return bool(_intent_lexemes(query, code_tokens(query)) & _DOC_INTENT_TOKENS)


def _asks_for_lockfile(query: str, intent: frozenset[str]) -> bool:
    """True for a lockfile. "lock" alone is a mutex, and "file lock" is a lock on a file."""
    if intent & _LOCK_INTENT:
        return True
    joined, phrases = _LOCK_FILE_PHRASE_RE.subn("lockfile", query)
    return phrases > 0 and bool(_intent_lexemes(joined, code_tokens(joined)) & _LOCK_INTENT)


def _asks_for_auxiliary(query: str, intent: frozenset[str]) -> bool:
    if intent & (_TEST_INTENT_TOKENS | _DOC_INTENT_TOKENS | _BENCH_INTENT):
        return True
    return _asks_for_lockfile(query, intent)


def asks_for_implementation(query: str, intent: frozenset[str] | None = None) -> bool:
    """Explicit requests for a file or auxiliary code keep their order."""
    if intent is None:
        intent = _intent_lexemes(query, code_tokens(query))
    return not _asks_for_auxiliary(query, intent) and not query_names_file(query)


def package_lookup_allowed(query: str) -> bool:
    """A CI observation can change the order without paying for manifest reads."""
    return asks_for_implementation(query, _intent_head(code_tokens(query)))


def is_orientation_query(query: str) -> bool:
    """A question about the repository as a whole, such as where it starts."""
    return _project_question(query) and asks_for_implementation(query)


def _minified_ranges(ranked: list[CodeUnit]) -> set[tuple[str, int, int]]:
    """A split line shares its range across pieces, including its short last piece."""
    from server.code.app.search.script_evidence import _MAX_BODY, _NON_CODE
    from server.code.domain.extract.chunker import continuation_prefixes

    packed = set()
    literal_ranges = set()
    for u in ranked:
        if (
            u.symbol
            or u.kind != "other"
            or not 0 < u.start_line <= u.end_line
            or not 512 <= len(u.body) <= _MAX_BODY
            or detect_by_extension(u.path) != "javascript"
            or u.body.count(";") < 8
        ):
            continue
        # A stylesheet literal can also contain braces and semicolons.
        # The packed line itself must contain code, even under a module header.
        code = _NON_CODE.sub(" ", u.body)
        # A continuation can start inside a script assigned as text.
        opening = code
        for marker in continuation_prefixes():
            if u.body.startswith(marker):
                opening = _NON_CODE.sub(" ", u.body[len(marker) :].partition("\n")[0])
                break
        if re.fullmatch(
            r"\s*(?:(?:const|var|let)\s+)?[\w$.]+\s*(?:=\s*\[?|\()\s*;?\s*",
            opening,
        ):
            literal_ranges.add((u.path, u.start_line, u.end_line))
        if any(
            len(line) >= 512
            and line.count(";") >= 8
            and "}" in line
            and len(re.findall(r"\b(?:function|if)\b|=>", line)) >= 2
            for line in code.split("\n")
        ):
            packed.add((u.path, u.start_line, u.end_line))
    packed.difference_update(literal_ranges)
    # A project can ship only the bundle. Keep it ahead of unrelated prose.
    paths = {path for path, _, _ in packed}
    if paths and any(
        u.kind == "function"
        and u.symbol
        and u.path not in paths
        and detect_by_extension(u.path) in {"javascript", "typescript"}
        and _source_mention(u.path)
        and not is_generated_file(u.path)
        for u in ranked
    ):
        # A short factory between packed modules need not itself be long.
        # Require the boundary of a numbered array of module factories.
        packed.update(
            (u.path, u.start_line, u.end_line)
            for u in ranked
            if u.path in paths
            and u.kind == "other"
            and not u.symbol
            and re.match(r"^},\{[^{};\r\n]{0,256}\}\],\d+:\[function\([\w$,]+\)\{\r?\n", u.body)
        )
        return packed
    return set()


def _stem_factor(
    path: str, keywords: frozenset[str], path_parts: dict[str, frozenset[str]]
) -> float:
    parts = path_parts.get(path)
    if parts is None:
        head, _, name = path.rpartition("/")
        stem = name.rsplit(".", 1)[0]
        parent = head.rsplit("/", 1)[-1]
        parts = frozenset(code_tokens(f"{parent} {stem}"))
        path_parts[path] = parts
    return 1.0 + _STEM_BOOST_CAP * len(keywords & parts) / len(keywords)


def _implementation_factor(
    unit: CodeUnit, keywords: frozenset[str], entry_paths: frozenset[str], *, orient: bool
) -> float:
    """Lift an entry file or a named definition once, even when both match."""
    if _LOCKFILE_RE.search(unit.path):
        return _LOCK_PENALTY
    if orient and _ORIENT_PERIPHERAL_RE.search(unit.path):
        return _ORIENT_AUX
    if is_ci_or_docs_path(unit.path):
        return _ORIENT_AUX if orient else _AUX_PENALTY
    if unit.symbol and unit.symbol.rsplit("::", 1)[-1].lstrip("_~").lower() in keywords:
        return 1.0 + _SYMBOL_LIFT
    return 1.0 + _ENTRY_LIFT if unit.path in entry_paths else 1.0


def _apply_fusion_signals(
    ranked: list[CodeUnit],
    query: str,
    *,
    prior_cap: float = 0.0,
    catalogue_penalty: float = 1.0,
    prose_penalty: float = 1.0,
    generated_penalty: float = 1.0,
    prose: bool = True,
    file_preview: bool = False,
    entry_paths: frozenset[str] = frozenset(),
) -> list[CodeUnit]:
    """Path-noise penalty, stem affinity, embedded-identifier boost, file coherence —
    and, when `prior_cap` > 0, the fan-in prior: x(1 + cap * log1p(fan_in) / log1p(max
    fan_in in the pool)), read from CodeUnit.fan_in, skipped under test intent and on
    noise paths (the same two exemptions as the penalty), never applied to a unit
    without callers. Calibration ran before this on the raw fusion, so abstention is
    unaffected. Default cap 0 = the prior is not computed."""
    if not ranked:
        return ranked
    tokens = code_tokens(query)
    q_tokens, intent = frozenset(tokens), _intent_lexemes(query, tokens)
    test_intent = bool(intent & _TEST_INTENT_TOKENS)
    if intent & _DOC_INTENT_TOKENS:
        prose_penalty = 1.0
    keywords = frozenset(t for t in q_tokens if len(t) > 2 and t not in _QUERY_STOPWORDS)
    embedded = embedded_idents(query)
    eligible = prose and not _asks_for_auxiliary(query, intent)
    mentions = tuple(_file_mentions(query)) if eligible else ()
    implementation = eligible and not mentions
    # A traceback can name both the source and the test that called it.
    penalize_test_files = implementation or any(_source_mention(name) for name in mentions)
    orient = implementation and _project_question(query)
    # Attached file references can include an editor prefix or a line anchor.
    script_query = (
        query
        if implementation
        and q_tokens.isdisjoint(_BUNDLE_INTENT)
        and not re.search(r"[\w-]\.[mc]?[jt]sx?\b", query, re.I)
        else ""
    )
    minified = _minified_ranges(ranked) if script_query else set()
    # A preview chooses files before declarations. A common word matching one
    # symbol can otherwise displace a better match for the whole question.
    compare_files = file_preview and implementation and not orient
    symbol_keywords = frozenset() if compare_files else keywords
    # Coherence adds up evidence by file. Apply the same path penalty to all
    # its matches once both legs agree on at least one unit in the file.
    supported = {u.path for u in ranked if u.via == "both"} if compare_files else set()
    max_fan_in = max((u.fan_in for u in ranked), default=0) if prior_cap > 0 else 0
    path_parts: dict[str, frozenset[str]] = {}
    scored: list[tuple[CodeUnit, float]] = []
    for u in ranked:
        s = u.score
        noisy = _noise_path(u.path, prose=penalize_test_files, preview_match=u.path in supported)
        if not test_intent and noisy and not (prose and intent & _BENCH_INTENT):
            s *= _ORIENT_AUX if orient else _NOISE_PENALTY
        if implementation and not noisy:
            factor = _implementation_factor(u, symbol_keywords, entry_paths, orient=orient)
            if not u.symbol and (u.path, u.start_line, u.end_line) in minified:
                factor = min(factor, _AUX_PENALTY)
            s *= factor
        if catalogue_penalty != 1.0 and _CATALOGUE_FILE_RE.search(u.path):
            s *= catalogue_penalty
        if prose_penalty != 1.0 and is_prose_path(u.path):
            s *= prose_penalty
        if generated_penalty != 1.0 and not test_intent and is_generated_file(u.path):
            s *= generated_penalty
        if max_fan_in and u.fan_in > 0 and not test_intent and not noisy:
            s *= code_fan_in.prior_factor(u.fan_in, max_fan_in, prior_cap)
        if keywords:
            s *= _stem_factor(u.path, keywords, path_parts)
        if embedded and u.symbol:
            comps = {c.lstrip("~").lower() for c in u.symbol.split("::")}
            if comps & embedded:
                s *= 1.0 + _EMBEDDED_SYMBOL_BOOST
        scored.append((u, s))
    return _with_file_coherence(scored, script_query="" if file_preview else script_query)


def _with_file_coherence(
    scored: list[tuple[CodeUnit, float]], *, script_query: str
) -> list[CodeUnit]:
    """The units at their adjusted scores, each file's leading unit raised by its file's
    share of the evidence, sorted. Coherence reads the penalty/affinity-adjusted scores,
    so a saturated test file cannot buy its way back in through chunk count."""
    max_s = max(s for _, s in scored)
    file_sum: dict[str, float] = {}
    best_idx: dict[str, int] = {}
    for i, (u, s) in enumerate(scored):
        file_sum[u.path] = file_sum.get(u.path, 0.0) + s
        if u.path not in best_idx or s > scored[best_idx[u.path]][1]:
            best_idx[u.path] = i
    if "{" in script_query:
        from server.code.app.search.script_options import prefer_option_checks

        prefer_option_checks(scored, best_idx, script_query)
    max_file_sum = max(file_sum.values()) or 1.0

    out: list[CodeUnit] = []
    for i, (u, s) in enumerate(scored):
        if best_idx[u.path] == i:
            s += _COHERENCE_FRAC * max_s * (file_sum[u.path] / max_file_sum)
        out.append(u.model_copy(update={"score": round(s, 6)}))
    out.sort(key=lambda u: -u.score)
    return out


# ---- chunk-kind prior -------------------------------------
# The index carries five chunk kinds (chunker.py): function, class_skeleton,
# comment_block, file_header, other. A file_header is the include block and the
# namespace opener — it names every type the file touches, so for a conceptual question
# it ranks on vocabulary it merely mentions; the function that implements the mechanism
# ranks on the same words and adds nothing the header lacks except the answer. On a
# large namespace: function 852k chunks, other 653k, file_header 119k, class_skeleton
# 100k. The prior multiplies the fused, signal-adjusted score by a per-kind factor. It
# is multiplicative and bounded because uncapped additive structural boosts distort a
# ranking (a term worth more than the usable score band lifts every row that carries it
# over every row that does not). The strongest demotion is x0.6 and the strongest
# promotion x1.15, both inside the fusion-signal band. Gates, in order:
#   - the query names a file or a path ("src/IO/WriteBufferFromS3.cpp",
#     "parseQuery.cpp:120"): the asker wants that file's chunks whatever
#     their kind — no prior;
#   - test intent (see asks_for_tests): test bodies are mostly `other`
#     chunks (SQL, shell, pytest functions the C++ chunker never sees as
#     functions) — no prior, as with the path-noise penalty;
#   - structural phrasing ("the class that ...", "struct holding ...",
#     "function that ...", "method ..."): the asker named a kind; that kind
#     gets x(1 + _STRUCTURAL_KIND_BOOST) and the table is not applied — the
#     two would otherwise stack on functions and cancel on classes.
# Tables: "default" is the design's table; "flat" halves every distance from 1.0; "structural" is
# the identity table with only the phrasing rule; "functions_first" has flat's factors
# and ranks a long question (see _is_long) functions first, without the bound (see
# _functions_first). Two things turn that rule off:
#   - the question's opening asks for tests (the gate above) or for documentation: the
#     bounded table stays;
#   - the search has a reranker to call, which orders the first units itself: the
#     question takes the path of a shorter one, and keeps it when that call is then
#     skipped under a budget, cut or fails open.
# The deployment setting chooses the table; CodeSearchInput.kind_prior overrides it per
# request. The kind Enum8 is already selected by both legs: no SQL change, zero extra bytes.
_KIND_PRIOR_TABLES: dict[str, dict[str, float]] = {
    "default": {
        "function": 1.0,
        "class_skeleton": 0.95,
        "other": 0.85,
        "comment_block": 0.8,
        "file_header": 0.6,
    },
    "flat": {
        "function": 1.0,
        "class_skeleton": 0.975,
        "other": 0.925,
        "comment_block": 0.9,
        "file_header": 0.8,
    },
    "structural": {},
}
# a table of its own: `_apply_kind_prior` tells the tables apart by identity
_KIND_PRIOR_TABLES["functions_first"] = dict(_KIND_PRIOR_TABLES["flat"])


_STRUCTURAL_KIND_BOOST = 0.15  # x1.15 on the kind the query names


# query token -> chunk kind the asker means. "table function" and "window
# function" are ClickHouse SQL vocabulary, not C++ structure; the lexical
# leg still finds the implementing function, and the mined issue lane
# (where that vocabulary is common) is the arm that measures the cost.
_STRUCTURAL_KIND_TOKENS: dict[str, str] = {
    "class": "class_skeleton",
    "struct": "class_skeleton",
    "enum": "class_skeleton",
    "interface": "class_skeleton",
    "function": "function",
    "method": "function",
    "constructor": "function",
    "destructor": "function",
}


_FILE_MENTION_RE = re.compile(
    r"""(?:^|[\s"'`(])([\w./-]+\.\w+)(?::\d+)?(?=\.?(?:$|[\s"'`),;:?!]))"""
)


def _kind_prior_table(requested: str | None) -> dict[str, float] | None:
    """The table a request runs under: the override when given, else the setting;
    None (or {} for "structural") when off. An unknown
    name is treated as off — a typo in an A/B must not silently become an
    arm."""
    name = (requested if requested is not None else settings.code_search_kind_prior) or "off"
    name = str(name).strip().lower()
    if name == "off" or name not in _KIND_PRIOR_TABLES:
        return None
    return _KIND_PRIOR_TABLES[name]


def _file_mentions(query: str) -> Iterator[str]:
    """Qualified paths with any extension and bare names with a known extension."""
    for match in _FILE_MENTION_RE.finditer(query):
        name = match[1]
        if (
            "/" in name
            or lang_for_path(name)
            or detect_by_extension(name)
            or name.lower().endswith((".lock", ".lockb", ".sum"))
            or _LOCKFILE_RE.search(name)
        ):
            yield name


def query_names_file(query: str) -> bool:
    return any(_file_mentions(query))


def _source_mention(path: str) -> bool:
    lang = lang_for_path(path) or detect_by_extension(path)
    return lang not in {"", "config", "doc"} and not (
        _noise_path(path, prose=True) or is_test_unit_path(path) or is_ci_or_docs_path(path)
    )


# The language tags of a path whose units keep the table's score under functions first.
# No file of these holds a function chunk for its other units to follow, except a CMake
# file, which carries the config tag. "" is a language with no parser or a file with no
# extension.
_KEEPS_TABLE_SCORE_LANGS = frozenset(
    {"", "sql", "config", "doc", "css", "prisma", "flatbuffers", "angular_template"}
)


def _keeps_table_score(path: str) -> bool:
    """True when a unit of `path` is not moved behind the functions: its language is one
    of `_KEEPS_TABLE_SCORE_LANGS`, or it is a file of Terraform values (`.tfvars`), which
    holds none of the blocks the HCL lane cuts. The extension is all that is read."""
    lang = lang_for_path(path) or detect_by_extension(path)
    return lang in _KEEPS_TABLE_SCORE_LANGS or path.lower().endswith(".tfvars")


def structural_kind(tokens: Iterable[str]) -> str:
    """The chunk kind a question's lexemes (`tokens`) name ("the class that ..." ->
    class_skeleton; "function that ..." -> function), or "" when none. When
    the query names both a class and a function, the class wins: "the
    method of the class that ..." is a question about the class."""
    kinds = {_STRUCTURAL_KIND_TOKENS[t] for t in tokens if t in _STRUCTURAL_KIND_TOKENS}
    if not kinds:
        return ""
    return "class_skeleton" if "class_skeleton" in kinds else "function"


def _by_table(ranked: list[CodeUnit], table: dict[str, float]) -> list[CodeUnit]:
    """Each unit's score times the table's factor for its kind, stable-sorted."""
    out: list[CodeUnit] = []
    for u in ranked:
        f = table.get(u.kind, 1.0)
        out.append(u.model_copy(update={"score": round(u.score * f, 6)}) if f != 1.0 else u)
    out.sort(key=lambda u: -u.score)
    return out


# How many units of the table's order hold the functions put first: the largest page a
# request can ask for.
_FUNCTIONS_FIRST_DEPTH = 25


def _functions_first(
    ranked: list[CodeUnit], table: dict[str, float]
) -> tuple[list[CodeUnit], bool]:
    """The table's order with the other kinds of a parsed file moved behind the
    functions among its first `_FUNCTIONS_FIRST_DEPTH` units, and whether there was one
    to move. None is moved when those units hold no function, which says the answer is
    not one, or when the ranking holds nothing but functions and units that keep the
    table's score (see `_keeps_table_score`). The moved units share one factor that puts
    the best of them at the score of the lowest of those functions, and none is rounded
    above it: they follow those functions and are served among the ones that score
    below. A unit that keeps the table's score and sat between the best moved unit and
    that function is then served ahead of the moved units it scored below. A later
    stage that sorts by score keeps each of those functions it does not scale down
    ahead of the moved units: per-file saturation leaves a file's best function there
    and can put its later ones, which it multiplies by the decay, behind them."""
    by_table = _by_table(ranked, table)
    head = [u.score for u in by_table[:_FUNCTIONS_FIRST_DEPTH] if u.kind == "function"]
    stays = [u.kind == "function" or _keeps_table_score(u.path) for u in by_table]
    if not head or all(stays):
        return by_table, False
    low = head[-1]
    behind = [u for u, stay in zip(by_table, stays, strict=True) if not stay]
    scale = min(1.0, low / behind[0].score) if behind[0].score > 0 else 1.0
    out = [u for u, stay in zip(by_table, stays, strict=True) if stay]
    out += [u.model_copy(update={"score": min(low, round(u.score * scale, 6))}) for u in behind]
    out.sort(key=lambda u: -u.score)  # stable: a function stays ahead of its level
    return out, True


def _function_report(table: dict[str, float] | None, tokens: list[str]) -> bool:
    return table is _KIND_PRIOR_TABLES["functions_first"] and _is_long(tokens)


def preview_caller_boost_allowed(query: str, table: dict[str, float] | None) -> bool:
    """Caller counts cannot undo the report's function order or rank tests by usage."""
    tokens = code_tokens(query)
    # Like package entries, caller counts require a separate lookup.
    intent = _intent_head(tokens)
    if intent & _TEST_INTENT_TOKENS:
        return False
    return not _function_report(table, tokens) or bool(intent & _DOC_INTENT_TOKENS)


def _apply_kind_prior(
    ranked: list[CodeUnit], query: str, table: dict[str, float], *, reranked: bool = False
) -> tuple[list[CodeUnit], str]:
    """Multiply each unit's score by the table's factor for its kind (or by
    1 + _STRUCTURAL_KIND_BOOST on the kind the query names), stable-sort; a long
    question under the `functions_first` table is ranked functions first instead, unless
    a reranker is to read the ranking (`reranked`) or its opening asks for
    documentation. Returns the reordered list and the score_explanation fragment, which
    ends `:moved` when the ranking held a unit to move behind a function."""
    label = next((k for k, v in _KIND_PRIOR_TABLES.items() if v is table), "custom")
    if not ranked:
        return ranked, f"kind_prior={label}"
    tokens = code_tokens(query)
    intent = _intent_lexemes(query, tokens)
    report = not reranked and _function_report(table, tokens)
    functions_first = report and not intent & _DOC_INTENT_TOKENS
    if not functions_first and query_names_file(query):
        return ranked, f"kind_prior={label}:skip_file"
    if intent & _TEST_INTENT_TOKENS:
        return ranked, f"kind_prior={label}:skip_test_intent"
    if functions_first:
        out, moved = _functions_first(ranked, table)
        return out, f"kind_prior={label}:moved" if moved else f"kind_prior={label}"
    # a report's kind word past its opening is where the fault showed
    named = structural_kind(intent if report else tokens)
    if named:
        out = _by_table(ranked, {named: 1.0 + _STRUCTURAL_KIND_BOOST})
        return out, f"kind_prior={label}:structural={named}"
    if not table:  # "structural": identity table, phrasing rule only
        return ranked, f"kind_prior={label}"
    return _by_table(ranked, table), f"kind_prior={label}"


_BOOST_CAP = 0.35  # max ±35% score adjustment — relevance always dominates


_BOOST_HALF_LIFE_DAYS = 14.0


def outcome_boost_factor(positive: float, negative: float, days_since_positive: float) -> float:
    """Multiplicative score factor in [1-cap, 1+cap] from folded outcomes."""
    decay: float = 0.5 ** (max(days_since_positive, 0.0) / _BOOST_HALF_LIFE_DAYS)
    raw = 0.15 * math.log1p(positive) * decay - 0.15 * math.log1p(negative)
    return float(1.0 + max(-_BOOST_CAP, min(_BOOST_CAP, raw)))


def _apply_outcome_boost(
    units: list[CodeUnit], signals: dict[str, tuple[float, float, Any]]
) -> list[CodeUnit]:

    now = naive_utc_now()
    out = []
    for u in units:
        sig = signals.get(u.unit_id)
        if sig is None:
            out.append(u)
            continue
        pos, neg, last_pos = sig
        days = 3650.0
        if last_pos and getattr(last_pos, "year", 1970) > 1971:
            days = max((now - last_pos).total_seconds() / 86400.0, 0.0)
        factor = outcome_boost_factor(pos, neg, days)
        out.append(u.model_copy(update={"score": round(u.score * factor, 6)}))
    out.sort(key=lambda u: -u.score)
    return out
