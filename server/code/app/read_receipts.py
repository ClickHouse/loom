"""The code reads as the ops serve them, with their read receipts: code.search,
code.symbol, code.edit_context, code.trace and code.ask with one for each unit of code the
answer serves or cites, and for each memory row it prints as a lesson; code.why,
code.catch_up and code.review_brief with one for each decision or constraint they print.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handlers are wrapped here
and the ops are declared with these. A unit's receipt (`code_unit`) names its id and the
hash of its body the answer carries; a lesson's (`memory`) names the row at the revision
the lesson read noted (`path_lessons`, `code_plane_reads.lessons_for_symbol`), and at
version 0 where none did. A handler another op calls directly records nothing of its own.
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
from server.memory.app.read_receipts import (
    keyed_items,
    other_claims,
    records_receipts,
    run_decision_items,
)
from server.memory.domain.read_receipts import (
    CODE_UNIT,
    MEMORY,
    RECEIPT_COVERAGE_MIGRATION,
    Item,
)
from server.memory.domain.redaction_lineage import is_content_hash


def _unit_item(unit: Any, namespace: str) -> Item | None:
    """A served unit, under the code namespace that served it (`namespace` for one that
    names none), with its body hash when the answer carries one; None for a unit with no
    id."""
    if not unit.unit_id:
        return None
    sha256 = unit.body_hash if is_content_hash(unit.body_hash) else ""
    return Item(CODE_UNIT, unit.namespace or namespace, unit.unit_id, 0, sha256=sha256)


def _lesson_items(lessons: Iterable[Mapping[str, Any]]) -> list[Item]:
    """The memory rows `lessons` print, by key: each at the revision its read noted, and
    not recorded where none did (`keyed_items`). Then the other definitions the guidance
    of each lesson carries (`other_claims`)."""
    lessons = list(lessons)
    rows = keyed_items(
        (str(lesson.get("namespace") or ""), str(lesson.get("memory_key") or ""))
        for lesson in lessons
    )
    return rows + [
        claim
        for lesson in lessons
        for claim in other_claims(lesson.get("use_guidance"), str(lesson.get("namespace") or ""))
    ]


def unit_items(input: Any, out: Any) -> list[Item]:
    """code.search, code.symbol, code.edit_context and code.trace: each unit the answer
    serves (`results`, or `definitions`), each followed by the lessons it carries, then
    the lessons of the answer's files (`lessons`, code.search's)."""
    # A repository group left with one member is searched as that member, which the
    # answer names and the input does not.
    served = str(getattr(out, "_served_namespace", "") or "")
    namespace = served or result_lessons.searched_namespace(input)
    items: list[Item] = []
    for unit in getattr(out, "results", None) or getattr(out, "definitions", None) or ():
        if (item := _unit_item(unit, namespace)) is not None:
            items.append(item)
        items += _lesson_items(unit.lessons)
    # A flow carries its own numbered windows and outlines outside definitions.
    if flow := getattr(out, "flow", None):
        ids = [
            row["id"]
            for key in ("symbols", "siblings", "frontier", "candidates")
            for row in flow.get(key, [])
        ]
        ids.extend(site["owner"] for site in flow.get("boundaries", []))
        items.extend(Item(CODE_UNIT, namespace, sid, 0) for sid in dict.fromkeys(ids))
    return items + _lesson_items(getattr(out, "lessons", None) or ())


def cited_items(input: Any, out: Any) -> list[Item]:
    """code.ask: each unit its answer cites, or was shown when it cites none
    (`citations`), by id, in the namespace the handler names (`_cited_namespace`): the
    trunk a release branch's cached copy was synthesized on, whose units it cites, when
    the caller reads that trunk, else the namespace read. A citation carries no body
    hash."""
    return [
        Item(CODE_UNIT, out._cited_namespace, str(cited["unit_id"]), 0)
        for cited in out.citations
        if cited.get("unit_id")
    ]


def _refs(refs: Iterable[Any]) -> list[tuple[str, str]]:
    """(namespace, key) of each `CodeDecisionRef`, a model or its dump."""
    pairs = []
    for ref in refs:
        fields = ref if isinstance(ref, Mapping) else ref.model_dump()
        pairs.append((str(fields.get("namespace") or ""), str(fields.get("memory_key") or "")))
    return pairs


def why_items(input: Any, out: Any) -> list[Item]:
    """code.why: the trunk's decisions linked to the path (`related_decisions`), at the
    version the path read noted, and those of its linked runs."""
    return keyed_items(_refs(out.related_decisions)) + run_decision_items(out.runs)


def catch_up_items(input: Any, out: Any) -> list[Item]:
    """code.catch_up: each decision a pull request lists (`decisions`): a row linked to a
    path at the version the path read noted, and one a linked run recorded (`via: run`)
    at the version of the head the printed record was read with, by its run
    (`_run_decisions`), not recorded where it has none. The runs themselves are listed
    without their decisions."""
    runs = out._run_decisions
    items: list[Item] = []
    for ref in (ref for group in out.groups for pr in group.prs for ref in pr.decisions):
        if ref.via != "run":
            items += keyed_items([(ref.namespace, ref.memory_key)])
        elif ref.namespace and ref.memory_key:
            printed = (ref.run_id, ref.namespace, ref.memory_key)
            namespace, version = runs.get(printed, (ref.namespace, 0))
            items.append(Item(MEMORY, namespace, ref.memory_key, version))
    return items


def brief_items(input: Any, out: Any) -> list[Item]:
    """code.review_brief: the rationale's rows, in the trunk it read them from
    (`_rationale_namespace`) at the version that read noted, the decisions of the reading
    order's steps, and those of the PR's linked runs (`runs`), each in the namespace that
    holds it. A run row (`run_rows`) cites one of those decisions under its run's
    namespace, which need not hold it, so its receipt is the run's. A stored section
    holds no version, so its rows' versions are not recorded."""
    rationale = out.sections.get(RATIONALE) or {}
    trunk = out._rationale_namespace
    pairs = [(trunk, str(row.get("memory_key") or "")) for row in rationale.get("rows") or ()]
    steps = (out.sections.get("symbols") or {}).get("steps") or ()
    refs = [ref for step in steps for ref in step.get("decisions") or ()]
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
# An answer that has kept the caller's position (`remembered`) when its receipts are
# committed queues them as a write does: a refusal would leave the position moved and the
# list unserved, and a retry from it would skip the pull requests. The position is kept
# once the reply may leave (`once_served`): after the receipts a held call commits on
# release, which a refusal stops, and before those a reply budget holds to the flush. A
# call that asked and kept nothing is a read, and commits first as one.
receipted_code_catch_up = _receipted(catch_up_items, writes=lambda out: out.remembered)(
    handle_code_catch_up
)
receipted_code_review_brief = _receipted(brief_items)(handle_code_review_brief)
