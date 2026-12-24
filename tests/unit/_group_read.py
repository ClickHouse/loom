"""The answer of the group read (`server.knowledge.store.source_access.group_members`)
built from rows that list their members, as its statement compares them: whether a row
names one of the reader's emails, each member trimmed and lower-cased (`holds`), and
whether an over-cap row names every reader (`everyone`). A row that states either flag
keeps it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from server.knowledge.domain.group_cap import ALL_READERS, CAP_GROUP, member


def answered(rows: Iterable[Mapping[str, Any]], emails: frozenset[str]) -> list[dict[str, Any]]:
    """`rows` as the statement answers them to a reader with `emails`: no `members`."""
    out = []
    for row in rows:
        members = {member(m) for m in row.get("members", ())}
        shown = {key: value for key, value in row.items() if key != "members"}
        shown.setdefault("holds", not emails.isdisjoint(members))
        shown.setdefault("everyone", row["group"] == CAP_GROUP and ALL_READERS in members)
        out.append(shown)
    return out


__all__ = ["answered"]
