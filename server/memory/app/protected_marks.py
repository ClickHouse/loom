"""The mark of a served memory that only a person may change."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from server.memory.domain import protection
from server.memory.domain.proposal_review import row_field
from server.memory.store import protected_reads
from server.observability import degradations
from server.settings import settings


class _Served(Protocol):
    protected: bool


async def mark_protected(org: str, pairs: Sequence[tuple[_Served, Any]]) -> None:
    """Set `protected` on each served model whose row (a `MemoryRow` or a row dict) the
    protection of its namespace covers, whoever reads it. The rule rests on a server
    without sign-in. No rule is read when nobody stands behind a row, and one that cannot
    be read leaves the marks out."""
    held = [
        (model, str(row_field(row, "namespace")))
        for model, row in pairs
        if protection.is_protected(row)
    ]
    if not held or not settings.auth_actually_required():
        return
    try:
        guarded = await protected_reads.guarded(org, {namespace for _m, namespace in held})
    except Exception as e:  # noqa: BLE001 — a mark is left out, the read answers
        degradations.partial("memory_protection", "rule_unread", e)
        return
    for model, namespace in held:
        model.protected = namespace in guarded
