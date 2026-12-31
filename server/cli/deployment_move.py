"""`loom deployment move`: move this deployment onto other stores, every row with it
(docs/operations/deployment-moves.md, docs/architecture/deployment-moves.md).

A deployment has one of three shapes, and moves up them or sideways, never down
(`server.identity.domain.deployment_shapes`).

The source is the deployment this process's settings name (for Lite, `loom lite --move`
runs this command under Lite's settings and key). The target is a ClickHouse URL, a
Postgres DSN, or both. In order, `--apply`:

1. refuses stores a move or an absorb already moved away from (`server.core.moved_away`),
   and while a process of the source serves (`--allow-live` makes the run a pre-copy pass
   that leaves the cutover only what changes after it);
2. refuses a deployment whose stores are not at this build's version: an upgrade keeps
   a deployment's type and a move changes it, never both at once
   (`server.identity.domain.deployment_versions`); prepares the target with this build's
   `loom ch-setup` and migrations, run as children under the target's settings;
3. copies every ClickHouse table partition by partition and verifies each
   (`server/cli/move_ch.py`), and under the Postgres authority every Postgres table
   (`server/cli/move_pg.py`);
4. moving from ClickHouse to Postgres, switches the memory authority on the target
   (`loom authority switch`) and runs the Postgres authority's first-boot steps;
5. records the move in both stores: the source refuses to serve its stale copy from then
   on (`server.core.moved_away`) until `--release-source`.

A move that stopped part way is recorded on the source's ClickHouse: a run naming its
target resumes it, and one naming another target is refused until `--abandon` forgets it.

Nothing is deleted from the source."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from server.cli import authority_switch, move_ch, move_pg
from server.cli.move_ch import Endpoint, MoveRefused, ServerAddress
from server.core import ch_errors, moved_away
from server.core.absorbs_here import ABSORB_PREFIX
from server.core.lite_command import lite_flags, lite_move, named
from server.identity.domain.deployment_shapes import (
    CLICKHOUSE,
    LITE,
    POSTGRES,
    RANK,
    postgres_address,
    postgres_mismatch,
    postgres_parts,
)

# A table or database a store does not hold: it holds none of the rows read there.
MISSING = (ch_errors.UNKNOWN_TABLE_CODE, ch_errors.UNKNOWN_DATABASE_CODE)

# Each store's record of the moves it took part in (`server.core.moved_away` reads it).
MOVES_TABLE = "deployment_moves"
# Where a target password is read when its URL or DSN carries none.
CH_PASSWORD_ENV = "LOOM_MOVE_CH_PASSWORD"
PG_DSN_ENV = "LOOM_MOVE_PG_DSN"
# The Loom content tables a deployment writes as soon as it serves: a target holding rows
# in any is another deployment, which takes this one in by `loom instance absorb` instead.
_CONTENT = ("namespaces", "memory", "documents", "audit_log")
# The same for a target Postgres.
_PG_CONTENT = ("memory_current", "memory_journal", "knowledge_heads", "orgs")


def add_move_parser(dsub: Any) -> None:
    p = dsub.add_parser(
        "move",
        help="Move this deployment onto another ClickHouse, add Postgres, or both, every "
        "row with it: Loom Lite to a ClickHouse server, a server to ClickHouse Cloud, "
        "ClickHouse to ClickHouse and Postgres. Dry run by default; a release writes at "
        "once.",
    )
    p.add_argument(
        "--to-clickhouse",
        metavar="URL",
        help="the target ClickHouse, https://user@host:8443[/database]; its password from "
        f"the URL or {CH_PASSWORD_ENV}. Omitted: the deployment stays on its ClickHouse",
    )
    p.add_argument(
        "--to-postgres",
        metavar="DSN",
        help="the target Postgres (the memory authority), or set "
        f"{PG_DSN_ENV} to keep the password out of the process list",
    )
    p.add_argument("--parallel", type=int, default=4, help="tables copied at once (default 4)")
    p.add_argument(
        "--verify",
        choices=["hash", "count"],
        default="hash",
        help="check each copied partition by its row count and a sum of row hashes "
        "(hash, the default) or by its row count alone",
    )
    p.add_argument(
        "--allow-live",
        action="store_true",
        help="copy while the source serves: a pre-copy pass, which records the partitions "
        "it copied; the run without it, with the source stopped, copies only what changed "
        "since and completes the move",
    )
    p.add_argument(
        authority_switch.FORGET_DELETED,
        action="store_true",
        help="with a move to Postgres (--to-postgres or LOOM_MOVE_PG_DSN) from a ClickHouse "
        "deployment: move although this deployment deleted orgs, whose refusal the Postgres "
        "authority does not keep: an unexpired token of one serves again, so revoke those "
        "first (loom revoke-token)",
    )
    p.add_argument(
        "--release-source",
        action="store_true",
        help="let this deployment's stores serve again after they were moved away from or "
        "an absorb took every org they held; the refusal they answer says when. Written at "
        "once: it takes no --apply",
    )
    p.add_argument(
        "--abandon",
        action="store_true",
        help="forget a move of this deployment that stopped part way, whose target is gone "
        "or wrong, so that a run may name another target; refused once the move wrote "
        "the record it moves to here. What it copied stays on its target",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="move, or abandon; without it the plan is printed and nothing written",
    )
    p.set_defaults(func=_cmd_move)


# ---- the plan ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Side:
    shape: str
    clickhouse: Endpoint
    address: ServerAddress | None  # None for Loom Lite
    pg_dsn: str

    def describe(self) -> str:
        """Where the stores are, as the record keeps it: the ClickHouse URL with its user
        and no password, and the Postgres hosts and database with no user, password or
        option. So a target named again under another ClickHouse user is another target."""
        if not self.pg_dsn:
            return self.clickhouse.describe
        where = postgres_address(self.pg_dsn, os.environ.get("PGPORT", ""))
        where = where or "(a DSN that names no host)"
        return f"{self.clickhouse.describe} + Postgres {where}"


def _masked_dsn(dsn: str) -> str:
    """A Postgres URL with its password, in the user part or the query, shown as ***."""
    import urllib.parse

    parsed = urllib.parse.urlsplit(dsn)
    if parsed.scheme not in ("postgres", "postgresql"):
        return "<the target's Postgres DSN>"
    userinfo, at, hostport = parsed.netloc.rpartition("@")
    if ":" in userinfo:
        userinfo = userinfo.split(":", 1)[0] + ":***"
    query = urllib.parse.urlencode(
        [
            (k, "***" if k == "password" else v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        ],
        safe="*",
    )
    return urllib.parse.urlunsplit(parsed._replace(netloc=f"{userinfo}{at}{hostport}", query=query))


def source_side() -> Side:
    from server.core import pg
    from server.settings import settings

    pg_dsn = settings.pg_dsn if pg.enabled() else ""
    if settings.storage == "chdb":
        return Side(LITE, move_ch.lite_endpoint(settings.chdb_path, settings.ch_database), None, "")
    from server.core.ch_target import ch_secure

    address = ServerAddress(
        settings.ch_host,
        int(settings.ch_port),
        settings.ch_user,
        settings.ch_password,
        ch_secure(),
        settings.ch_database,
    )
    shape = POSTGRES if pg.enabled() else CLICKHOUSE
    return Side(shape, move_ch.server_endpoint(address), address, pg_dsn)


def target_dsn(args: argparse.Namespace) -> str:
    """The target Postgres the move names, or ''."""
    return str(args.to_postgres or os.environ.get(PG_DSN_ENV, ""))


def target_side(args: argparse.Namespace, source: Side) -> Side:
    pg_dsn = target_dsn(args)
    if args.to_clickhouse:
        address = move_ch.parse_clickhouse_url(
            args.to_clickhouse, os.environ.get(CH_PASSWORD_ENV, "")
        )
    elif source.address is not None and pg_dsn:
        address = source.address  # Postgres added beside the deployment's own ClickHouse
    else:
        raise MoveRefused(
            "name the target: --to-clickhouse URL, --to-postgres DSN, or both "
            "(Loom Lite moves to a ClickHouse server)"
        )
    if source.shape == POSTGRES and not pg_dsn:
        raise MoveRefused(
            "this deployment keeps its memory in Postgres: a move keeps it there, so name "
            "the target Postgres too (--to-postgres); no move goes back to ClickHouse alone"
        )
    pgport = os.environ.get("PGPORT", "")
    if pg_dsn and not all(postgres_parts(pg_dsn, pgport)):
        if all(postgres_parts(pg_dsn, "")):
            raise MoveRefused(
                f"PGPORT ({pgport}) is not a port, nor one port for each host of the target "
                "Postgres, which the driver refuses even where the URL gives each host its "
                "port: unset PGPORT or set it to one port, or name the port in the query "
                "(postgresql:///database?host=host&port=5432)"
            )
        # The move's records name it by its address alone, which tells a resume from a run
        # into another database: a database the driver picks from the user or the
        # environment, or a service file's, is not in it.
        raise MoveRefused(
            "name the target Postgres by a URL with its host and database, and no service: "
            "postgresql://user@host:port/database, or ?host=/its/socket/directory"
        )
    shape = POSTGRES if pg_dsn else CLICKHOUSE
    return Side(shape, move_ch.server_endpoint(address), address, pg_dsn)


def same_clickhouse(a: Side, b: Side) -> bool:
    return (
        a.address is not None
        and b.address is not None
        and (a.address.host, a.address.port, a.address.database)
        == (b.address.host, b.address.port, b.address.database)
    )


def check_direction(source: Side, target: Side) -> None:
    if RANK[target.shape] < RANK[source.shape]:
        raise MoveRefused(f"no move goes from {source.shape} down to {target.shape}")
    if same_clickhouse(source, target) and source.pg_dsn == target.pg_dsn:
        raise MoveRefused("the target is the deployment's own stores: nothing to move")


def check_not_moved_away(source: Side) -> None:
    """Refuse stores a finished move or an absorb fenced (role `source`, state `moved`), as
    a boot does: they hold the deployment's copy of that time, and a copy of them would
    serve beside the deployment that moved on. No process of them beats, so the check that
    the source stopped would pass. Stores released since (`--release-source`) move."""
    from server.settings import settings

    client = move_ch.connect(source.clickhouse)
    fenced = [
        m
        for m in _moves(client, source.clickhouse.database)
        if m["role"] == "source" and m["state"] == "moved"
    ]
    if fenced:
        last = max(fenced, key=lambda m: m["updated_at"])
        release = (
            moved_away.lite_release(settings.chdb_path)
            if source.shape == LITE
            else moved_away.RELEASE
        )
        raise MoveRefused(
            moved_away.refusal(
                str(last["move_id"]),
                str(last["target"]),
                last["updated_at"],
                release,
                held=moved_away.orgs_held(str(last["from_shape"])),
            )
        )


def check_unfinished(source: Side, target: Side) -> None:
    """Refuse a run naming another target than a move of this source that stopped part
    way, which the source's ClickHouse records (`_begun`): that move may have written the
    record it moves to, and its target may serve. It finishes where it began, or is
    abandoned (`--abandon`).

    Then the source's records are compared as a boot compares them: the ClickHouse record
    names the configured authority, and under Postgres the source's Postgres records the
    same deployment and epoch (`postgres_mismatch`). A move of the Postgres alone fences
    nothing in the Postgres it leaves: the ClickHouse both share serves the target, and
    records the next epoch. A move that keeps the ClickHouse and stopped part way already
    wrote there the record it moves to (a switch's freeze, a Postgres move's next epoch),
    beside its target's row: its rerun resumes it, and the records are not compared."""
    begun = _begun(source)
    if other := [m for m in begun if m["target"] != target.describe()]:
        raise MoveRefused(
            f"a move of this deployment to {other[-1]['target']} stopped part way: run it "
            "again naming that target, which resumes it, or abandon it with "
            f"{_command(source, '--abandon --apply')}"
        )
    if not any(m["role"] == "target" for m in begun):
        client = move_ch.connect(source.clickhouse)
        _check_recorded(source, _recorded_authority(client, source.clickhouse.database))


