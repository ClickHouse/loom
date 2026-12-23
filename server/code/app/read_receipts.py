"""The code reads as the ops serve them, with their read receipts: code.search,
code.symbol, code.edit_context, code.trace and code.ask with one for each unit of code the
answer serves or cites, and for each memory row it prints as a lesson; code.why,
code.catch_up and code.review_brief with one for each decision or constraint they print.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handlers are wrapped here
and the ops are declared with these. A unit's receipt (`code_unit`) names its id and the
hash of its body the answer carries; a lesson's (`memory`) names the row at the revision
the lesson read noted (`path_lessons`, `code_plane_reads.lessons_for_symbol`). A handler
another op calls directly records nothing of its own.
"""

from __future__ import annotations

import functools
from collections.abc import Iterable, Mapping
from typing import Any

from server.code.app import result_lessons
from server.code.app.ask import handle_code_ask
from server.code.app.catch_up import handle_code_catch_up
from server.code.app.index.review_brief import RATIONALE
from server.code.app.review_brief import handle_code_review_brief
from server.code.app.search.handler import handle_code_search
from server.code.app.symbol import handle_code_edit_context, handle_code_symbol, handle_code_trace
from server.code.app.why import handle_code_why
from server.memory.app.read_receipts import keyed_items, records_receipts, run_decision_items
from server.memory.domain.read_receipts import (
    CODE_UNIT,
    MEMORY,
    RECEIPT_COVERAGE_MIGRATION,
    Item,
)
from server.memory.domain.redaction_lineage import is_content_hash

# `CodeAskOutput.cache` of an answer a release branch reused from its trunk's cache.
_REUSED_FROM = "reused_from:"


def _unit_item(unit: Any, namespace: str) -> Item | None:
    """A served unit, under the code namespace that served it (`namespace` for one that
    names none), with its body hash when the answer carries one; None for a unit with no
    id."""
    if not unit.unit_id:
        return None
    sha256 = unit.body_hash if is_content_hash(unit.body_hash) else ""
    return Item(CODE_UNIT, unit.namespace or namespace, unit.unit_id, 0, sha256=sha256)


def _lesson_items(lessons: Iterable[Mapping[str, Any]]) -> list[Item]:
    """The memory rows `lessons` print, by key: each takes the revision its read noted."""
    return [
        Item(MEMORY, str(lesson["namespace"]), str(lesson["memory_key"]))
        for lesson in lessons
        if lesson.get("namespace") and lesson.get("memory_key")
    ]


def unit_items(input: Any, out: Any) -> list[Item]:
    """code.search, code.symbol, code.edit_context and code.trace: each unit the answer
    serves (`results`, or `definitions`), each followed by the lessons it carries, then
    the lessons of the answer's files (`lessons`, code.search's)."""
    namespace = result_lessons.searched_namespace(input, out)
    items: list[Item] = []
    for unit in getattr(out, "results", None) or getattr(out, "definitions", None) or ():
        if (item := _unit_item(unit, namespace)) is not None:
            items.append(item)
        items += _lesson_items(unit.lessons)
    return items + _lesson_items(getattr(out, "lessons", None) or ())


def cited_items(input: Any, out: Any) -> list[Item]:
    """code.ask: each unit its answer cites, or was shown when it cites none
    (`citations`), by id, under the namespace that served the answer: a release branch
    that served its trunk's cached answer (`cache` `reused_from:<trunk>`) cites the
    trunk's units. A citation carries no body hash."""
    cache = str(getattr(out, "cache", "") or "")
    reused = cache.removeprefix(_REUSED_FROM) if cache.startswith(_REUSED_FROM) else ""
    namespace = reused or str(input.namespace)
    return [
        Item(CODE_UNIT, namespace, str(cited["unit_id"]), 0)
        for cited in out.citations
        if cited.get("unit_id")
    ]


def _refs(refs: Iterable[Any]) -> list[tuple[str, str]]:
    """(namespace, key) of each `CodeDecisionRef`, a model or its dump."""
    pairs = []
    for ref in refs:
        get = ref.get if isinstance(ref, Mapping) else lambda name, r=ref: getattr(r, name, "")
        pairs.append((str(get("namespace") or ""), str(get("memory_key") or "")))
    return pairs


def why_items(input: Any, out: Any) -> list[Item]:
    """code.why: the trunk's decisions linked to the path (`related_decisions`), at the
    version the path read noted, and those of its linked runs."""
    return keyed_items(_refs(out.related_decisions)) + run_decision_items(out.runs)


def catch_up_items(input: Any, out: Any) -> list[Item]:
    """code.catch_up: each pull request's decisions (`decisions`) and those of its linked
    runs."""
    prs = [pr for group in out.groups for pr in group.prs]
    refs = [ref for pr in prs for ref in pr.decisions]
    return keyed_items(_refs(refs)) + run_decision_items(run for pr in prs for run in pr.runs)


def brief_items(input: Any, out: Any) -> list[Item]:
    """code.review_brief: the rationale's rows, in the trunk it read them from
    (`_rationale_namespace`) at the version that read noted, its run rows, the decisions
    of the reading order's steps, and those of the PR's linked runs. A stored section
    holds no version, so its rows' versions are not recorded."""
    rationale = out.sections.get(RATIONALE) or {}
    trunk = out._rationale_namespace
    pairs = [(trunk, str(row.get("memory_key") or "")) for row in rationale.get("rows") or ()]
    steps = (out.sections.get("symbols") or {}).get("steps") or ()
    refs = [*(rationale.get("run_rows") or ())]
    refs += [ref for step in steps for ref in step.get("decisions") or ()]
    return keyed_items([*pairs, *_refs(refs)]) + run_decision_items(out.runs)


# No release before the coverage migration receipts a code read (`required_from`).
_receipted = functools.partial(records_receipts, required_from=RECEIPT_COVERAGE_MIGRATION)

receipted_code_search = _receipted(unit_items)(
    result_lessons.WithLessons(handle_code_search, result_lessons.search_paths)
)
receipted_code_symbol = _receipted(unit_items)(handle_code_symbol)
receipted_code_edit_context = _receipted(unit_items)(handle_code_edit_context)
receipted_code_trace = _receipted(unit_items)(handle_code_trace)
receipted_code_ask = _receipted(cited_items)(handle_code_ask)
receipted_code_why = _receipted(why_items)(handle_code_why)
receipted_code_catch_up = _receipted(catch_up_items)(handle_code_catch_up)
receipted_code_review_brief = _receipted(brief_items)(handle_code_review_brief)
