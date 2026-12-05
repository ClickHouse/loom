"""The rules of a regression suite: what a revision may hold, which origins a case
keeps, the canonical form its cases are stored and compared in, and which suite covers
a memory key. Pure: the handlers in server/knowledge/app/suites.py read and write.

A case is a plain dict with the keys of the wire model `SuiteCase`."""

from __future__ import annotations

import json
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from server.core.errors import ValidationError

Case = dict[str, Any]

# Suites a namespace holds, retired ones included.
MAX_SUITES = 200  # not a setting: the list op and the overlap check read every head
# Distinct namespaces the origins of one revision name: a read checks the caller's role
# on each.
MAX_ORIGIN_NAMESPACES = 16  # not a setting: the bound on a read's role checks
# Case ids the server issues start with this; a publish cannot introduce one.
DRAFT_PREFIX = "draft-"


def selection(values: Iterable[str]) -> list[str]:
    """The keys or prefixes of a selection as they are stored and compared: each once,
    sorted."""
    return sorted(set(values))


def check_document(
    expected_revision: int, keys: Sequence[str], prefixes: Sequence[str], cases: Sequence[Case]
) -> None:
    """Refuse a document no revision may hold, naming the case id and the field."""
    seen: set[str] = set()
    for case in cases:
        case_id, kind = case["case_id"], case["kind"]
        if case_id in seen:
            raise ValidationError(f"case {case_id!r}: `case_id` appears twice in `cases`")
        seen.add(case_id)
        if kind == "expect" and not case["expectation"].strip():
            raise ValidationError(f"case {case_id!r}: kind 'expect' needs `expectation`")
        if kind == "must_not_state" and not case["withdrawn"].strip():
            raise ValidationError(f"case {case_id!r}: kind 'must_not_state' needs `withdrawn`")
        if kind != "must_not_state" and case["withdrawn"]:
            raise ValidationError(
                f"case {case_id!r}: `withdrawn` belongs to kind 'must_not_state', not {kind!r}"
            )
    covers = bool(keys or prefixes)
    if not covers and expected_revision == 0:
        raise ValidationError(
            "a new suite covers a memory key: `memory_keys` and `memory_key_prefixes` are "
            "both empty"
        )
    if covers and not cases:
        raise ValidationError("a suite that covers a memory key holds a case: `cases` is empty")


def _pair(origin: dict[str, Any]) -> tuple[str, str]:
    return str(origin["namespace"]), str(origin["run_id"])


def with_stored_origins(cases: Sequence[Case], head_cases: Sequence[Case]) -> list[Case]:
    """The cases as the next revision stores them, sorted by id. A case the head holds
    keeps the origin it was stored with: an entry the body leaves out stays, and one the
    stored origin lacks is refused. A new case takes the body's origin, and its id
    cannot take the prefix kept for ids the server issues."""
    stored = {case["case_id"]: case["origin"] for case in head_cases}
    out: list[Case] = []
    for case in sorted(cases, key=lambda case: str(case["case_id"])):
        case_id = case["case_id"]
        kept = stored.get(case_id)
        if kept is None:
            if case_id.startswith(DRAFT_PREFIX):
                raise ValidationError(
                    f"case {case_id!r}: a new `case_id` cannot start with {DRAFT_PREFIX!r}, "
                    "which is kept for ids the server issues"
                )
            pairs = sorted({_pair(o) for o in case["origin"]})
            kept = [{"namespace": ns, "run_id": run_id} for ns, run_id in pairs]
        elif not {_pair(o) for o in case["origin"]} <= {_pair(o) for o in kept}:
            raise ValidationError(
                f"case {case_id!r}: `origin` is set when a case is first published and "
                "takes no new entry"
            )
        out.append({**case, "origin": kept})
    return out


def check_origin_namespaces(cases: Sequence[Case]) -> None:
    namespaces = {str(o["namespace"]) for case in cases for o in case["origin"]}
    if len(namespaces) > MAX_ORIGIN_NAMESPACES:
        raise ValidationError(
            f"`origin` names {len(namespaces)} namespaces across `cases`; a revision takes "
            f"at most {MAX_ORIGIN_NAMESPACES}"
        )


def canonical(cases: Sequence[Case]) -> str:
    """The cases as stored: JSON sorted by case id, with sorted keys and no spaces, so
    one set of cases has one text."""
    ordered = sorted(cases, key=lambda case: str(case["case_id"]))
    return json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def parse_cases(document: str) -> list[Case]:
    """The cases of a stored revision."""
    cases: list[Case] = json.loads(document) if document else []
    return cases


def kind_counts(kinds: Iterable[str]) -> dict[str, int]:
    """Cases by kind, for a listing that reads no case."""
    return dict(sorted(Counter(str(kind) for kind in kinds).items()))


@dataclass(frozen=True)
class Coverage:
    """Which suite covers a memory key, over the current revisions of a namespace's
    suites: the exact keys, the prefixes, and the prefixes' distinct lengths."""

    keys: dict[str, str]
    prefixes: dict[str, str]
    lengths: tuple[int, ...]

    def suite_for(self, key: str) -> str | None:
        """The suite that covers `key`, by its exact key or by a prefix of it."""
        suite = self.keys.get(key)
        if suite is not None:
            return suite
        for n in self.lengths:
            if n > len(key):
                break
            suite = self.prefixes.get(key[:n])
            if suite is not None:
                return suite
        return None


def coverage(heads: Iterable[tuple[str, Sequence[str], Sequence[str]]]) -> Coverage:
    """The coverage of `(suite, memory_keys, memory_key_prefixes)` heads."""
    keys: dict[str, str] = {}
    prefixes: dict[str, str] = {}
    for suite, memory_keys, memory_key_prefixes in heads:
        keys.update(dict.fromkeys(memory_keys, suite))
        prefixes.update(dict.fromkeys(memory_key_prefixes, suite))
    return Coverage(keys, prefixes, tuple(sorted({len(p) for p in prefixes})))


def overlap(
    others: Coverage, keys: Sequence[str], prefixes: Sequence[str]
) -> tuple[str, str] | None:
    """The first key or prefix of a selection that a suite in `others` also covers,
    with that suite; None when the selection shares no key with them. Two prefixes
    overlap when one starts with the other."""
    for key in keys:
        suite = others.suite_for(key)
        if suite is not None:
            return key, suite
    entries = sorted([*others.keys, *others.prefixes]) if prefixes else []
    for prefix in prefixes:
        # Another suite's key equal to the prefix, or its prefix this one starts with.
        suite = others.suite_for(prefix)
        if suite is not None:
            return prefix, suite
        # Another suite's key or prefix that starts with this one sorts right after it.
        at = bisect_left(entries, prefix)
        if at < len(entries) and entries[at].startswith(prefix):
            entry = entries[at]
            return prefix, others.keys.get(entry) or others.prefixes[entry]
    return None