def _begun(source: Side) -> list[dict[str, Any]]:
    """The moves of this deployment that stopped part way, as its own ClickHouse records
    them: every row there in state `copying` but an absorb's. A move of these stores writes
    one (the source's row of a move to another ClickHouse, the target's of one that keeps
    it), and so does a move into them that stopped part way, whose target row stays here:
    if these stores serve after all, a move from them names that move, and `--abandon`
    forgets it. No move or absorb copies the table, so a row is not matched by how its
    source was spelled when it was written: a user or host name changed since finds it."""

    client = move_ch.connect(source.clickhouse)
    return [
        m
        for m in _moves(client, source.clickhouse.database)
        if m["state"] == "copying" and not str(m["move_id"]).startswith(ABSORB_PREFIX)
    ]


def _command(source: Side, flags: str) -> str:
    """This command with `flags`, as the operator runs it on the source: a Loom Lite
    directory's under Lite's settings."""
    from server.settings import settings

    if source.shape == LITE:
        return named(lite_move(lite_flags(settings.chdb_path), f" {flags}"))
    return f"`loom deployment move {flags}`"


def _check_recorded(source: Side, recorded: dict[str, Any] | None) -> None:
    """Refuse a source whose ClickHouse record `recorded` names another authority than the
    source's configuration, or, under Postgres, another deployment or epoch than its
    Postgres records: a Postgres a move of the Postgres alone left behind records the
    epoch before the move's (`postgres_mismatch`)."""
    from server.core import pg_profile

    if recorded is not None and recorded["authority"] != _authority(source):
        raise MoveRefused(str(pg_profile.other_authority(recorded)))
    if not source.pg_dsn:
        return
    if recorded is None:
        raise MoveRefused(
            "this ClickHouse records no Postgres authority: it is a ClickHouse deployment, "
            "or one not booted yet with LOOM_BOOT_MIGRATE on"
        )
    held = asyncio.run(_postgres_deployment(source.pg_dsn))
    if held is None:
        raise MoveRefused(
            "LOOM_PG_DSN names a database that records no authority: name the Postgres the "
            "deployment's servers use now"
        )
    mismatch = postgres_mismatch(
        (str(held["deployment_id"]), int(held["epoch"])),
        (str(recorded["deployment_id"]), int(recorded["epoch"])),
        whose="this deployment's",
    )
    if mismatch:
        raise MoveRefused(mismatch)


