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
from server.core.lite_command import lite_flags, lite_move, named
from server.settings import settings

_MOVED = (
    "SELECT move_id, target, updated_at FROM loom.deployment_moves FINAL "
    "WHERE role = 'source' AND state = 'moved' ORDER BY updated_at DESC LIMIT 1"
)


# The command that sets the row `released`; a Lite directory's runs under Lite's settings.
RELEASE = "`loom deployment move --release-source`"


def lite_release(path: str) -> str:
    """The release of the Lite directory `path`: the Lite package's command, which a pipx or
    uv install puts on PATH alone, and the `loom` CLI's."""
    return named(lite_move(lite_flags(path), " --release-source"))


def refusal(move_id: str, target: str, moved_at: Any, release: str, *, gates: bool) -> str:
    """Why stores a move or an absorb fenced refuse. An absorb's (`move_id` an absorb id)
    names the deployment that serves the orgs now, whose stores are not this one's, and when
    a release keeps one deployment serving each org. Where this process refuses the orgs its
    own directory suspended (`gates`, `org_registry.gates_locally`: the ClickHouse
    authority, auth on), the absorb's suspension of them holds, so a release serves none
    until each is deleted here or reactivated; elsewhere (the Postgres authority, or auth
    off) nothing here holds them back, and no org op runs."""
    if move_id.startswith(ABSORB_PREFIX):
        absorbed = (
            f"this deployment's orgs were absorbed into the deployment on {target} at "
            f"{iso_utc_ms(moved_at)}, which serves them: these stores hold their copy of that "
            "time"
        )
        if not gates:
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
    store before the migration that adds the table was never moved."""
    try:
        row = await ch.query_one(_MOVED)
    except Exception as e:  # only a store without the table is judged here; the rest raise
        if error_code(e) == UNKNOWN_TABLE_CODE:
            return None
        raise
    if not row:
        return None
    release = lite_release(settings.chdb_path) if settings.storage == "chdb" else RELEASE
    gates = org_registry.gates_locally()
    return refusal(str(row["move_id"]), str(row["target"]), row["updated_at"], release, gates=gates)
