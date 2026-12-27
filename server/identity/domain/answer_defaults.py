"""A namespace's default answer set: the namespaces an assistant answer on it reads,
besides the namespace itself, when the request names none (docs/architecture/answer-sets.md,
"The default set"). An admin's choice, stored as written and never checked against the
writer's reach: each answer reads only the members its asker may read, and a reader of the
setting who does not administer the namespace, or an admin under an audience that narrows
the request, sees only those too. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core.errors import ValidationError

# The migration that adds the column: under the ClickHouse authority an older build's
# rewrite of the registry row resets it.
ANSWER_DEFAULTS_MIGRATION: Final = 443


def normalized(value: Sequence[str], *, namespace: str, limit: int) -> list[str]:
    """`value` as stored: each name stripped, blanks and repeats dropped in order, and
    `namespace` itself left out, since an answer always reads its home. More than `limit`
    counted with the home refuses, 422 `namespaces_over_limit` with `count` and `limit`."""
    out = [n for n in dict.fromkeys(s.strip() for s in value) if n and n != namespace]
    if len(out) + 1 > limit:
        raise ValidationError(
            f"a default answer set holds at most {limit - 1} namespaces besides this one",
            reason="namespaces_over_limit",
            count=len(out) + 1,
            limit=limit,
        )
    return out


__all__ = ["ANSWER_DEFAULTS_MIGRATION", "normalized"]
