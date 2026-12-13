"""Serialize private candidate versions with namespace erasure."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from server.core import lease_writes
from server.core.datetimes import as_aware_utc
from server.core.errors import ValidationError
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.memory.domain.definitions import PRIVATE_CANDIDATE_KINDS
from server.memory.store import learnings


class EvidenceErased(ValidationError):
    """An erasure that reaches the namespace may have deleted what the candidate rests on."""


async def persist(row: dict[str, Any], *, wait_s: float = 0.0) -> None:
    """Insert a queue row; a private candidate's under the writer fence, waited for up
    to `wait_s` (`lease_writes.FenceUnavailableError` past it)."""
    if row.get("source_kind") not in PRIVATE_CANDIDATE_KINDS:
        await learnings.insert_row(row)
        return
    async with writing(row, wait_s=wait_s) as uncertain:
        uncertain(True)
        await learnings.insert_row(row)
        uncertain(False)


@asynccontextmanager
async def writing(
    row: dict[str, Any], *, wait_s: float = 0.0
) -> AsyncIterator[Callable[[bool], None]]:
    """Check the original evidence before any publication or queue side effect."""
    proposed_at = as_aware_utc(row.get("proposed_at"))
    if proposed_at is None:
        raise ValidationError("a private candidate must retain its original proposal time")
    org, namespace = str(row["org"]), str(row["namespace"])
    async with lease_writes.fenced_many([f"definition.writer/{org}"], wait_s=wait_s) as uncertain:
        # A candidate read before deletion can reach this lease after erasure completes.
        erasures = await ledger_reads.unfinished_reaching(
            org, namespace, None, int(proposed_at.timestamp()), ledger_reads.LEDGER_CLOCK_MARGIN_S
        )
        if any(may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace) for r in erasures):
            raise EvidenceErased("the candidate evidence may have been erased")
        yield uncertain
