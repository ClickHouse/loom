"""Calibration probes sampled from a code namespace's own units.

A documented function is a query and its answer that the repository already wrote:
the first paragraph of its doc comment says what the unit does, the way a question
about it would. `code.calibrate` embeds each such query against its unit (with the
doc comment taken out, so the answer does not contain the question) and against a
unit from another part of the namespace as it is indexed, doc comment included, since
a wrong hit in a search carries its doc comment too. The thresholds then follow the
repository's own language and vocabulary instead of a fixed corpus.
"""

from __future__ import annotations

import hashlib
import random
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from pathlib import PurePosixPath

# not a setting: a paragraph shorter than this names the unit, it does not describe it
_MIN_QUERY_WORDS = 4
# not a setting: a search query is about a sentence; a longer paragraph is cut there
_MAX_QUERY_WORDS = 32
# not a setting: a stratum is a directory two levels deep, the grain a repository's
# components usually sit at
_STRATUM_DEPTH = 2

_LEADER = re.compile(r"^\s*(?:/{2,3}!?|/\*+!?|\*+/?|#+|[rRuUbBfF]{0,2}(?:\"{3}|'{3})|--)\s?")
_TAG = re.compile(r"^[@\\](brief|summary)\s+")
_SECTION = re.compile(
    r"^(?:[@\\:]\w+|(?:Args|Arguments|Returns?|Raises|Yields|Parameters|Example)s?:)"
)
# `end`/`endif` close a block in lower case; a description can start with "End".
_NOT_PROSE = re.compile(r"://|^namespace(?:\s+\w+)?\s*$|(?-i:^(?:end|endif)\b)", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z]{2}")
_NOT_DESCRIPTION = ("todo", "fixme", "xxx", "hack", "copyright", "spdx", "noqa", "type:", "pylint")


@dataclass(frozen=True)
class Unit:
    """A function chunk: its path, the text it was embedded from, its doc comment and
    its name."""

    path: str
    context_text: str
    doc_comment: str = ""
    name: str = ""


@dataclass
class Probes:
    positives: list[tuple[str, str]] = field(default_factory=list)
    distractors: list[tuple[str, str]] = field(default_factory=list)
    # Strata the positives were drawn from: language and directory.
    strata: int = 0


def probe_query(doc_comment: str, name: str = "") -> str:
    """The first paragraph of a doc comment as a search query, or '' when it does not
    describe the unit (too short, a tag, a link, a note to maintainers). A leading `name`
    is dropped: Go opens a doc comment with it, and a question seldom names the unit."""
    words: list[str] = []
    for raw in doc_comment.strip().splitlines():
        # the closer is the two characters `*/`, so a line ending in `src/*` keeps its glob
        line = _TAG.sub("", _LEADER.sub("", raw).strip().removesuffix("*/").strip())
        if not line:
            if words:
                break
            continue
        if _SECTION.match(line):
            break
        if _NOT_PROSE.search(line):
            if words:
                break
            continue
        words.extend(line.split())
    query = " ".join(words).strip("\"' ")
    first, _, rest = query.partition(" ")
    if name and first.rstrip(",.:;") == name:
        query = rest
    if len(query.split()) < _MIN_QUERY_WORDS or query.lower().startswith(_NOT_DESCRIPTION):
        return ""
    if sum(ch.isalpha() or ch.isspace() for ch in query) < 0.8 * len(query):
        return ""
    return " ".join(query.split()[:_MAX_QUERY_WORDS])


# A comment's opening token ahead of its text on the same line (or alone on the line
# before), as `_LEADER` reads them; a docstring's quote may sit right after the `:` of
# its `def`.
_OPENER = re.compile(
    r"(?:(?:/\*+!?|[rRuUbBfF]{0,2}(?:\"{3}|'{3}))[ \t]*\n[ \t]*"
    r"|(?:/{2,3}!?|/\*+!?|\*+|#+|--|[rRuUbBfF]{0,2}(?:\"{3}|'{3}|\"|'))[ \t]*)$"
)
_QUOTE = re.compile(r"\"{3}|'{3}|\"|'")
# A block comment or docstring closed on a line of its own, when no opener names it.
_CLOSING_LINE = re.compile(r"[ \t]*\n[ \t]*(?:\*+/|\"{3}|'{3})[ \t]*(?=\n|$)")


def _closer(opener: str) -> re.Pattern[str]:
    quote = _QUOTE.search(opener)
    token = re.escape(quote.group()) if quote else (r"\*+/" if "*" in opener else "")
    return re.compile(rf"[ \t]*(?:\n[ \t]*)?(?:{token})") if token else _CLOSING_LINE