def _recorded_authority(client: Any, database: str) -> dict[str, Any] | None:
    """The authority record of the ClickHouse at `client`, or None where it records none
    (a store migrated before the table, or never booted)."""
    try:
        rows = client.query(
            "SELECT authority, epoch, deployment_id FROM "
            f"{move_ch.quoted(database)}.storage_authority FINAL LIMIT 1"
        ).named_results()
    except Exception as e:  # a store without the table or database records none
        if ch_errors.error_code(e) not in MISSING:
            raise
        return None
    found = list(rows)
    return dict(found[0]) if found else None


async def _postgres_deployment(dsn: str) -> dict[str, Any] | None:
    """The (deployment id, epoch) the Postgres at `dsn` records, or None where it records
    none."""
    import asyncpg

    conn = await move_pg.connect(dsn)
    try:
        row = await conn.fetchrow("SELECT deployment_id, epoch FROM loom.authority")
    except asyncpg.exceptions.UndefinedTableError:
        return None
    finally:
        await conn.close()
    return dict(row) if row else None


def check_version(source: Side) -> None:
    """The deployment runs this build's version on the type it has: a move never upgrades."""
    from server.cli.deployment_version import standings
    from server.identity.domain.deployment_versions import move_refusal

    client = move_ch.connect(source.clickhouse)
    if why := move_refusal(standings(client, source.clickhouse.database, source.pg_dsn)):
        raise MoveRefused(why)


def check_no_absorb(source: Side) -> None:
    """Refuse while an absorb begun on the deployment has not landed. A move carries no
    absorb's record (`move_ch.NOT_COPIED`): on the new stores the absorb could neither land
    nor delete what it copied, and no claim would keep its orgs' names; a move that changes
    the type leaves it a target of another type too. No absorb lands in Loom Lite."""
    from server.core import absorbs_here

    if source.clickhouse.kind != "server":
        return
    client = move_ch.connect(source.clickhouse)
    if begun := absorbs_here.unlanded_in(client, source.clickhouse.database):
        which = "; ".join(
            f"{', '.join(a.orgs)} from deployment {a.deployment} (abandon: `loom instance "
            f"absorb --abandon '{a.key}' --apply`)"
            for a in begun
        )
        raise MoveRefused(
            f"an absorb begun here has not landed: {which}. A move carries no absorb's "
            "record: land each with its last pass, or abandon it, then move"
        )


def check_directory_settled(source: Side, *, forget_deleted: bool) -> None:
    """Refuse a move to the Postgres authority, before it copies, while the source's own
    org directory holds an org that is not active, as the switch it runs would
    (`authority_switch.UNSETTLED_ORGS`): an org an absorb gave away would serve again, and
    an unexpired token of a deleted org would, unless `forget_deleted` says they are
    revoked."""
    client = move_ch.connect(source.clickhouse)
    database = move_ch.quoted(source.clickhouse.database)
    rows = client.query(authority_switch.UNSETTLED_ORGS.format(database=database)).result_rows
    if refusal := authority_switch.unsettled_refusal(rows, "move", forget_deleted=forget_deleted):
        raise MoveRefused(refusal)


@dataclass(frozen=True)
class Steps:
    copy_clickhouse: bool
    copy_postgres: bool
    switch_authority: bool


def steps_for(source: Side, target: Side) -> Steps:
    return Steps(
        copy_clickhouse=not same_clickhouse(source, target),
        copy_postgres=source.shape == POSTGRES,
        switch_authority=source.shape != POSTGRES and target.shape == POSTGRES,
    )


# ---- child processes ---------------------------------------------------------------------


def _target_env(target: Side, authority: str, steps: Steps) -> dict[str, str]:
    """This process's environment with the target's stores in place of the source's:
    a variable set here wins over the settings file both read. A second compute of the
    source's ClickHouse (`LOOM_CH_ANALYST_HOST`) is not one of the target's."""
    assert target.address is not None
    a = target.address
    env = {k: v for k, v in os.environ.items() if k not in ("LOOM_CHDB_PATH",)}
    env.update(
        LOOM_STORAGE="clickhouse",
        LOOM_CH_HOST=a.host,
        LOOM_CH_PORT=str(a.port),
        LOOM_CH_USER=a.user,
        LOOM_CH_PASSWORD=a.password,
        LOOM_CH_SECURE="true" if a.secure else "false",
        LOOM_CH_DATABASE=a.database,
        LOOM_STORAGE_AUTHORITY=authority,
    )
    if steps.copy_clickhouse:
        env["LOOM_CH_ANALYST_HOST"] = ""
    if authority == "postgres":
        env["LOOM_PG_DSN"] = target.pg_dsn
    else:
        env.pop("LOOM_PG_DSN", None)
    # A process that reads the move's own target exits before the next starts: no label
    # is shared with a serving replica.
    env.setdefault("LOOM_INSTANCE_LABEL", "cli:deployment-move")
    return env


def _run(step: list[str], env: Mapping[str, str], what: str) -> None:
    print(f"→ {what}: loom {' '.join(step)}", flush=True)
    command = [sys.executable, "-P", "-m", "server.cli", *step]
    done = subprocess.run(command, env=dict(env), check=False)
    if done.returncode:
        raise MoveRefused(f"{what} failed (loom {' '.join(step)} exited {done.returncode})")


# ---- the stores' records -----------------------------------------------------------------


