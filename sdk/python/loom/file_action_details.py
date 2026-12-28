"""Check two explicitly named Python actions using a common report and a shared identifier."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import class_roles, paired_locations, simple_report
from loom.file_scoped_pairs import (
    _MORE_ACTIONS,
    _SEPARATE,
    OTHER_CLASS_TARGET,
    _details,
    directories_agree,
    indexed_class,
    indexed_method,
    restricted_location,
)
from loom.file_scoped_pairs import (
    _QUALIFIER as _PREPOSITION,
)
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _locations,
    _ordered_anchors,
    class_request,
)

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog
    from loom.file_scoped_pairs import Method


_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]

# A key or index is an operand of the write, not a directory.
_POSITION = re.compile(r" under (?:the|its|that) (?:[a-z]+ )?(?:number|index|key)$")
_QUALIFIER = re.compile(r" without ([a-z]{3,}ation)$")
_ACTION = re.compile(
    r"([a-z]+) (?:the |an? )?([a-z]+(?: [a-z]+)?)"
    r"(?: under (?:the|its) (index|key)| for (?:comparison|equality))?$"
)


class Detail(NamedTuple):
    owner: str
    name: _Words
    operands: _Words
    verb: _Words


class Pair(NamedTuple):
    paths: tuple[str, str]
    actions: tuple[Detail, Detail]
    report: _Words

    def supported(self, methods: tuple[Method, ...]) -> bool:
        """One method must use both the observed input and words from its partner's name."""
        covered = set()
        together = False
        for method in methods:
            actual = method.declaration.qualified.rpartition("::")[0]
            for i, detail in enumerate(self.actions):
                if detail.owner != actual or not detail.operands <= method.body:
                    continue
                other = self.actions[1 - i]
                reported = bool(method.body & self.report)
                linked = other.name <= method.body and reported
                # A lone noun also needs a verb or a link in this method.
                if len(detail.operands) < 2 and not (linked or detail.verb & method.verbs):
                    continue
                together |= linked
                covered.add(i)
        return together and len(covered) == 2


# Match one observed outcome. An observation in the first clause cannot
# account for a request for more code in a later clause.
_OUTCOME = re.compile(
    r"(?:A|An|The|My|Our) (?:[a-z]+ ){0,2}([a-z]+)(?: of (?:an?|the) [a-z]+){0,2} "
    r"(?:shows? up|appears?|disappears?|fails?|"
    r"(?:produces?|yields?|becomes?|remains?) [a-z]+(?: [a-z]+){0,2}"
    r"(?: with [a-z]+(?: [a-z]+){0,2})?)"
)


def _observed_object(text: str) -> str:
    # A leading participle can describe a plural subject. Keep any
    # request for a definition or caller elsewhere in the sentence.
    text = re.sub(
        r"^(?:Two|Several|Multiple) (?:included )?([a-z]+s) (?:give me|produce|yield|create) ",
        r"The \1 produce ",
        text,
    )
    if class_request(text) or re.search(
        r"\b(?:and|or|then|but|also|too|both|questions?|answers?|requests?|callers?|callees?|"
        r"references?|tasks?|scope|targets?|across|releases?|worktrees?|commits|"
        r"revisions|versions|checkouts|forks|refs|tags|heads)\b",
        text,
        re.I,
    ):
        return ""
    # A row is a data position. Retain other location hints for the scope check.
    text = re.sub(r"\b(?:in|on) (?:one|each|a) (?:line|column|row|entry)\b", "of a record", text)
    text = re.sub(r" with different ([a-z]+)$", r" with varied \1", text)
    if _SEPARATE.search(text):
        return ""
    text = _POSITION.sub("", text)
    if restricted_location(text):
        return ""
    match = _OUTCOME.fullmatch(text)
    return match[1] if match and simple_report(text) else ""


def request(catalog: FileCatalog, query: str, terms: _Terms) -> Pair | None:
    if (
        " and " not in query
        or "  " in query
        or re.search(r"\bbranch(?:es)?\b", query, re.I)
        or not (pair := paired_locations(query))
        or not pair.report
    ):
        return None
    roles = class_roles(query)
    if not roles or not (subject := _observed_object(pair.report)):
        return None
    names = {r.name for r in roles}
    anchors = _ordered_anchors(query)
    # Two conspicuous identifiers already have a declaration lookup.
    if (
        len(anchors) != 1
        or not set(anchors) <= names
        or any(
            word in catalog._owners and word not in names
            for word in re.findall(r"\b[A-Z]\w*\b", query)
        )
    ):
        return None
    if any(len(re.findall(rf"\b{name}\b", query)) != 1 for name in names):
        return None
    if (
        _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _SEPARATE.search(pair.first + " " + pair.second)
        or _EXCLUSION.search(pair.report)
    ):
        return None
    details = []
    paths = []
    prose = query
    for role in roles:
        action = role.action
        if skip := _QUALIFIER.search(action):
            # This describes a missing operation, not an excluded class or file.
            if skip[1] in {"implementation", "declaration"} or skip[1] in catalog._owners:
                return None
            prose = prose.replace(skip[0], "", 1)
            action = action[: skip.start()]
        if (
            OTHER_CLASS_TARGET.search(action)
            or _MORE_ACTIONS.search(action)
            or not (hit := _ACTION.fullmatch(action))
            or _PREPOSITION.search(hit[2])
            or restricted_location(hit[2])
        ):
            return None
        # A position can qualify an object. It cannot stand in for one.
        detail = _details(action[: hit.end(2)], terms)
        if not detail or not all(detail.words.intersection(terms(part)) for part in hit[2].split()):
            return None
        owner = indexed_class(catalog, role.name)
        if not owner or not any(
            indexed_method(owner, label, rows) for label, rows in catalog._owners.items()
        ):
            return None
        name = frozenset(terms(role.name))
        operands = detail.words.union(terms(hit[3] or ""))
        if not name or operands & name:
            return None
        details.append(Detail(owner.qualified, name, operands, frozenset(terms(hit[1]))))
        paths.append(owner.path)
    a, b = details
    # The report must describe an object or a class in the two questions.
    # A shared output alone could refer to unrelated inputs or repositories.
    if (a.name | b.name | a.operands | b.operands).isdisjoint(terms(subject)):
        return None
    if not a.operands - b.operands - b.name or not b.operands - a.operands - a.name:
        return None
    locations = paths[0], paths[1]
    if (
        paths[0] == paths[1]
        or not _locations(prose, locations)
        or not directories_agree(catalog, query, *locations)
    ):
        return None
    report = frozenset(terms(pair.report)) - a.name - b.name
    if report.isdisjoint(a.operands | b.operands):
        return None
    return Pair(locations, (a, b), report)
