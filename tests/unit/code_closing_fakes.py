"""A fake ledger and link writer for the closing links' catch-up (`code/app/closing.py`):
the ledger reads and state `catch_up` makes over one entry's rows, the link writer as far
as it keeps each owner's derivation record, and `world`, the fixture that routes the
links' writer and record reads to it."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain import pr_links
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.code.store.index.pr_history import PrVersion
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.app.item_links_read import Derivation
from server.knowledge.app.item_links_write import Asserted
from server.knowledge.domain.source_profile import digest_text

ORG, NS = "acme", "code-widgets"
REPO = "Acme/Widgets"
CFG = SimpleNamespace(org=ORG, namespace=NS, repo=REPO, remote_repo=REPO, label="acme/widgets")


def ledger_row(n: int, excerpt: str = "", *, version: int = 0, tombstoned: bool = False) -> dict:
    """Change `n`'s ledger row as `bodies_for` reads it, at version `100 + n` unless
    `version`."""
    return {
        "pr_number": n,
        "version": version or 100 + n,
        "body_excerpt": excerpt,
        "author": "ada",
        "tombstoned_at": "2026-12-01 00:00:00" if tombstoned else None,
    }


def issue(n: int) -> str:
    """The address of REPO's issue `n`."""
    return pr_links.issue_address(REPO, n)


def totals(records: Mapping[str, Derivation], digests: Collection[str]) -> tuple[int, int]:
    """`derivation_totals` over `records`: the count and sum of those under `digests`."""
    at = [d.revision for d in records.values() if d.digest in digests]
    return len(at), sum(at)


class World:
    """The ledger reads and state `catch_up` makes, each read named in `reads`, and the
    link writer as far as it keeps each owner's record: a batch records every owner it
    wrote unless `fail`. Records are read of `repository`'s changes alone."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = {int(r["pr_number"]): r for r in rows}
        self.state: dict[str, str] = {}
        self.records: dict[str, Derivation] = {}
        self.batches: list[list[Asserted]] = []
        self.reads: list[Any] = []
        self.fail = False
        self.repository = REPO

    async def pr_history_generation(self, org: str, ns: str) -> tuple[int, int]:
        self.reads.append("generation")
        return len(self.rows), sum(int(r["version"]) for r in self.rows.values())

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
        self.state[key] = value

    async def pr_versions(self, org: str, ns: str) -> list[PrVersion]:
        self.reads.append("versions")
        return [
            PrVersion(
                n,
                int(r["version"]),
                r["tombstoned_at"] is None
                and len(str(r["body_excerpt"]).encode()) >= BODY_EXCERPT_CHARS,
            )
            for n, r in sorted(self.rows.items())
        ]

    async def bodies_for(self, org: str, ns: str, numbers: Sequence[int]) -> dict[int, Any]:
        self.reads.append(("bodies", list(numbers)))
        return {n: self.rows[n] for n in numbers if n in self.rows}

    async def derivations(self, org: str, ns: str, prefix: str) -> dict[str, Derivation]:
        assert prefix == pr_links.change_prefix(self.repository)
        self.reads.append("records")
        return {k: d for k, d in self.records.items() if k.startswith(prefix)}

    async def derivation_totals(
        self, org: str, ns: str, prefix: str, digests: Collection[str]
    ) -> tuple[int, int]:
        assert prefix == pr_links.change_prefix(self.repository)
        self.reads.append("totals")
        return totals({k: d for k, d in self.records.items() if k.startswith(prefix)}, digests)

    async def assert_batch(
        self,
        owned: Sequence[Asserted],
        *,
        writer: Any,
        asserters: Any,
        record_digests: Mapping[str, str],
    ) -> None:
        self.batches.append(list(owned))
        if self.fail:
            raise ConnectionError("store unavailable")
        for o in owned:
            self.records[o.item.owner_uri] = Derivation(
                o.item.revision, digest_text(record_digests), "current"
            )

    def derived(self) -> list[list[int]]:
        """The changes of each batch, by number."""
        prefix = len(pr_links.change_prefix(REPO))
        return [[int(o.item.owner_uri[prefix:]) for o in b] for b in self.batches]


async def _opened() -> bool:
    return True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """An empty World behind an open link gate: the links' writer and record reads."""
    w = World()
    monkeypatch.setattr(item_links_write, "links_open", _opened)
    monkeypatch.setattr(item_links_write, "assert_batch", w.assert_batch)
    monkeypatch.setattr(item_links_read, "derivations", w.derivations)
    monkeypatch.setattr(item_links_read, "derivation_totals", w.derivation_totals)
    return w
