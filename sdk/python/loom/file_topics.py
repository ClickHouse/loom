"""Match a question to one file using only names in the pinned listing."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from loom.file_selection import _parts, _root, _spelling


def _terms(words: Iterable[str]) -> tuple[str, ...]:
    return tuple(w for w in words if len(w) >= 4 and w not in ("from", "with", "into"))


@dataclass(frozen=True, slots=True)
class Topic:
    path: str
    stem: str
    directories: frozenset[str]
    names: frozenset[str]
    types: frozenset[tuple[str, str]]
    simple: frozenset[str]
    compounds: frozenset[tuple[str, ...]]
    members: tuple[tuple[frozenset[str], frozenset[str]], ...]


def topic(path: str, declarations: Iterable[tuple[str, str, str]]) -> Topic:
    file = PurePosixPath(path)
    directories = frozenset(t for part in file.parent.parts for t in _parts(part))
    functions: dict[str, set[str]] = defaultdict(set)
    names: set[str] = set()
    types: set[tuple[str, str]] = set()
    simple: set[str] = set()
    compounds = set()
    for name, qualified, kind in declarations:
        parts = qualified.split("::")
        names.update(_parts(name))
        for owner in parts[1:-1]:
            names.update(_parts(owner))
        if kind in ("method", "function") and len(parts) > 2:
            functions[qualified.rsplit("::", 1)[0]].add(name.lower())
        if kind in ("method", "function", "class", "struct", "interface", "enum"):
            terms = _spelling(name, all_words=True)
            if name.isalpha() and len(name) >= 4:
                simple.add(name.lower())
            if len(set(_terms(terms))) >= 2:
                if len(terms) == 2 and kind in ("class", "struct", "interface", "enum"):
                    types.add((terms[0], terms[1]))
                compounds.add(terms)
    members = tuple(
        (frozenset(_parts(k.rsplit("::", 1)[-1])), frozenset(v))
        for k, v in functions.items()
        if len(v) >= 2
    )
    return Topic(
        path,
        file.stem.strip("_").lower(),
        directories,
        frozenset(names),
        frozenset(types),
        frozenset(simple),
        frozenset(compounds),
        members,
    )


def _pair(first: str, second: str, left: str, right: str) -> bool:
    """Allow an abbreviation and an inflection in their original order."""
    return (
        first != second
        and left != right
        and len(left) >= 4
        and len(right) >= 4
        and (left.startswith(first) or first.startswith(left))
        and right[:5] == second[:5]
    )


def _declared(
    module: Topic, terms: set[str], pairs: list[tuple[str, str]], rivals: set[str]
) -> bool:
    # Two different phrases on the same topic, or one two-part declaration.
    overlaps = set()
    for name in module.compounds:
        matched = frozenset(name) & terms
        if len(matched) >= 2:
            # A longer name in another file can cover the same pair.
            rivals.add(module.path)
            overlaps.add(matched)
        if len(name) == 2 and any(_pair(name[0], name[1], a, b) for a, b in pairs):
            return True
    return len(overlaps) >= 2 and len(set().union(*overlaps)) >= 3


def _sibling(modules: tuple[Topic, ...], words: set[str]) -> tuple[str, ...]:
    """A method and a more specific version on the same type, such as send and _do_send."""
    matches = [m for m in modules if m.simple & words]
    if len(matches) != 1:
        return ()
    module = matches[0]
    for _, methods in module.members:
        for verb in methods & module.simple & words:
            if any(name.endswith("_" + verb) and name.strip("_") != verb for name in methods):
                return (module.path,)
    return ()


def match(modules: tuple[Topic, ...], query: str) -> tuple[str, ...]:
    """Check competing filenames and directories before suggesting a declaration."""
    words = re.findall(r"[a-zA-Z]{3,}", query.lower())
    roots = {_root(word) for word in words}
    adjacent = list(zip(words, words[1:], strict=False))
    pairs = {a + _root(b) for a, b in adjacent}
    directories: set[str] = set()
    competing: set[str] = set()
    winner = ""
    for module in modules:
        stem = module.stem
        if module.directories & roots:
            directories.add(module.path)
        if stem.removesuffix("e") in pairs:
            competing.add(module.path)
        if not stem.isascii() or not stem.isalpha() or len(stem) < 3:
            continue
        key = _root(stem)
        if any(len(root) >= 5 and key.startswith(root) for root in roots):
            competing.add(module.path)
        if key in roots or (len(stem) >= 4 and any(w.startswith(stem) for w in words)):
            competing.add(module.path)
            if key in module.names:
                winner = module.path
    terms = set(_terms(roots))
    phrases = [
        (_root(a), _root(b))
        for a, b in re.findall(r"\b([a-z]{4,})[ \t]+(?=([a-z]{4,})\b)", query.lower())
    ]
    # A complete type name can be more specific than its first word as
    # a directory. Another declaration can still own the same phrase.
    named = {m.path for m in modules if m.types.intersection(phrases)}
    if named:
        alternatives = {m.path for m in modules if _declared(m, terms, phrases, competing)}
        return tuple(named) if len(named) == 1 and competing | alternatives <= named else ()
    competing.update(directories)
    if winner:
        return (winner,) if competing == {winner} else ()
    exact = set(words)
    # A pair of operations named on one type is more specific than a
    # compound containing only two words of the question.
    methods = {
        m.path
        for m in modules
        if any(owner & terms and len(names & exact) >= 2 for owner, names in m.members)
    }
    hits = methods or {m.path for m in modules if _declared(m, terms, phrases, competing)}
    if not (hits or competing) and len(terms) >= 2:
        return _sibling(modules, {w.removesuffix("s") for w in words})
    return tuple(hits) if len(hits) == 1 and competing <= hits else ()
