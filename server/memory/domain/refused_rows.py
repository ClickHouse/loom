"""The rows a refused copy names: a namespace restore and a namespace rollback check
many rows before they write one, and their refusal says which rows to take out."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from server.core.errors import ValidationError
from server.core.listed_names import quoted_name

# The entries `detail.refused_rows` serves; `refused_rows_total` counts every one.
# not a setting: the errors reference states it to clients, as it states the 50 of `held`.
WIRE_MAX = 50


@dataclass
class RefusedRows:
    """The rows one check of a copy refuses, in the copy's order: the first `WIRE_MAX`
    by key and the count of all. Only the key and the agent are kept: the caller sent
    the payload or reads the namespace's history, and a value or what matched it is
    never served."""

    listed: list[dict[str, str]] = field(default_factory=list)
    total: int = 0

    def add(self, row: Mapping[str, Any]) -> None:
        if len(self.listed) < WIRE_MAX:
            self.listed.append({"memory_key": str(row["memory_key"]), "agent": str(row["agent"])})
        self.total += 1

    def detail(self) -> dict[str, Any]:
        return {"refused_rows": list(self.listed), "refused_rows_total": self.total}

    def message(self, why: str) -> str:
        """`why` as a single write words it, said of the first row, then how many others."""
        first, more = self.listed[0], self.total - 1
        others = f"; {more} more {'row is' if more == 1 else 'rows are'} refused" if more else ""
        key, agent = quoted_name(first["memory_key"]), quoted_name(first["agent"])
        return f"{key} (agent {agent}): {why}{others}"

    def forgotten(self) -> ValidationError:
        """The refusal of rows whose values a previous deletion refuses."""
        return ValidationError(
            self.message("the value is refused by a previous deletion"),
            reason="forgotten",
            **self.detail(),
        )
