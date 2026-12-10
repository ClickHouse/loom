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
# not a setting: a doc comment that opens with one of these words is a note to the
# maintainers, not a description. The first word is compared whole -- case folded, with the
# punctuation a marker carries taken off -- so `Hacking around the parser` and `Todos are
# written` describe a unit while `TODO:`, `hack,` and `TODO(bob):` are notes. A tag opens a
# machine-readable line rather than a sentence -- `type:` and the `spdx-` of a license
# identifier -- so a tag is matched as a prefix of the query instead of as a word.
_NOT_DESCRIPTION = ("todo", "fixme", "xxx", "hack", "copyright", "spdx", "noqa", "pylint")
_NOT_DESCRIPTION_TAG = ("type:", "spdx-")
# a marker's own punctuation in the sentence, and the owner annotation it may carry:
# `TODO:`, `hack,`, `TODO(bob):`
_MARKER_TAIL = re.compile(r"[:(]")
_TRAILING_PUNCTUATION = re.compile(r"[.,;:!?']+$")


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
    is dropped: Go opens a doc comment with it, and a question seldom names the unit. A
    note is read from the first word alone, compared whole, so `Hacking ...` describes a
    unit while `hack:` is a note; a tag (`type:`, `spdx-`) is matched as a prefix."""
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
    parts = query.split()
    if len(parts) < _MIN_QUERY_WORDS:
        return ""
    word = _MARKER_TAIL.split(parts[0], maxsplit=1)[0]
    head = _TRAILING_PUNCTUATION.sub("", word).lower()
    if head in _NOT_DESCRIPTION or query.lower().startswith(_NOT_DESCRIPTION_TAG):
        return ""
    if sum(ch.isalpha() or ch.isspace() for ch in query) < 0.8 * len(query):
        return ""
    return " ".join(parts[:_MAX_QUERY_WORDS])


# the closing token of a block comment or docstring at the end of a line
_CLOSER = re.compile(r"\s*(?:\*+/|\"{3}|'{3})$")
_OPENING_LINES = ('"""', "'''", "/**", "/*")
_CLOSING_LINES = ('"""', "'''", "*/")
# not a setting: a chunk carries a unit's doc ahead of the declaration and in the source
_MAX_DOC_COPIES = 2
# what a declaration's header ends with, on the line that opens its body
_BODY_OPENS = (":", "{")
# where a line stops reading as code: a trailing comment, not the header itself
_INLINE_COMMENT = ("#", "//")


def _own_text(line: str) -> str:
    """What a comment line says: its leader and a closer at its end taken off."""
    return _CLOSER.sub("", _LEADER.sub("", line)).strip()


def _opens(line: str) -> bool:
    """Whether a line opens a comment block or a docstring, its indent aside."""
    return line.strip().startswith(_OPENING_LINES)


def _closes(line: str) -> bool:
    """Whether a line closes a comment block or a docstring."""
    return line.strip().endswith(_CLOSING_LINES)


def _run_end(texts: list[str], doc: list[str], start: int) -> int:
    """One past the line where `doc` ends when it opens at `start` in order, or -1.
    A blank line, or a closer standing on a line of its own, may sit inside the run;
    any other line that is not the next doc line means this is not the doc block."""
    k = 0
    i = start
    while i < len(texts) and k < len(doc):
        if texts[i] == doc[k]:
            k += 1
        elif texts[i]:
            return -1
        i += 1
    return i if k == len(doc) else -1


def _opens_body(text: str) -> bool:
    """Whether a line is the head of a declaration that opens its body: it ends in `:`
    or `{` once a trailing comment is off."""
    for marker in _INLINE_COMMENT:
        cut = text.find(marker)
        if cut > 0:
            text = text[:cut]
    return text.rstrip().endswith(_BODY_OPENS)


def _header_only(texts: list[str], start: int, first: int) -> bool:
    """Whether nothing but the declaration's header stands between `start` and a block
    opening at `first`: at least one line, and the last of them the one that opens the
    body. A block behind a line of the body is not a docstring."""
    said = [text for text in texts[start:first] if text]
    return bool(said) and _opens_body(said[-1])


def without_doc(context_text: str, doc_comment: str) -> str | None:
    """`context_text` with its doc comment taken off, so a probe's positive does not
    contain its own query; None when that cannot be done without touching code.

    Delimiters alone do not identify the doc: a body can hold the same complete block
    inside a returned template literal. So a block comes off only where it stands at a
    position the chunk carries the unit's doc at: at the head of the chunk's text, ahead
    of the declaration, or behind nothing but the declaration's own header, where the
    declaration's docstring stands. A block anywhere else is a line of the body that
    reads like the doc, and which of the two the text holds cannot be told from the
    text, so the match is ambiguous and the unit is not a probe. A body left holding
    any line of the doc is likewise not a probe: the caller draws another. Nothing is
    ever rewritten inside a string."""
    doc = [_own_text(line) for line in doc_comment.strip().splitlines() if _WORD.search(line)]
    if not doc:
        return context_text
    head, sep, body = context_text.partition("\n---\n")
    if not sep:
        head, body = "", context_text
    lines = body.splitlines()
    texts = [_own_text(line) for line in lines]
    kept: list[str] = []
    copies = 0
    # one past the last line of the copy already taken
    taken = 0
    i = 0
    while i < len(lines):
        end = _run_end(texts, doc, i) if texts[i] == doc[0] else -1
        if end < 0:
            kept.append(lines[i])
            i += 1
            continue
        first, last = i, end - 1
        if last + 1 < len(lines) and not texts[last + 1] and _closes(lines[last + 1]):
            last += 1
        if first and not texts[first - 1] and _opens(lines[first - 1]):
            first -= 1
            kept.pop()
        # A doc block counts only where the chunk carries the unit's doc: at the head of
        # its text, when only lines that say nothing precede it, or where the
        # declaration's own docstring stands. Any other complete block repeats the doc
        # inside the body, and which of the two the text holds cannot be told: refuse
        # the match rather than take a line out of the body.
        at_head = not any(texts[:first])
        docstring = (
            _opens(lines[first]) and _closes(lines[last]) and _header_only(texts, taken, first)
        )
        if not (at_head or docstring) or copies == _MAX_DOC_COPIES:
            return None
        copies += 1
        taken = last + 1
        i = last + 1
    if any(line_text in line for line_text in doc for line in kept):
        return None
    stripped = "\n".join(kept)
    return f"{head}{sep}{stripped}" if sep else stripped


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
    picked: list[tuple[Unit, str, str]] = []
    while len(picked) < size and any(by_stratum[k] for k in keys):
        for key in keys:
            # a unit whose doc cannot come out cleanly is not a probe: draw the next one
            while by_stratum[key] and len(picked) < size:
                unit, query = by_stratum[key].pop()
                if (positive := without_doc(unit.context_text, unit.doc_comment)) is not None:
                    picked.append((unit, query, positive))
                    break
    probes = Probes(strata=len({stratum(unit.path) for unit, _, _ in picked}))
    # The pool sorted by stratum, then file, is parsed once: the units outside a probe's
    # stratum (or, with one stratum, its file) are the pool less one run, drawn from in
    # place instead of copied per stratum.
    pool_strata = [stratum(o.path) for o in pool]
    order = sorted(range(len(pool)), key=lambda i: (pool_strata[i], pool[i].path))
    sorted_strata = [pool_strata[i] for i in order]
    sorted_paths = [pool[i].path for i in order]
    for unit, query, positive in picked:
        probes.positives.append((query, positive))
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
