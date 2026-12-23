"""The audit chain's markers for a receipt delete that runs outside an erasure: the purge of
a rolling source whose credential was revoked (`server/knowledge/app/revocation_purge.py`)
deletes its copies' read receipts through the memory store, which runs the writer it is
handed before each statement (`audit_chain.MarkRemoved`). The writer is the erasures' own
(`removal_markers.mark`), so a recount of a sealed window reads the purge's removals as
lawful, and a marker that cannot be written stops the delete."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient
from server.erasure.store import removal_markers


@dataclass(frozen=True, slots=True)
class Revoked:
    """Writes `revoked` markers under `removal_id`, which names the revocation."""

    removal_id: str

    async def __call__(self, table: str, where: str, params: dict[str, Any], ch: _CHClient) -> None:
        await removal_markers.mark(
            table, where, params, reason="revoked", removal_id=self.removal_id, ch=ch
        )


def revoked(source_id: str, learned_at: datetime) -> Revoked:
    """The markers of a revocation purge's receipt deletes, under the source's id and the
    time the revocation was learned, as the purge's audit row names them
    (`<source id>@<learned_at>`, learned_at in ISO 8601)."""
    return Revoked(f"{source_id}@{learned_at.isoformat()}")
