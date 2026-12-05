"""Calibration probes sampled from a code namespace's own units.

A documented function is a query and its answer that the repository already wrote:
the first paragraph of its doc comment says what the unit does, the way a question
about it would. `code.calibrate` embeds each such query against its unit (with the
doc comment taken out, so the answer does not contain the question) and against a
unit from another part of the namespace. The thresholds then follow the repository's
own language and vocabulary instead of a fixed corpus.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from server.code.domain.index.test_gate import is_test_path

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


def without_doc(context_text: str, doc_comment: str) -> str:
    """`context_text` with every copy of the doc comment removed from its body (a unit's
    chunk can carry it both ahead of the declaration and inside it), so a probe's
    positive does not contain its own query."""
    doc = [line.strip() for line in doc_comment.strip().splitlines() if _WORD.search(line)]
    if not doc:
        return context_text
    head, sep, body = context_text.partition("\n---\n")
    if not sep:
        head, body = "", context_text
    lines = body.splitlines()
    span = len(doc_comment.strip().splitlines()) + 2
    while (first := next((i for i, line in enumerate(lines) if doc[0] in line), None)) is not None:
        end = min(len(lines), first + span)
        last = next((i for i in range(first, end) if doc[-1] in lines[i]), first)
        if last + 1 < len(lines) and lines[last + 1].strip() in ('"""', "'''", "*/"):
            last += 1
        lines = lines[:first] + lines[last + 1 :]
    kept = "\n".join(lines)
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
    """At most `size` query/positive pairs from the documented, non-test `units`, drawn
    round-robin across strata so no one directory or language dominates, and for each
    query one distractor from `pool` in another stratum (another file when the
    namespace has one stratum)."""
    rng = random.Random(_seed(namespace))
    by_stratum: dict[tuple[str, str], list[tuple[Unit, str]]] = {}
    for unit in units:
        if is_test_path(unit.path):
            continue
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
    # The pool is parsed once; the other-strata list is built once per stratum, not per probe.
    pool_strata = [stratum(o.path) for o in pool]
    outside: dict[tuple[str, str], list[Unit]] = {}
    other_files: dict[str, list[Unit]] = {}
    for unit, query in picked:
        probes.positives.append((query, without_doc(unit.context_text, unit.doc_comment)))
        key = stratum(unit.path)
        if key not in outside:
            outside[key] = [o for o, s in zip(pool, pool_strata, strict=True) if s != key]
        others = outside[key]
        if not others:
            if unit.path not in other_files:
                other_files[unit.path] = [o for o in pool if o.path != unit.path]
            others = other_files[unit.path]
        if others:
            probes.distractors.append((query, rng.choice(others).context_text))
    return probes
