"""The release this build upgrades from in place (docs/operations/upgrades.md): the one
before it. A store whose ledger stops short of that release's newest migration is older,
and `loom migrate` refuses it with the release to upgrade to first. A new deployment is
not an upgrade: an empty ledger, or a ClickHouse ledger whose first run stopped short,
which the row of its first file names (`NEW_DEPLOYMENT`). Each release sets these to the
release it follows."""

from __future__ import annotations

from collections.abc import Iterable

from server.core.schema.journal import migration_number

UPGRADES_FROM = "1.4"
# The newest migration of each store that release line shipped: every 1.4 build ends at
# ClickHouse migration 119 (docs/operations/upgrades.md, "The full stop from 1.4").
CLICKHOUSE = 119
POSTGRES = 14
# Appended to the `applied_by` of the first file a run records on an empty ClickHouse
# ledger. No 1.4 build or older writes it, so a ledger whose first row carries it and that
# stops below the floor is a new deployment whose first run stopped short (a failed file, a
# killed boot): it has served no release, and the next run resumes it. A host name holds
# no space.
NEW_DEPLOYMENT = " (new deployment)"


def refusal(store: str, applied: Iterable[str], floor: int) -> str | None:
    """Why a migration of `store` refuses the ledger `applied` (its file names), or None."""
    held = [n for n in map(migration_number, applied) if n is not None]
    if not held or max(held) >= floor:
        return None
    return (
        f"this deployment is older than Loom {UPGRADES_FROM}, the release this version "
        f"upgrades from: its {store} ledger stops at migration {max(held)}, before {floor}. "
        f"Upgrade it to {UPGRADES_FROM} first and let it migrate, then to this version "
        "(docs/operations/upgrades.md)"
    )


def started_new(applied_by: str | None) -> bool:
    """Whether a ledger's first row, by its `applied_by`, began a new deployment."""
    return applied_by is not None and applied_by.endswith(NEW_DEPLOYMENT)
