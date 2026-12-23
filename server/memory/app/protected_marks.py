"""The mark of a served memory that only a person may change."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Protocol

from server.core.ch import get_client
from server.memory.domain import protection
from server.memory.domain.proposal_review import row_field
from server.memory.store import protected_reads
from server.observability import degradations
from server.settings import settings

MARK_TIMEOUT_S = 0.2  # not a setting: a share of one read's time, as a search's other marks


class _Served(Protocol):
    protected: bool


async def mark_protected(
    org: str, pairs: Sequence[tuple[_Served, Any]], *, timeout_s: float = MARK_TIMEOUT_S
) -> None:
    """Set `protected` on each served model whose row (a `MemoryRow` or a row dict) the
    protection of its namespace covers, whoever reads it. The rule rests on a server
    without sign-in. No rule is read when nobody stands behind a row, and one that cannot
    be read within `timeout_s` leaves the marks out."""
    held = [
        (model, str(row_field(row, "namespace")))
        for model, row in pairs
        if protection.is_protected(row)
    ]
    if not held or not settings.auth_actually_required():
        return
    try:
        guarded = await asyncio.wait_for(
            protected_reads.guarded(org, {namespace for _m, namespace in held}), timeout_s
        )
    except Exception as e:  # noqa: BLE001 — a mark is left out, the read answers
        degradations.partial("memory_protection", "rule_unread", e)
        return
    for model, namespace in held:
        model.protected = namespace in guarded


def forget_rule(org: str, namespace: str) -> None:
    """Drop this replica's cached rule of the namespace, once a change of it is stored."""
    protected_reads.forget(org, namespace)


async def protected_counts(org: str, namespace: str) -> tuple[int, int] | None:
    """The memories the protection covers in the namespace, whether or not it is on: those
    a person pinned, and the others a person verified (`protected_reads.counts`). None when
    too many keys ever held a pin or a person's attestation to count."""
    return await protected_reads.counts(get_client(), org, namespace)
