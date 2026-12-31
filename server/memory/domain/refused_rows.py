"""The rows a refused copy names: a namespace restore and a namespace rollback check
many rows before they write one, and their refusal says which rows to take out."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Any

from server.core.errors import ValidationError
from server.core.listed_names import quoted_name, shown_name
from server.core.naming import SENTINEL

# The entries `detail.refused_rows` serves; `refused_rows_total` counts every one.
# not a setting: the errors reference states it to clients, as it states the 50 of `held`.
WIRE_MAX = 50


@dataclass
class RefusedRows:
    """The rows one check of a copy refuses, in the copy's order: the first `WIRE_MAX`
    and the count of all. An entry is the identity of a row inside the namespace, as
    the copy would write it: `memory_key`, `agent`, `user_id` and `session_id`. A
    deletion refuses a text for one user, so a key and an agent alone would also name
    the rows of the users it does not refuse. A payload can hold a row more than once:
    each of them is counted, and the identity is listed once. A row with a name an
    answer may not repeat (`shown_name`: one too long to list) is counted and not listed,
    so the detail stays bounded whatever the payload names. So is a row its caller's label
    scope leaves out (`unread`, by `(org, namespace, agent, user_id, session_id,
    memory_key)`). The caller sent these names in the payload or, as an administrator of
    the namespace, reads them in its history (`memory.changes`); a value or what matched
    it is never served."""

    listed: list[dict[str, str]] = field(default_factory=list)
    total: int = 0
    unread: AbstractSet[tuple[str, ...]] = frozenset()

    def add(self, row: Mapping[str, Any]) -> bool:
        """Count `row`, and list it where an answer may name it. Returns whether its caller
        reads it: a refusal tells nothing else of a row it does not (`unread`)."""
        entry = {
            "memory_key": str(row["memory_key"]),
            "agent": str(row["agent"]),
            "user_id": str(row.get("user_id") or SENTINEL),
            "session_id": str(row.get("session_id") or SENTINEL),
        }
        self.total += 1
        if (
            self.unread
            and (
                str(row.get("org")),
                str(row.get("namespace")),
                entry["agent"],
                entry["user_id"],
                entry["session_id"],
                entry["memory_key"],
            )
            in self.unread
        ):
            return False
        # At most `WIRE_MAX` comparisons a row: a full list is not searched.
        if (
            len(self.listed) < WIRE_MAX
            and all(shown_name(name) is not None for name in entry.values())
            and entry not in self.listed
        ):
            self.listed.append(entry)
        return True

    def detail(self) -> dict[str, Any]:
        return {"refused_rows": list(self.listed), "refused_rows_total": self.total}

    def message(self, why: str) -> str:
        """`why` as a single write words it, said of the first row, then how many others.
        The row is named by its key and agent, and by the user and the session it has.
        With no row listed, the count of the refused rows and `why`."""
        if not self.listed:
            rows = "row is" if self.total == 1 else "rows are"
            return f"{self.total} {rows} refused: {why}"
        first, more = self.listed[0], self.total - 1
        others = f"; {more} more {'row is' if more == 1 else 'rows are'} refused" if more else ""
        who = f"agent {quoted_name(first['agent'])}"
        for label, column in (("user", "user_id"), ("session", "session_id")):
            if first[column] != SENTINEL:
                who += f", {label} {quoted_name(first[column])}"
        return f"{quoted_name(first['memory_key'])} ({who}): {why}{others}"

    def forgotten(self) -> ValidationError:
        """The refusal of rows whose values a previous deletion refuses."""
        return ValidationError(
            self.message("the value is refused by a previous deletion"),
            reason="forgotten",
            **self.detail(),
        )