def _doc_span(body: str, start: int, doc: list[str], limit: int) -> tuple[int, int]:
    """The doc text found at `start`, its opener ahead of it and its closer after it."""
    end = start + len(doc[0])
    if len(doc) > 1 and (last := body.find(doc[-1], end, limit)) >= 0:
        end = last + len(doc[-1])
    opener = _OPENER.search(body, 0, start)
    closing = (_closer(opener.group()) if opener else _CLOSING_LINE).match(body, end)
    return (opener.start() if opener else start), (closing.end() if closing else end)


def _cut(body: str, start: int, end: int) -> str:
    """`body` without [start, end): a line the doc owned goes with it; a line that also
    holds code keeps the code (`def f(): \"\"\"doc\"\"\"; return 1` becomes `def f(): return 1`)."""
    left, right = body[:start], body[end:].lstrip(" \t;")
    line_start = left.rfind("\n") + 1
    code_left = bool(left[line_start:].strip())
    code_right = bool(right.partition("\n")[0].strip())
    if code_left:
        return left.rstrip(" \t") + (" " if code_right else "") + right
    if code_right:
        return left + right
    return left[:line_start] + right.partition("\n")[2]


def without_doc(context_text: str, doc_comment: str) -> str:
    """`context_text` with every copy of the doc comment removed from its body (a unit's
    chunk can carry it both ahead of the declaration and inside it), so a probe's
    positive does not contain its own query. Only the doc text goes, with its comment
    opener and closer: a one-line function keeps its declaration and body."""
    doc = [line.strip() for line in doc_comment.strip().splitlines() if _WORD.search(line)]
    if not doc:
        return context_text
    head, sep, body = context_text.partition("\n---\n")
    if not sep:
        head, body = "", context_text
    # a copy's lines may carry a comment leader the parsed doc comment lacks
    reach = len(doc_comment) + 16 * len(doc) + 64
    while (found := body.find(doc[0])) >= 0:
        start, end = _doc_span(body, found, doc, found + reach)
        body = _cut(body, start, end)
    kept = body.removesuffix("\n")
    return f"{head}{sep}{kept}" if sep else kept


def stratum(path: str) -> tuple[str, str]:
    """(extension, directory two levels deep): the language and the component."""
    p = PurePosixPath(path)
    return p.suffix, "/".join(p.parts[:-1][:_STRATUM_DEPTH])


def _seed(namespace: str) -> int:
    # One namespace draws the same probes on every replica and every rerun of the same
    # index, so two calibrations differ only when the code or the embedder did.
    return int.from_bytes(hashlib.sha256(namespace.encode()).digest()[:8], "big")


def sample_probes(namespace: str, units: list[Unit], pool: list[Unit], *, size: int) -> Probes:
    """At most `size` query/positive pairs from the documented `units`, drawn
    round-robin across strata so no one directory or language dominates, and for each
    query one distractor from `pool` in another stratum (another file when the
    namespace has one stratum)."""
    rng = random.Random(_seed(namespace))
    by_stratum: dict[tuple[str, str], list[tuple[Unit, str]]] = {}
    for unit in units:
        if query := probe_query(unit.doc_comment, unit.name):
            by_stratum.setdefault(stratum(unit.path), []).append((unit, query))
    keys = sorted(by_stratum)
    rng.shuffle(keys)
    for key in keys:
        rng.shuffle(by_stratum[key])
    picked: list[tuple[Unit, str]] = []
    while len(picked) < size and any(by_stratum[k] for k in keys):
        for key in keys:
            if by_stratum[key] and len(picked) < size:
                picked.append(by_stratum[key].pop())
    probes = Probes(strata=len({stratum(unit.path) for unit, _ in picked}))
    # The pool sorted by stratum, then file, is parsed once: the units outside a probe's
    # stratum (or, with one stratum, its file) are the pool less one run, drawn from in
    # place instead of copied per stratum.
    pool_strata = [stratum(o.path) for o in pool]
    order = sorted(range(len(pool)), key=lambda i: (pool_strata[i], pool[i].path))
    sorted_strata = [pool_strata[i] for i in order]
    sorted_paths = [pool[i].path for i in order]
    for unit, query in picked:
        probes.positives.append((query, without_doc(unit.context_text, unit.doc_comment)))
        key = stratum(unit.path)
        lo, hi = bisect_left(sorted_strata, key), bisect_right(sorted_strata, key)
        if hi - lo == len(order):
            # one stratum, so the paths are sorted across the whole pool
            lo, hi = bisect_left(sorted_paths, unit.path), bisect_right(sorted_paths, unit.path)
        if rest := len(order) - (hi - lo):
            i = rng.randrange(rest)
            probes.distractors.append(
                (query, pool[order[i if i < lo else i + hi - lo]].context_text)
            )
    return probes
