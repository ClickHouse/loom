"""The release this build upgrades from in place (docs/operations/upgrades.md): the one
before it. A store whose ledger stops short of that release's newest migration is older,
and `loom migrate` refuses it with the release to upgrade to first. A new deployment is
not an upgrade: an empty ledger, or a ClickHouse ledger whose first run stopped short of
the migration it aimed at, which the row of its first file names (`new_deployment`). A new
deployment's Postgres files through the floor apply in one transaction (`pg_migrate`), so
its Postgres ledger is empty or at the floor. Each release sets these to the release it
follows."""

from __future__ import annotations

import re
from collections.abc import Iterable

from server.core.schema.journal import migration_number

UPGRADES_FROM = "1.4"
# The newest migration of each store that release line shipped: every 1.4 build ends at
# ClickHouse migration 119 (docs/operations/upgrades.md, "The full stop from 1.4").
CLICKHOUSE = 119
POSTGRES = 14
# The mark a run appends to the `applied_by` of the first file it records on an empty
# ClickHouse ledger (`new_deployment`), with its aim: the number of the last file it applies,
# its `--target` or else the newest file it ships. No 1.4 build or older writes it. Below
# its aim, the ledger is that run stopped short (a failed file, a killed boot) and nothing
# has served it, so the next run resumes it whatever the floor. At its aim the store may
# serve, or a restore may load a backup into it, so the floor judges it as any other ledger.
# A host name holds no space.
_NEW_DEPLOYMENT = re.compile(r" \(new deployment to (\d+)\)\Z")


def _head(applied: Iterable[str]) -> int | None:
    return max((n for n in map(migration_number, applied) if n is not None), default=None)


def refusal(store: str, applied: Iterable[str], floor: int) -> str | None:
    """Why a migration of `store` refuses the ledger `applied` (its file names), or None."""
    head = _head(applied)
    if head is None or head >= floor:
        return None
    return (
        f"this deployment is older than Loom {UPGRADES_FROM}, the release this version "
        f"upgrades from: its {store} ledger stops at migration {head}, before {floor}. "
        f"Upgrade it to {UPGRADES_FROM} first and let it migrate, then to this version "
        "(docs/operations/upgrades.md)"
    )


def new_deployment(aim: int) -> str:
    """The mark of a run on an empty ClickHouse ledger that applies through migration `aim`."""
    return f" (new deployment to {aim})"


def unfinished_aim(applied_by: str | None, applied: Iterable[str]) -> int | None:
    """The aim of a new deployment's first run, by the `applied_by` of the ledger's first
    row, while the ledger `applied` stops short of it; None for any other ledger."""
    mark = _NEW_DEPLOYMENT.search(applied_by or "")
    if mark is None:
        return None
    aim, head = int(mark.group(1)), _head(applied)
    return aim if head is None or head < aim else None
