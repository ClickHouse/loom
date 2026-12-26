"""A deployment's stores that `loom deployment move` moved away from, or whose every org an
absorb into another deployment took (`loom instance absorb`): they hold the copy of that
time, and a process that served them again would take writes the deployment that serves
them now never sees. The move or the absorb records itself in the source's
`loom.deployment_moves` (role `source`, state `moved`); a boot reads it and refuses, naming
where the deployment or its orgs went, until `loom deployment move --release-source`
(`clickhouse-loom-lite --move --release-source` for a Loom Lite directory) sets the row
`released` (docs/architecture/deployment-moves.md)."""

from __future__ import annotations

from typing import Any

from server.core import org_registry
from server.core.absorbs_here import ABSORB_PREFIX
from server.core.ch_errors import UNKNOWN_TABLE_CODE, error_code
from server.core.datetimes import iso_utc_ms
from server.core.errors import SchemaPendingError
from server.core.lite_command import lite_flags, lite_move, named
from server.settings import settings

_MOVED = (
    "SELECT move_id, target, from_shape, updated_at FROM loom.deployment_moves FINAL "
    "WHERE role = 'source' AND state = 'moved' ORDER BY updated_at DESC LIMIT 1"
)

# The one migration that creates the table. A store whose ledger lacks it was never moved:
# a move and an absorb refuse a store that lacks a migration of their build. A later file
# that created the table again (a sort-key rebuild) would be pending over stores that can
# hold a `moved` row, whose read the client refuses: the refusal naming it raises, and
# `test_one_migration_creates_the_moves_table_the_boot_reads` fails until this read
# reaches those stores.
CREATED_BY = "436_deployment_moves.sql"

# The command that sets the row `released`; a Lite directory's runs under Lite's settings.
RELEASE = "`loom deployment move --release-source`"


def lite_release(path: str) -> str:
    """The release of the Lite directory `path`: the Lite package's command, which a pipx or
    uv install puts on PATH alone, and the `loom` CLI's."""
    return named(lite_move(lite_flags(path), " --release-source"))


# An absorb's rows name the shape of both deployments, under the Postgres authority
# `deployment_shapes.POSTGRES`, where neither has an org directory to suspend orgs in.
POSTGRES_SHAPE = "clickhouse+postgres"


def orgs_held(from_shape: str) -> bool:
    """Whether this deployment holds back the orgs an absorb whose row names `from_shape`
    took: its fence suspended them in this deployment's directory, as under the ClickHouse
    authority, and this process refuses the orgs that directory suspends
    (`org_registry.gates_locally`: no router, auth on). Both, so that a process set to
    another authority than the absorb's, or with auth off, never says they are held. A
    command judges by the settings it runs with, which a release's output says."""
    return from_shape != POSTGRES_SHAPE and org_registry.gates_locally()


def refusal(move_id: str, target: str, moved_at: Any, release: str, *, held: bool) -> str:
    """Why stores a move or an absorb fenced refuse. An absorb's (`move_id` an absorb id)
    names the deployment that serves the orgs now, whose stores are not this one's, and when
    a release keeps one deployment serving each org. Where this deployment holds those orgs
    back (`held`, `orgs_held`), a release serves none until each is deleted here or
    reactivated; elsewhere (the Postgres authority, or auth off) nothing here holds them
    back, and no org op runs."""
    if move_id.startswith(ABSORB_PREFIX):
        absorbed = (
            f"this deployment's orgs were absorbed into the deployment on {target} at "
            f"{iso_utc_ms(moved_at)}, which serves them: these stores hold their copy of that "
            "time"
        )
        if not held:
            return (
                f"{absorbed}. Retire this deployment, whose people sign in there. Nothing here "
                "holds those orgs back (the Postgres authority, or auth off), so run "
                f"{release} only once that deployment is gone: one deployment serves each org"
            )
        return (
            f"{absorbed}, those orgs suspended in this deployment's directory. Retire this "
            f"deployment, whose people sign in there. Run {release} only to reuse these "
            "stores for other orgs, then delete those orgs here (org.delete), or once that "
            "deployment no longer serves them (org.update, then org.delete there), then "
            "reactivate them here (org.update): one deployment serves each org"
        )
    return (
        f"this deployment moved to {target} at {iso_utc_ms(moved_at)}: these stores hold its "
        f"copy of that time. Point this process at the target's stores, or run {release} to "
        "serve this copy again"
    )


async def moved_refusal(ch: Any) -> str | None:
    """Why a process refuses these stores when they were moved away from, else None. A
    store before the migration that adds the table (`CREATED_BY`) was never moved:
    ClickHouse has no such table, or the client refuses the read first, as a boot reads it
    before applying its migrations."""
    try:
        row = await ch.query_one(_MOVED)
    except SchemaPendingError as e:
        if e.extra.get("migration") == CREATED_BY:
            return None
        raise
    except Exception as e:  # only a store without the table is judged here; the rest raise
        if error_code(e) == UNKNOWN_TABLE_CODE:
            return None
        raise
    if not row:
        return None
    release = lite_release(settings.chdb_path) if settings.storage == "chdb" else RELEASE
    held = orgs_held(str(row["from_shape"]))
    return refusal(str(row["move_id"]), str(row["target"]), row["updated_at"], release, held=held)