def _moves(client: Any, database: str) -> list[dict[str, Any]]:
    try:
        rows = client.query(
            f"SELECT move_id, role, source, target, from_shape, state, updated_at FROM "
            f"{move_ch.quoted(database)}.{MOVES_TABLE} FINAL ORDER BY started_at"
        ).named_results()
    except Exception as e:  # a store without the table or database holds no move
        if ch_errors.error_code(e) not in MISSING:
            raise
        return []
    return list(rows)


def _write_move(
    client: Any,
    database: str,
    *,
    move_id: str,
    role: str,
    source: Side,
    target: Side,
    state: str,
    started: datetime,
) -> None:
    client.insert(
        f"{database}.{MOVES_TABLE}",
        [
            [
                move_id,
                role,
                source.describe(),
                target.describe(),
                source.shape,
                target.shape,
                state,
                started,
                datetime.now(UTC),
                f"process:cli:{os.environ.get('USER', '')}",
            ]
        ],
        column_names=[
            "move_id",
            "role",
            "source",
            "target",
            "from_shape",
            "to_shape",
            "state",
            "started_at",
            "updated_at",
            "actor",
        ],
        settings={"async_insert": 0},
    )


def _target_content(client: Any, database: str) -> dict[str, int]:
    """Rows the target already holds in the content tables, before any migration. A read
    that fails ends the run: the copy replaces partitions and empties tables there."""
    rows = client.query(
        "SELECT name, total_rows FROM system.tables "
        "WHERE database = {db:String} AND name IN {names:Array(String)}",
        parameters={"db": database, "names": list(_CONTENT)},
    ).result_rows
    return {str(n): int(r or 0) for n, r in rows if r}


