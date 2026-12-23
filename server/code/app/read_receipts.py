"""code.search, code.symbol, code.edit_context, code.trace and code.ask as the ops serve
them: with a read receipt for each unit of code the answer serves or cites, and for each
memory row it prints as a lesson.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handlers are wrapped here
and the ops are declared with these. A unit's receipt (`code_unit`) names its id and the
hash of its body the answer carries; a lesson's (`memory`) names the row at the revision
the lesson read noted (`path_lessons`, `code_plane_reads.lessons_for_symbol`). A handler
another op calls directly records nothing of its own.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from server.code.app import result_lessons
from server.code.app.ask import handle_code_ask
from server.code.app.search.handler import handle_code_search
from server.code.app.symbol import handle_code_edit_context, handle_code_symbol, handle_code_trace
from server.memory.app.read_receipts import records_receipts
from server.memory.domain.read_receipts import CODE_UNIT, MEMORY, Item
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
    namespace = result_lessons.searched_namespace(input)
    items: list[Item] = []
    for unit in getattr(out, "results", None) or getattr(out, "definitions", None) or ():
        if (item := _unit_item(unit, namespace)) is not None:
            items.append(item)
        items += _lesson_items(unit.lessons)
    return items + _lesson_items(getattr(out, "lessons", None) or ())


def cited_items(input: Any, out: Any) -> list[Item]:
    """code.ask: each unit its answer cites, or was shown when it cites none
    (`citations`), by id. A citation carries no body hash."""
    return [
        Item(CODE_UNIT, str(input.namespace), str(cited["unit_id"]), 0)
        for cited in out.citations
        if cited.get("unit_id")
    ]


receipted_code_search = records_receipts(unit_items)(
    result_lessons.WithLessons(handle_code_search, result_lessons.search_paths)
)
receipted_code_symbol = records_receipts(unit_items)(handle_code_symbol)
receipted_code_edit_context = records_receipts(unit_items)(handle_code_edit_context)
receipted_code_trace = records_receipts(unit_items)(handle_code_trace)
receipted_code_ask = records_receipts(cited_items)(handle_code_ask)
