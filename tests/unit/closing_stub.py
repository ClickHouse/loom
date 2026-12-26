"""The issues each change closes, as the code plane's readers get them from its closing
links (`server.code.app.closing`), for a test whose ledger is a fake: `Closes({change:
[issue, ...]}).install(monkeypatch)` answers every closing read from that map and keeps
each read's numbers and whether it was a caller's."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from server.code.app import closing


class Closes:
    def __init__(self, links: Mapping[int, Sequence[int]] | None = None) -> None:
        self.links = {int(c): sorted({int(i) for i in found}) for c, found in (links or {}).items()}
        self.calls: list[tuple[str, list[int], bool]] = []

    async def closing_changes(
        self, org: str, ns: str, issues: Sequence[int], *, as_caller: bool = False
    ) -> dict[int, list[int]]:
        self.calls.append(("closing_changes", [int(n) for n in issues], as_caller))
        out: dict[int, list[int]] = {}
        for n in issues:
            found = sorted(c for c, closed in self.links.items() if int(n) in closed)
            if found:
                out[int(n)] = found
        return out

    async def closed_issues(
        self, org: str, ns: str, changes: Sequence[int], *, as_caller: bool = False
    ) -> dict[int, list[int]]:
        self.calls.append(("closed_issues", [int(n) for n in changes], as_caller))
        return {int(c): self.links[int(c)] for c in changes if self.links.get(int(c))}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Closes:
        monkeypatch.setattr(closing, "closing_changes", self.closing_changes)
        monkeypatch.setattr(closing, "closed_issues", self.closed_issues)
        return self


def among(rows: Sequence[dict[str, Any]], numbers: Sequence[int]) -> list[dict[str, Any]]:
    """The rows of `rows` whose change is one of `numbers`, as `prs_among` keeps them."""
    wanted = {int(n) for n in numbers}
    return [r for r in rows if int(r["pr_number"]) in wanted]