def _on_postgres(side: Side, work: Callable[[Any], Awaitable[Any]]) -> Any:
    """`work` run on a connection to the side's Postgres, where under the Postgres
    authority its processes beat."""

    async def go() -> Any:
        conn = await move_pg.connect(side.pg_dsn)
        try:
            return await work(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


# ---- the command -------------------------------------------------------------------------


def _cmd_move(args: argparse.Namespace) -> int:
    from server.settings import settings

    try:
        if settings.cell:
            raise MoveRefused("a cell of a cells deployment moves with `loom cell`, not alone")
        if args.abandon:
            if (
                args.to_clickhouse
                or args.to_postgres
                or args.allow_live
                or args.forget_deleted_orgs
                or args.release_source
            ):
                raise MoveRefused(
                    "--abandon goes without --to-clickhouse, --to-postgres, --allow-live, "
                    "--forget-deleted-orgs and --release-source: it forgets every move of this "
                    "deployment that stopped part way"
                )
            return _abandon(args.apply)
        if args.release_source:
            if (
                args.to_clickhouse
                or args.to_postgres
                or args.allow_live
                or args.forget_deleted_orgs
                or args.apply
            ):
                # A release writes its `deployment_moves` records at once: it has no target,
                # no plan and no switch.
                raise MoveRefused(
                    "--release-source goes without --to-clickhouse, --to-postgres, "
                    "--allow-live, --forget-deleted-orgs and --apply: it lets this "
                    "deployment's stores serve again at once"
                )
            return _release_source()
        return _move(args)
    except MoveRefused as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


def _release_source() -> int:
    from server.identity.store.deployment_moves import MOVE_COLUMNS

    source = source_side()
    client = move_ch.connect(source.clickhouse)
    database = source.clickhouse.database
    as_source = any(m["role"] == "source" for m in _moves(client, database))
    rows = (
        client.query(
            f"SELECT {', '.join(MOVE_COLUMNS)} FROM {move_ch.quoted(database)}.{MOVES_TABLE} FINAL "
            "WHERE role = 'source' AND state = 'moved'"
        ).result_rows
        if as_source
        else []
    )
    if not rows:
        print("✓ this deployment was not moved away; it serves as it is")
        return 0
    for r in rows:
        # The record keeps where it moved to and when; only its state changes.
        m = dict(zip(MOVE_COLUMNS, r, strict=True))
        m |= {
            "state": "released",
            "updated_at": datetime.now(UTC),
            "actor": f"process:cli:{os.environ.get('USER', '')}",
        }
        client.insert(
            f"{database}.{MOVES_TABLE}",
            [[m[c] for c in MOVE_COLUMNS]],
            column_names=list(MOVE_COLUMNS),
            settings={"async_insert": 0},
        )
        if not str(m["move_id"]).startswith(ABSORB_PREFIX):
            print(f"✓ released: this copy serves again (it moved to {m['target']})")
        elif not moved_away.orgs_held(str(m["from_shape"])):
            # Under the ClickHouse authority the absorb suspended them here: they serve only
            # under these settings (auth off, or the Postgres authority).
            basis = (
                ""
                if m["from_shape"] == moved_away.POSTGRES_SHAPE
                else ". Those orgs serve only under these settings (auth off, or the Postgres "
                "authority): servers run with auth on under the ClickHouse authority refuse "
                "them, suspended here"
            )
            print(
                "✓ released: this copy serves again, its orgs too, which the deployment on "
                f"{m['target']} took: that deployment must no longer serve them (one deployment "
                f"serves each org); if it does, stop this copy again{basis}"
            )
        else:
            print(
                "✓ released: this copy serves again, but not the orgs absorbed into the "
                f"deployment on {m['target']}, suspended here: delete them with org.delete to "
                "reuse these stores, or, once that deployment no longer serves them "
                "(org.update, then org.delete there), reactivate each with org.update. That "
                "holds with auth on, as these settings have it: servers run with auth off "
                "serve those orgs too"
            )
    return 0


def _abandon(apply: bool) -> int:
    """Forget the moves of this deployment that stopped part way (`_begun`): delete their
    rows on the source's ClickHouse, which refuse a run naming another target. Their
    targets keep what was copied, and a target's own row of the move, which a later run
    naming that target does not resume (`_resumed`). A move that keeps the ClickHouse may
    have written there the record it moves to (a switch's freeze, a Postgres move's next
    epoch), after which the target serves the deployment: its abandon is refused once the
    source's records disagree with its configuration (`_check_recorded`), and the move
    finishes with a run naming its target. A switch's marked copy is refused too
    (`_check_no_copy_mark`)."""
    from server.core.datetimes import iso_utc_ms

    source = source_side()
    client = move_ch.connect(source.clickhouse)
    database = source.clickhouse.database
    begun = _begun(source)
    if not begun:
        print("✓ no move of this deployment stopped part way: nothing to abandon")
        return 0
    if kept := [m for m in begun if m["role"] == "target"]:
        try:
            _check_recorded(source, _recorded_authority(client, database))
        except MoveRefused as e:
            raise MoveRefused(
                f"the move to {kept[-1]['target']} already wrote the record it moves to on "
                f"these stores ({e}): run it again naming that target, which finishes it"
            ) from None
        if not source.pg_dsn:
            _check_no_copy_mark(client, database)
    for m in begun:
        print(f"  the move {m['move_id']} to {m['target']}, last run {iso_utc_ms(m['updated_at'])}")
    if not apply:
        print("dry run: nothing was written; run again with --apply to abandon", file=sys.stderr)
        return 0
    forget_moves(client, database, [str(m["move_id"]) for m in begun])
    print(
        "✓ abandoned. What the move copied stays on its target, which nothing should serve: "
        "empty or drop it"
    )
    return 0


def forget_moves(client: Any, database: str, move_ids: list[str]) -> None:
    """Delete the rows of the moves `move_ids` in `database`.deployment_moves, waited for."""
    client.command(
        f"DELETE FROM {move_ch.quoted(database)}.{MOVES_TABLE} "
        "WHERE move_id IN {m:Array(String)}",
        parameters={"m": move_ids},
        settings={"lightweight_deletes_sync": 2},
    )


def _check_no_copy_mark(client: Any, database: str) -> None:
    """Refuse while a switch to Postgres marked a copy of this deployment's memory
    (`loom.authority_copy`, which `loom authority switch --abort` keeps): every erasure,
    redaction and purge here also updates that copy, and fails while its Postgres is gone.
    `loom authority migrate --abort` empties the copy and deletes the marker, as for an
    abandoned pre-copy (docs/architecture/authority-migration.md)."""
    try:
        marked = client.query(
            f"SELECT count() FROM {move_ch.quoted(database)}.authority_copy"
        ).result_rows
    except Exception as e:  # a store without the table holds no mark
        if ch_errors.error_code(e) not in MISSING:
            raise
        return
    if int(marked[0][0] or 0):
        raise MoveRefused(
            "a switch to Postgres marked a copy of this deployment's memory "
            "(loom.authority_copy), which every erasure, redaction and purge here updates "
            "too: once no switch will finish, run `loom authority switch --abort` if ClickHouse "
            "records `migrating`, then `loom authority migrate --abort` with LOOM_PG_DSN naming "
            "the copy's Postgres, which empties it and deletes the mark, then abandon the move; "
            "when that Postgres is gone, delete the marker's row by its copy_id"
        )


def _sides(args: argparse.Namespace) -> tuple[Side, Side, Steps]:
    """The source, the target and the steps between them, or the refusal of the move."""
    from server.settings import settings

    source = source_side()
    if source.shape == LITE and settings.jwt_secret_is_dev_default():
        # The children would migrate and record under another root than the one that
        # sealed Lite's saved credentials and signs its tokens.
        from server.identity.domain.deployment_versions import move_command

        upper = POSTGRES if target_dsn(args) else CLICKHOUSE
        move = move_command(LITE, upper, lite_flags(settings.chdb_path))
        raise MoveRefused(
            "Loom Lite keeps its settings and root secret in its data directory: move it "
            f"with {move}, which runs this command under them"
        )
    check_not_moved_away(source)
    target = target_side(args, source)
    check_unfinished(source, target)
    check_direction(source, target)
    check_version(source)
    check_no_absorb(source)
    steps = steps_for(source, target)
    if steps.switch_authority:
        check_directory_settled(source, forget_deleted=args.forget_deleted_orgs)
    elif args.forget_deleted_orgs:
        raise MoveRefused(
            f"{authority_switch.FORGET_DELETED} answers the switch to the Postgres authority, "
            "which this move does not run: it goes with a move from ClickHouse to Postgres "
            "(--to-postgres or LOOM_MOVE_PG_DSN)"
        )
    if args.allow_live and not steps.copy_clickhouse:
        raise MoveRefused(
            "--allow-live is a pre-copy pass of the ClickHouse tables, and this move keeps "
            "the ClickHouse: stop every process of the source and run it without --allow-live"
        )
    return source, target, steps


def _prepare_authority(target: Side, steps: Steps, args: argparse.Namespace) -> None:
    if steps.switch_authority:
        # Run as the mover runs: under the ClickHouse authority, naming the Postgres.
        env = _target_env(target, "clickhouse", steps)
        env["LOOM_PG_DSN"] = target.pg_dsn
        forget = [authority_switch.FORGET_DELETED] if args.forget_deleted_orgs else []
        switch = ["authority", "switch", "--apply", *forget]
        _run(switch, env, "switch the memory authority to Postgres")
    if target.shape == POSTGRES:
        env = _target_env(target, "postgres", steps)
        _run(["migrate"], env, "run the Postgres authority's first boot steps")


def _move(args: argparse.Namespace) -> int:
    source, target, steps = _sides(args)
    print(f"Move this deployment ({source.shape} → {target.shape})")
    print(f"  from: {source.describe()}")
    print(f"  to:   {target.describe()}")
    if not args.apply:
        _print_plan(source, target, steps, args)
        print("dry run: nothing was written; run again with --apply to move", file=sys.stderr)
        return 0
    started = datetime.now(UTC)
    tgt = move_ch.connect(target.clickhouse)
    if steps.copy_clickhouse and (landed := _unfenced(tgt, target, source)):
        # The target recorded the move and the source's fence did not follow (unreachable,
        # refused, or the process ended between the two): write it alone.
        _write_move(
            move_ch.connect(source.clickhouse),
            source.clickhouse.database,
            move_id=str(landed["move_id"]),
            role="source",
            source=source,
            target=target,
            state="moved",
            started=started,
        )
        print("✓ the move had landed here; the source's record is written now: it refuses to serve")
        _print_next(source, target, steps)
        return 0
    resumed = _resumed(tgt, target, source)
    resuming = resumed is not None
    taken = resuming and _check_resumed(tgt, source, target, steps)
    if not resuming:
        _check_unclaimed(tgt, target)
        _check_targets(tgt, target, steps)
    if not args.allow_live:
        _check_stopped(source)
    if steps.copy_clickhouse and source.clickhouse.kind == "server":
        # Before anything is written: a source whose SLI roll-up is ambiguous refuses.
        move_ch.telemetry_database(move_ch.connect(source.clickhouse), source.clickhouse.database)
    _prepare_targets(source, target, steps, resuming)
    if steps.copy_clickhouse:
        # The target's too, now migrated: before the first row is copied.
        move_ch.telemetry_database(tgt, target.clickhouse.database)
    move_id = resumed or _move_id(target, source)
    record = partial(_write_move, source=source, target=target, started=started, move_id=move_id)
    if steps.copy_clickhouse:
        # On the source, before the first row is copied: a run naming another target is
        # refused from then on (`check_unfinished`), and a resume needs this row
        # (`_resumed`). A move that keeps the ClickHouse has its target's row there.
        src = move_ch.connect(source.clickhouse)
        record(src, source.clickhouse.database, role="source", state="copying")
    record(tgt, target.clickhouse.database, role="target", state="copying")
    if steps.copy_clickhouse and not taken:
        _copy_clickhouse(source, target, move_id, args)
    if args.allow_live:
        print(
            "✓ pre-copy pass done. Stop every process of the source, then run this "
            "command again without --allow-live: it copies only what changed since."
        )
        return 0
    if steps.copy_postgres and not taken:
        _copy_postgres(tgt, source, target, args)
    _prepare_authority(target, steps, args)
    record(tgt, target.clickhouse.database, role="target", state="moved")
    if steps.copy_clickhouse:
        # The source's ClickHouse is the target's when only Postgres moved: the epoch
        # fences the source's Postgres there, and this record would refuse the target.
        record(
            move_ch.connect(source.clickhouse),
            source.clickhouse.database,
            role="source",
            state="moved",
        )
    _print_next(source, target, steps)
    return 0


def _check_targets(tgt: Any, target: Side, steps: Steps) -> None:
    """Refuse a target that holds another deployment, before anything is written."""
    if steps.copy_clickhouse:
        held = _target_content(tgt, target.clickhouse.database)
        if held:
            raise MoveRefused(
                f"the target ClickHouse holds another deployment ({held}): to bring two "
                "deployments together, absorb one into the other with `loom instance absorb`"
            )
    if target.pg_dsn and (steps.copy_postgres or steps.switch_authority):
        held = asyncio.run(move_pg.held_rows(target.pg_dsn, _PG_CONTENT))
        if held:
            raise MoveRefused(
                f"the target Postgres holds another deployment ({held}): give the move an "
                "empty database"
            )


def _check_stopped(source: Side) -> None:
    """No process of the source serves; Loom Lite's own lock refuses a running Lite."""
    if source.shape == LITE:
        return
    from server.core.instances import live_window_s

    window = live_window_s()
    client = move_ch.connect(source.clickhouse)
    rows = move_ch.live_processes(client, source.clickhouse.database, window)
    if source.pg_dsn:
        rows += _on_postgres(source, lambda conn: move_pg.live_processes(conn, window))
    live = [f"{h} ({lbl}, {commit})" for h, lbl, commit in rows]
    if live:
        raise MoveRefused(
            "the source still serves; stop every process first, or pass --allow-live "
            "for a pre-copy pass: " + ", ".join(live)
        )


def _prepare_targets(source: Side, target: Side, steps: Steps, resuming: bool) -> None:
    if steps.copy_clickhouse and not resuming:
        # Under the source's authority, so each table takes the partitions it has at the
        # source (a switch to Postgres keeps them, as on the deployment's own ClickHouse);
        # the copy rearranges a table the source laid out otherwise. A resumed move skips
        # it: the target then holds the source's authority record, which the Postgres
        # check of `loom migrate` reads before the copy brings Postgres's own.
        env = _target_env(target, _authority(source), steps)
        _run(["ch-setup"], env, "prepare the target ClickHouse")
        _run(["migrate"], env, "migrate the target ClickHouse")
    if target.pg_dsn and (steps.copy_postgres or steps.switch_authority):
        print("→ prepare the target Postgres: this build's migrations", flush=True)
        applied = move_pg.prepare(target.pg_dsn)
        print(f"  ✓ {len(applied)} migration(s) applied")


def _copy_clickhouse(source: Side, target: Side, move_id: str, args: argparse.Namespace) -> None:
    print(f"→ copy every ClickHouse table (move {move_id})", flush=True)
    if source.clickhouse.kind == "server" and not args.allow_live:
        # A Lite store's views are held still as the move opens it (`move_ch.hold_views`).
        src, db = move_ch.connect(source.clickhouse), source.clickhouse.database
        telemetry = move_ch.telemetry_database(src, db)
        beat = _on_postgres(source, move_pg.last_beat_ms) if source.pg_dsn else 0
        if behind := move_ch.settle_roll_ups(src, db, print, telemetry=telemetry, beat_ms=beat):
            print(
                f"  the source's roll-ups {', '.join(behind)} have not refreshed since its "
                "processes stopped: the target's own views fold what they lack"
            )
    options = move_ch.CopyOptions(
        move_id=move_id,
        run_id=uuid.uuid4().hex[:8],
        parallel=args.parallel,
        hashed=args.verify == "hash",
    )
    report = move_ch.copy_all(source.clickhouse, target.clickhouse, options)
    if sli := move_ch.copy_telemetry(source.clickhouse, target.clickhouse, options):
        report.tables += sli.tables
        report.failures += sli.failures
        report.seconds += sli.seconds
    print(
        f"  {len(report.tables)} tables, {report.rows:,} rows, "
        f"{move_ch.size_text(report.bytes)} in {report.seconds:.1f} s"
    )
    if report.failures:
        raise MoveRefused(
            f"{len(report.failures)} table(s) did not copy; run again to resume: "
            + "; ".join(report.failures[:5])
        )


def _copy_postgres(tgt: Any, source: Side, target: Side, args: argparse.Namespace) -> None:
    print("→ copy every Postgres table", flush=True)
    report = move_pg.copy_all(
        source.pg_dsn, target.pg_dsn, parallel=args.parallel, hashed=args.verify == "hash"
    )
    print(
        f"  {len(report.tables)} tables, {report.rows:,} rows, "
        f"{move_ch.size_text(report.bytes)} in {report.seconds:.1f} s, "
        f"{report.sequences} sequences"
    )
    _next_epoch(tgt, target)


def _next_epoch(tgt: Any, target: Side) -> None:
    """The copied authority record takes the next epoch, in ClickHouse first: a process
    pointed at the target ClickHouse and the source's Postgres refuses to start."""
    db = target.clickhouse.database
    newest = f"SELECT max(epoch) FROM {move_ch.quoted(db)}.storage_authority"
    ch_epoch = int(tgt.query(newest).result_rows[0][0] or 0)
    deployment, epoch = asyncio.run(move_pg.next_epoch_async(target.pg_dsn, ch_epoch))
    tgt.insert(
        f"{db}.storage_authority",
        [["postgres", epoch, deployment]],
        column_names=["authority", "epoch", "deployment_id"],
        settings={"async_insert": 0},
    )
    asyncio.run(move_pg.set_epoch_async(target.pg_dsn, epoch))
    print(f"  ✓ the deployment's authority record is at epoch {epoch} on the target")


def _epoch_taken(tgt: Any, source: Side, target: Side, held: dict[str, Any] | None) -> bool:
    """Whether a move stopped after `_next_epoch`: the target's ClickHouse and Postgres
    record the same deployment and epoch, and the source's Postgres another. The copy
    brings the source's record, so the two targets agree before the epoch moves too; a
    source that records none tells nothing, and the copy runs again."""
    recorded = _recorded_authority(tgt, target.clickhouse.database)
    if recorded is None:
        return False
    pair = (str(recorded["deployment_id"]), int(recorded["epoch"]))
    if held is None or (str(held["deployment_id"]), int(held["epoch"])) != pair:
        return False
    left = asyncio.run(_postgres_deployment(source.pg_dsn))
    return left is not None and (str(left["deployment_id"]), int(left["epoch"])) != pair


def _check_resumed(tgt: Any, source: Side, target: Side, steps: Steps) -> bool:
    """Before a resumed move writes anything: whether its target took it over
    (`_taken_over`), and nothing is copied into it again. A target that did not is copied
    into again only while no process serves from it (`_check_target_stopped`). A resume
    skips the check that the target holds no other deployment (`_check_targets`), which
    the record names by its address alone: a target Postgres that records another
    deployment is refused, and one that cannot be read names the abandon."""
    import asyncpg

    from server.core.errors import caller_text

    held = None
    if steps.copy_postgres:
        try:
            held = asyncio.run(_postgres_deployment(target.pg_dsn))
        except (OSError, asyncpg.PostgresError) as e:
            raise MoveRefused(
                f"the move's target Postgres cannot be read ({caller_text(e)}): bring it back, "
                f"or abandon the move with {_command(source, '--abandon --apply')}"
            ) from None
        ours = _recorded_authority(move_ch.connect(source.clickhouse), source.clickhouse.database)
        theirs = str(held["deployment_id"]) if held else ""
        mine = str(ours["deployment_id"]) if ours else ""
        if theirs and mine and theirs != mine:
            raise MoveRefused(
                f"the target Postgres records deployment {theirs}, and this deployment is "
                f"{mine}: the move copies over no other deployment's"
            )
    if _taken_over(tgt, source, target, steps, held):
        print("✓ the target took the move over: nothing is copied into it again", flush=True)
        return True
    _check_target_stopped(tgt, target, steps)
    return False


def _taken_over(
    tgt: Any, source: Side, target: Side, steps: Steps, held: dict[str, Any] | None
) -> bool:
    """Whether the target serves the deployment already: a Postgres copy's epoch is on it
    (`_epoch_taken`), or a switch of the target ClickHouse began (it records `migrating`
    or `postgres`). Servers named with the target may have written there since, and a
    copy would put the source's rows back over theirs, its authority record with them.
    `held` is what the target Postgres records."""
    if steps.copy_postgres:
        return _epoch_taken(tgt, source, target, held)
    if steps.copy_clickhouse and steps.switch_authority:
        recorded = _recorded_authority(tgt, target.clickhouse.database)
        return recorded is not None and recorded["authority"] != "clickhouse"
    return False


def _check_target_stopped(tgt: Any, target: Side, steps: Steps) -> None:
    """Before a resumed move copies into the target again: no process beats on what it
    copies into. The copy brings the source's authority record, so servers named with the
    target could start before the move ends, and the copy would replace what they wrote."""
    from server.core.instances import live_window_s

    window = live_window_s()
    rows = []
    if steps.copy_clickhouse:
        rows += move_ch.live_processes(tgt, target.clickhouse.database, window)
    if steps.copy_postgres:
        rows += _on_postgres(target, lambda conn: move_pg.live_processes(conn, window))
    if rows:
        live = ", ".join(f"{h} ({lbl}, {commit})" for h, lbl, commit in rows)
        raise MoveRefused(
            "processes serve from the target, which this move copies into again: stop them "
            f"first: {live}"
        )


def _authority(side: Side) -> str:
    return "postgres" if side.shape == POSTGRES else "clickhouse"


def _resumed(tgt: Any, target: Side, source: Side) -> str | None:
    """The move this run resumes: one the source's ClickHouse records as stopped part way
    to this target (`_begun`) whose target's row is `copying` there too. A move abandoned
    since left its target's row and no row on the source: it is not resumed."""
    ids = {str(m["move_id"]) for m in _begun(source) if m["target"] == target.describe()}
    for m in reversed(_moves(tgt, target.clickhouse.database)):
        if m["role"] == "target" and m["state"] == "copying" and str(m["move_id"]) in ids:
            return str(m["move_id"])
    return None


def _check_unclaimed(tgt: Any, target: Side) -> None:
    """Refuse a target ClickHouse that holds a move's row `copying` which this run does not
    resume: what an abandoned move copied, or another deployment's move under way. Its
    tables hold a copy that may have served, and a run would copy over it."""

    for m in _moves(tgt, target.clickhouse.database):
        moving = m["role"] == "target" and m["state"] == "copying"
        if moving and not str(m["move_id"]).startswith(ABSORB_PREFIX):
            raise MoveRefused(
                f"the target ClickHouse holds what the move {m['move_id']} from "
                f"{m['source']} copied, which did not finish: an abandoned move, or another "
                "deployment's under way. Give the move an empty database"
            )


def _unfenced(tgt: Any, target: Side, source: Side) -> dict[str, Any] | None:
    """A move of this source the target finished whose record on the source is still
    `copying` or missing: the source would still serve. The move is matched by its id on
    the source, or, with no row there, by its source's address. A source released since
    keeps its record, and serves."""
    on_source = _moves(move_ch.connect(source.clickhouse), source.clickhouse.database)
    copying = {m["move_id"] for m in on_source if m["role"] == "source" and m["state"] == "copying"}
    fenced = {m["move_id"] for m in on_source if m["role"] == "source"} - copying
    finished = [
        m
        for m in _moves(tgt, target.clickhouse.database)
        if m["role"] == "target"
        and m["state"] == "moved"
        and (m["move_id"] in copying or m["source"] == source.describe())
    ]
    return next((m for m in reversed(finished) if m["move_id"] not in fenced), None)


def _move_id(target: Side, source: Side) -> str:
    """The move a run cut off between the source's row and the target's began to this
    target (`_begun`), else a new one."""
    for m in reversed(_begun(source)):
        if m["target"] == target.describe():
            return str(m["move_id"])
    return uuid.uuid4().hex[:16]


def _print_plan(source: Side, target: Side, steps: Steps, args: argparse.Namespace) -> None:
    if target.shape == POSTGRES and not args.allow_live:
        print(
            "  For SQL views, ClickHouse must reach Postgres. If Loom uses a port published "
            "on localhost and ClickHouse runs in Docker, set LOOM_SQL_SURFACE_PG_HOST to "
            "the Postgres host:port on their shared network before --apply."
        )
    n = 1
    print("  steps:")
    if not args.allow_live:
        print(
            f"    {n}. check that no process of the source serves, and that its stores are at "
            "this build's version"
        )
        n += 1
    if steps.copy_clickhouse:
        print(f"    {n}. prepare the target ClickHouse: loom ch-setup and this build's migrations")
        n += 1
        try:
            src, db = move_ch.connect(source.clickhouse), source.clickhouse.database
            tables = move_ch.copied(move_ch.inventory(src, db))
            rows, size = _source_size(src, db, [t.name for t in tables])
            if telemetry := move_ch.telemetry_database(src, db):
                sli = move_ch.copied(move_ch.inventory(src, telemetry))
                more = _source_size(src, telemetry, [t.name for t in sli])
                tables, rows, size = [*tables, *sli], rows + more[0], size + more[1]
            held = f"{rows:,} rows, {move_ch.size_text(size)}"
            print(f"    {n}. copy {len(tables)} ClickHouse tables ({held})")
            for name, kind in move_ch.rebuild_copies(src, db).items():
                print(
                    f"       loom.{name}, a table rebuild's rollback copy, stays on the source"
                    if kind == move_ch.ROLLBACK
                    else f"       ✗ loom.{name}: a table rebuild runs on the source, or stopped "
                    "part way; --apply refuses until it is finished or cleared"
                )
        except MoveRefused as e:
            print(f"    {n}. ✗ copy every ClickHouse table: {e}; --apply refuses")
        except Exception as e:  # noqa: BLE001 — the plan still prints; --apply fails on it
            print(f"    {n}. copy every ClickHouse table (the source could not be read: {e})")
        n += 1
    if target.pg_dsn and (steps.copy_postgres or steps.switch_authority):
        print(f"    {n}. prepare the target Postgres: this build's migrations")
        n += 1
    if steps.copy_postgres and not args.allow_live:
        print(f"    {n}. copy every table of the Postgres schema loom, then fence the source's")
        n += 1
    if steps.switch_authority and not args.allow_live:
        print(
            f"    {n}. switch the memory authority to Postgres: copy the state Postgres "
            "holds from ClickHouse (loom authority switch)"
        )
        n += 1
    if target.shape == POSTGRES and not args.allow_live:
        print(f"    {n}. run the Postgres authority's first boot steps (loom migrate)")
        n += 1
    if args.allow_live:
        print(f"    {n}. stop: a pre-copy pass, which the run without --allow-live completes")
    else:
        print(f"    {n}. record the move" + _source_fate(steps))


def _source_size(client: Any, database: str, tables: list[str]) -> tuple[int, int]:
    row = client.query(
        "SELECT sum(rows), sum(bytes_on_disk) FROM system.parts "
        "WHERE database = {db:String} AND table IN {tables:Array(String)} AND active",
        parameters={"db": database, "tables": tables},
    ).result_rows[0]
    return int(row[0] or 0), int(row[1] or 0)


def _source_fate(steps: Steps) -> str:
    if steps.copy_clickhouse:
        return "; the source refuses to serve its copy from then on"
    if steps.copy_postgres:
        return "; the source's Postgres is fenced by the authority epoch"
    return ""


def _print_next(source: Side, target: Side, steps: Steps) -> None:
    from server.settings import settings

    assert target.address is not None
    a = target.address
    if steps.copy_clickhouse or steps.copy_postgres:
        print("\n✓ moved. Start Loom on the target with these settings in place of the source's:")
    else:
        print("\n✓ switched. Start Loom again with these settings added:")
    print(f"  LOOM_CH_HOST={a.host}")
    print(f"  LOOM_CH_PORT={a.port}")
    print(f"  LOOM_CH_USER={a.user}")
    print("  LOOM_CH_PASSWORD=<the target's password>")
    print(f"  LOOM_CH_SECURE={'true' if a.secure else 'false'}")
    if a.database != "loom":
        print(f"  LOOM_CH_DATABASE={a.database}")
    if steps.copy_clickhouse and settings.ch_analyst_host:
        print("  LOOM_CH_ANALYST_HOST=<empty, or a second compute on the target's storage>")
    if target.shape == POSTGRES:
        print("  LOOM_STORAGE_AUTHORITY=postgres")
        print(f"  LOOM_PG_DSN={_masked_dsn(target.pg_dsn)}")
        if host := settings.sql_surface_pg_host:
            # An operator may have pasted a URL containing credentials.
            if not re.fullmatch(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?", host):
                host = "<the Postgres host:port reachable from ClickHouse>"
            print(f"  LOOM_SQL_SURFACE_PG_HOST={host}")
        print(
            "  LOOM_PG_DURABILITY=local, unless the target Postgres runs a synchronous "
            "standby (the default, synchronous, refuses to start without one)"
        )
    print(f"  LOOM_EMBEDDING_MODEL={settings.embedding_model}")
    if source.shape == LITE:
        print(
            f"  LOOM_JWT_SECRET=<the root secret in {settings.chdb_path}/loom.key, unless "
            "LOOM_JWT_SECRET was set for Lite>"
        )
    else:
        print("  LOOM_JWT_SECRET=<the same root secret as the source>")
    # A stored credential opens only under the sealing root it was sealed under.
    if settings.sealing_kms_key and not settings.sealing_secret:
        print("  LOOM_SEALING_KMS_KEY=<the same as the source's>")
        print("  LOOM_SEALING_KMS_COMMAND=<the same as the source's>")
    elif (
        source.shape == LITE
        and settings.sealing_secret
        and settings.sealing_secret == settings.jwt_secret
    ):
        # Lite with auth off and no sealing root seals under its root secret.
        print(
            "  LOOM_SEALING_SECRET=<the same value as LOOM_JWT_SECRET, which sealed Lite's "
            "saved credentials; to turn auth on, keep it, give LOOM_JWT_SECRET a new value, "
            "and run `loom signing-key record-root && loom deployment publish --yes` with it>"
        )
    elif settings.sealing_secret:
        print("  LOOM_SEALING_SECRET=<the same sealing root as the source>")
    if settings.sealing_secret_previous:
        # A value sealed before the source's reseal finished opens only under it.
        print("  LOOM_SEALING_SECRET_PREVIOUS=<the same as the source's>")
    if steps.copy_clickhouse:
        release = (
            moved_away.lite_release(settings.chdb_path)
            if source.shape == LITE
            else moved_away.RELEASE
        )
        print(
            f"The source keeps its copy, and refuses to serve it from now on: {release} "
            "lets it serve again."
        )
    elif steps.copy_postgres:
        print("The source's Postgres keeps its copy; a process pointed at it refuses to start.")
    else:
        print(
            "A process without LOOM_STORAGE_AUTHORITY=postgres refuses to start: the "
            "deployment's ClickHouse records the Postgres authority."
        )
