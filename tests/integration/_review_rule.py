"""The `rules` a test hands `pg_memory.commit_versions` when it commits in the test
process: the review rule of the namespace that judges each row (a derived shadow's is its
target), read and off, as the write path's own read answers for a namespace that sets none.
A commit whose `rules` do not name that namespace for a row the whole namespace is served is
refused with 503."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from server.memory.domain.proposal_review import rule_scope


def rules_off(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], str]:
    return {rule_scope(row): "" for row in rows}
