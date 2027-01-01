"""A memory excerpt attached to a code result or symbol definition."""

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import TypeAdapter
from typing_extensions import TypedDict

from server.core.content_tag import CONTENT
from server.memory.domain.code_change import DependencyChange
from server.memory.domain.provenance import copied_of
from server.memory.domain.use_guidance import UseGuidance


class CodeLesson(TypedDict, total=False):
    memory_key: str
    namespace: str
    excerpt: str
    # Sent only for a memory copied from outside Loom (`copied_class`): over MCP its
    # `excerpt` and `suggestion` are fenced as data, as a memory hit's text is.
    source_class: str
    code_state: str
    path: Annotated[str, CONTENT]
    changed_since: str
    code_moved: Annotated[list[dict[str, Any]], CONTENT]
    dependencies_changed: list[DependencyChange]
    dependencies_changed_more: int
    dependencies_note: Annotated[str, CONTENT]
    rev: str
    first_written: str
    supersedes_key: str
    suggestion: Annotated[str, CONTENT]
    owner_symbol: Annotated[str, CONTENT]
    linked_symbols: Annotated[list[str], CONTENT]
    use_guidance: UseGuidance


code_lessons = TypeAdapter(list[CodeLesson])


def copied_class(row: Mapping[str, Any]) -> dict[str, str]:
    """A lesson's `source_class` from its memory `row`, sent for a copied one alone:
    `imported` for a row that stores no class or one Loom does not know (`copied_of`)."""
    cls = copied_of(str(row.get("source_class") or ""))
    return {"source_class": cls} if cls else {}
