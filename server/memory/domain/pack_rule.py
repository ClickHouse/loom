"""Which memory rows a pack serves, for the reads whose answer holds no row the pack could
judge itself: a count, a date difference, a session digest, a procedure's body."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from server.core.datetimes import parse_iso_dt
from server.memory.domain import fact_scope, memory_stage
from server.memory.domain.fact_scope import ServeLine


@dataclass(frozen=True, slots=True)
class PackRule:
    """Decided rows, on the `line` of work, with no `repo:` tag or one of `repo_tags`
    (none = every repository's). `serves` and `sql` are twins."""

    line: ServeLine
    repo_tags: tuple[str, ...] = ()

    def serves(self, row: Any) -> bool:
        """Whether a pack serves the `MemoryRow` `row`."""
        return (
            memory_stage.row_stage(row) != "undecided"
            and fact_scope.same_repository(row.tags, self.repo_tags)
            and fact_scope.in_line(
                row.tags, row.session_id, self.line, created_at=parse_iso_dt(row.created_at)
            )
        )

    def sql(self, params: dict[str, Any]) -> str:
        """The rows of `loom.memory` a pack serves; binds what it reads in `params`."""
        params.update(fact_scope.in_line_params(self.line), repo_tags=list(self.repo_tags))
        return (
            f"(NOT {memory_stage.UNDECIDED_SQL} AND {fact_scope.SAME_REPOSITORY_SQL}"
            f" AND {fact_scope.in_line_sql()})"
        )


def rule_of(input: Any) -> PackRule | None:
    """The rule of a search or procedure match a pack or the stack makes (`_serve_line`,
    `_repo_tags`); None for an explicit read, which serves every row."""
    line = input._serve_line
    return None if line is None else PackRule(line, input._repo_tags)
