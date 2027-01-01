"""`loom instance absorb`: bring every row another deployment's orgs hold into this
deployment, their history, conversations, tasks, runs and audit trail included
(docs/operations/consolidation.md#absorb-a-whole-installation).

Run on this deployment, with its settings. The source is another deployment of this
one's type and version (`server.identity.domain.deployment_versions`): its ClickHouse
(`--from-clickhouse`), and under the Postgres memory authority its Postgres too
(`--from-postgres`). Its orgs are new here. A dry run reports what the orgs hold and
what stays behind. `--apply --live` copies while the source still serves, holding back
accounts, grants and sign-in links, and under the Postgres authority Postgres and the
originals' rows; run it as often as wanted. The last run, `--apply` with every process
of the source stopped, copies what changed since, lands those, and fences the source,
which then refuses to start, under the ClickHouse authority with the orgs it gave
suspended in its directory; a source that keeps other orgs serves them and, with auth
on, refuses the absorbed ones. One deployment serves each org: where the source holds
those orgs back (with auth on), `loom deployment move --release-source` undoes the fence
to reuse the source, whose absorbed orgs are then deleted there, or once this deployment
no longer serves them, which are then reactivated there; under the Postgres authority or
with auth off, where nothing holds them back, only once this deployment is gone.
`--abandon <id> --apply` undoes an absorb begun here that has not landed: it deletes what
its passes copied here, then its record and its claim (`abandon`).

`absorb` and `abandon` are the engines, which the `instance_transfers` worker runs too,
for an `instance.absorb` a platform admin queues from the dashboard or an SDK.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.cli import absorb_objects, consolidate_people
from server.cli._apply import add_apply_flags
from server.cli.instance_wait import add_erasure_wait
from server.core import absorbs_here
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.listed_names import quoted_name, quoted_names
from server.core.lite_command import lite_flags
from server.erasure.domain.ledger_sql import LIVE_SESSION_ROWS
from server.identity.domain import deployment_versions as rules
from server.identity.domain.deployment_shapes import CLICKHOUSE, POSTGRES, postgres_mismatch

PASSWORD_ENV = "LOOM_ABSORB_CH_PASSWORD"
PG_PASSWORD_ENV = "LOOM_ABSORB_PG_PASSWORD"
# The cache kinds an absorb raises under the Postgres authority, beside the grant cache's.
ANNOUNCED = ("blacklist", "config", "namespaces", "revocation")
ACTOR = "process:cli:instance"


class AbsorbRefused(Exception):
    """What the operator must change first: the command prints it, a transfer fails with it."""


class _Taken(AbsorbRefused):
    """The refusal of a source, or of orgs, another deployment took: what happened (`fact`),
    when the source's row of it was written (`at`), the orgs it took (`orgs`, None for
    every org of the source) and what to do, which `_taken_elsewhere` replaces where this
    deployment serves any of those orgs as well."""

    def __init__(
        self,
        fact: str,
        advice: str,
        sep: str = ". ",
        orgs: list[str] | None = None,
        *,
        at: Any,
        rename: tuple[str, str] | None = None,
    ) -> None:
        if rename:
            old, new = rename
            fact = f"{fact}. That pass brought {old} as {new}"
        super().__init__(f"{fact}{sep}{advice}")
        self.fact = fact
        self.advice = advice
        self.at = at
        self.orgs = orgs
        self.rename = rename

    def recovery(self, selected: Sequence[str]) -> str:
        """A whole-source fence can name only the last of several renames."""
        if not self.rename:
            return str(self)
        old, new = self.rename
        if set(selected) == {old}:
            return f"{self}. To bring {old} from that deployment, select `--org {new}`"
        return f"{self}. Check the destination name of each selected org in its own absorb record"


Say = Callable[[str], None]


@dataclass(frozen=True)
class Request:
    """One absorb run, from the command line or a queued transfer."""

    clickhouse: str  # the source's ClickHouse URL; a password in it wins over the one below
    clickhouse_password: str = ""
    postgres: str | None = None  # the source's Postgres DSN, under the Postgres authority
    postgres_password: str | None = None
    orgs: tuple[str, ...] = ()  # empty: every org the source holds
    source_root: str | None = None  # the source's sealing root: what it sealed is sealed again
    live: bool = False
    dry_run: bool = True
    actor: str = ACTOR
    as_org: str | None = None
    wait_for_erasures: int = 0
    person_addresses_file: Path | None = field(default=None, repr=False)


@dataclass
class Outcome:
    orgs: list[str]
    rows: int = 0
    landed: bool = False  # the last run ran: the orgs are served here, the source fenced
    owed: dict[str, int] = field(default_factory=dict)  # what the source's queues still hold


def add_absorb_parser(isub: Any) -> None:
    p = isub.add_parser(
        "absorb",
        help="Bring every row of another deployment's orgs here, history included: copy "
        "while it serves (--live), then a last pass with it stopped lands its accounts "
        "and fences it.",
    )
    p.add_argument(
        "--from-clickhouse",
        metavar="URL",
        default=None,
        help=f"The source's ClickHouse, https://user@host:8443[/database]; its password from "
        f"the URL or {PASSWORD_ENV}",
    )
    p.add_argument(
        "--from-postgres",
        metavar="DSN",
        default=None,
        help=f"The source's Postgres, when it runs the Postgres memory authority (as this "
        f"deployment must); its password from the DSN or {PG_PASSWORD_ENV}",
    )
    p.add_argument(
        "--org",
        dest="orgs",
        action="append",
        default=[],
        help="An org of the source to bring (repeat; default: every org it holds)",
    )
    p.add_argument(
        "--as-org",
        metavar="NAME",
        help="Land a single --org under a new name, history included (ClickHouse only)",
    )
    add_erasure_wait(p, requires="With ClickHouse alone. ")
    p.add_argument(
        "--person-addresses-file",
        type=Path,
        metavar="PATH",
        help="With --as-org, a local file of historical source email addresses, one per "
        "line, to translate matching stored identifiers without creating accounts or grants",
    )
    p.add_argument(
        "--source-secret-file",
        type=Path,
        default=None,
        help="A file holding the source's sealing root (its LOOM_SEALING_SECRET, or the root "
        "its key manager unwraps): the credentials it sealed are sealed again here; without it "
        "they stay behind",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="Copy while the source serves, holding back its accounts, bots, grants and sign-in "
        "links; a later run without --live, with the source stopped, finishes",
    )
    p.add_argument(
        "--abandon",
        metavar="ID",
        default=None,
        help="Abandon the absorb begun here and not landed with this id (`loom deployment "
        "status` lists each): delete what its passes copied here, and free its orgs' names; "
        "takes no other option but --apply",
    )
    add_apply_flags(p, writes="copy, or delete with --abandon")
    p.set_defaults(func=_cli)


# One absorb pass or abandon runs at a time in a deployment, from the CLI or any replica's
# worker: two passes of one absorb beside each other can land a unit twice, and an abandon
# beside a pass deletes what the pass copies and records.
ABSORB_LEASE = "instance.absorb"
_LEASE_S = 60  # not a setting: renewed while a pass or abandon runs
# The loop and ClickHouse client of the run holding `ABSORB_LEASE`, for the thread of a
# pass it runs: the pass's step under its orgs' leases runs on them (`_drop_started`).
_RUNNER: contextvars.ContextVar[tuple[asyncio.AbstractEventLoop, Any] | None] = (
    contextvars.ContextVar("absorb_runner", default=None)
)


@contextlib.asynccontextmanager
async def alone(ch: Any = None) -> AsyncIterator[None]:
    """Hold `ABSORB_LEASE` for the block, renewed; refused while another pass or abandon
    holds it. Once the lease is lost the block is cancelled (`leases.cluster_lease`). The
    block's loop and `ch` are recorded (`_RUNNER`) for the thread of a pass it runs, which
    takes the block's context (`shielded.in_thread`)."""
    from server.core import leases

    try:
        async with leases.cluster_lease(ABSORB_LEASE, ttl_s=_LEASE_S, ch=ch):
            runner = _RUNNER.set((asyncio.get_running_loop(), ch))
            try:
                yield
            finally:
                _RUNNER.reset(runner)
    except leases.LeaseBusy:
        raise AbsorbRefused(
            "another absorb pass or abandon runs in this deployment: run this once it ends"
        ) from None


def _run_alone[T](work: Callable[[Callable[[], bool]], T], *, why: str) -> T:
    """`work(stop)` as a worker runs a pass or an abandon: in a thread, holding
    `ABSORB_LEASE` on this deployment's stores, then, once it ended, done or failed, still
    holding it, `give_rows_back`. However the wait ends, `stop` turns true and the thread is
    waited for, so the lease is not let go while it still copies. A lease store that does
    not answer refuses the run, and a lease lost ends it, each to be run again, as a worker
    runs the transfer again."""
    from server.cli._ch import run_control_connected, writes
    from server.core import leases
    from server.core.shielded import in_thread, stopped_at_exit

    async def go(ch: Any) -> T:
        async with alone(ch):
            stop = threading.Event()
            step = asyncio.ensure_future(in_thread(work, stop.is_set))
            async with stopped_at_exit(step, stop):
                await asyncio.wait({step})
            # A failed pass may have deleted an org's directory row too. A lost lease
            # cancels the wait above, so this runs only while the lease is held.
            try:
                return step.result()
            finally:
                await give_rows_back(print)

    try:
        return run_control_connected(go, org_free=writes(why))
    except leases.LeaseUnavailable as e:
        raise AbsorbRefused(
            f"the lease that runs one absorb pass or abandon at a time cannot be taken: {e}"
        ) from None
    except leases.LeaseLost:
        raise AbsorbRefused(
            "the run lost the lease that runs one absorb pass or abandon at a time: run it "
            "again, which goes on from where it ended"
        ) from None


def _cli(args: argparse.Namespace) -> int:
    try:
        return run_absorb(args)
    except AbsorbRefused as e:
        raise SystemExit(f"loom instance absorb: {e}") from None


def run_absorb(args: argparse.Namespace) -> int:
    if args.abandon is not None:
        given = [
            flag
            for flag, value in (
                ("--from-clickhouse", args.from_clickhouse),
                ("--from-postgres", args.from_postgres),
                ("--org", args.orgs),
                ("--as-org", args.as_org),
                ("--wait-for-erasures", args.wait_for_erasures),
                ("--person-addresses-file", args.person_addresses_file),
                ("--source-secret-file", args.source_secret_file),
                ("--live", args.live),
            )
            if value
        ]
        if given:
            raise AbsorbRefused(
                f"--abandon names an absorb begun here alone: drop {', '.join(given)}"
            )
        if args.dry_run:
            abandon(args.abandon, dry_run=True)
        else:
            # Before the lease: Lite and a cell are told what to run instead.
            _refuse_lite_or_cell(postgres=False)
            _run_alone(
                lambda _stop: abandon(args.abandon, dry_run=False),
                why="deletes what an absorb copied here",
            )
        return 0
    if args.from_clickhouse is None:
        raise AbsorbRefused("name the source with --from-clickhouse, or an absorb with --abandon")
    if args.wait_for_erasures and args.from_postgres:
        raise AbsorbRefused("--wait-for-erasures requires ClickHouse alone")
    if args.person_addresses_file and not args.as_org:
        raise AbsorbRefused("--person-addresses-file requires --as-org")
    request = Request(
        clickhouse=args.from_clickhouse,
        clickhouse_password=os.environ.get(PASSWORD_ENV, ""),
        postgres=args.from_postgres,
        postgres_password=os.environ.get(PG_PASSWORD_ENV) or None,
        orgs=tuple(args.orgs),
        as_org=args.as_org,
        wait_for_erasures=args.wait_for_erasures,
        person_addresses_file=args.person_addresses_file,
        source_root=_root(args.source_secret_file),
        live=args.live,
        dry_run=args.dry_run,
    )
    if not request.dry_run:
        # Before the lease: Lite and a cell are told what to run instead.
        _refuse_this_deployment(request)
        if not request.live:
            _refuse_before_rollout()
    # A rename checks both stores' person keys even on a dry run.
    if request.source_root is not None and (request.as_org or not request.dry_run):
        _refuse_unsealable()
    if request.dry_run:
        out = absorb(request)
    else:
        out = _run_alone(
            lambda stop: absorb(request, stop=stop), why="copies another deployment's orgs here"
        )
    if out.landed:
        _announce(out.orgs)
    return 0


def _refuse_before_rollout() -> None:
    """Refuse a last pass while a live replica of this deployment runs a build before
    `ABSORB_MIGRATION`, or no heartbeat is read, as `instance.absorb` answers 503 and its
    worker holds a transfer (`absorb_ready`). The last pass lands the orgs' bots with their
    flags, and a build before the flags mints a bot's token without those that narrow it,
    which every replica then serves at the bot's whole roles. A pass with `--live` or
    `--dry-run` lands no bot."""
    from server.auth import machines
    from server.cli._ch import reads, run_control_connected
    from server.identity.app.instance_transfers import ABSORB_MIGRATION

    # Read without enrolling this process, which enrolls once: the announce after a
    # landing does.
    ready = run_control_connected(
        lambda ch: machines.fleet_at(ch, ABSORB_MIGRATION),
        org_free=reads("reads the replicas' schema versions"),
    )
    if not ready:
        raise AbsorbRefused(
            f"a live replica of this deployment runs a build before migration "
            f"{ABSORB_MIGRATION}, or no replica's heartbeat was read: the last pass lands the "
            "orgs' bots with their flags, which a build before the flags leaves out of a bot's "
            "tokens. Finish the rollout, with a server of this build serving, and run it again"
        )


def _refuse_unsealable() -> None:
    """Refuse before a row is copied when this process cannot seal what the source sealed:
    no sealing root here, one readiness refuses, or one the key manager does not unwrap,
    which a server's boot unwraps and a command unwraps here."""
    from server.auth import sealing
    from server.core.secrets_at_rest import NoSealingRoot, SealingUnavailable, require_sealable

    if refusal := sealing.configuration_refusal():
        raise AbsorbRefused(refusal)
    asyncio.run(sealing.unwrap_once())
    try:
        require_sealable()
    except (NoSealingRoot, SealingUnavailable) as e:
        raise AbsorbRefused(str(e)) from None


def source_orgs(request: Request) -> list[str]:
    """The orgs the request names, else every org its source holds, read once the source
    passed the checks each pass runs first: a source of another version may hold none of
    the tables they are read from. A source moved away is refused by the pass, which names
    what its absorb left here."""
    if request.orgs:
        return sorted(set(request.orgs))
    checked = _checked(request, print)
    try:
        return checked.held_there
    finally:
        checked.close()


def _held_there(src: Any, database: str, side: _PgSide | None) -> list[str]:
    """Every org the source holds: under the Postgres authority those of its Postgres
    namespaces, the authority, which its ClickHouse only mirrors, a delivery behind."""
    from server.cli import consolidate_ch as cc

    return side.orgs() if side is not None else cc.source_orgs(src, database)


def _address(request: Request) -> Any:
    from server.cli import move_ch

    try:
        return move_ch.parse_clickhouse_url(request.clickhouse, request.clickhouse_password)
    except move_ch.MoveRefused as e:
        raise AbsorbRefused(str(e)) from None


@dataclass(frozen=True)
class _Checked:
    """A source that passed the checks each pass runs first, or one moved away or taken
    whole (`moved_away`), and the orgs it holds."""

    there: tuple[Any, Any]  # the source's client and endpoint
    here: tuple[Any, Any]  # this deployment's
    pg_side: _PgSide | None  # under the Postgres authority
    deployment_id: str
    held_there: list[str]
    telemetry: _Telemetry
    # A source moved away or taken whole: its refusal, which a pass raises once it knows
    # its absorb's key (`_taken_elsewhere`).
    moved_away: _Taken | None = None
    people: consolidate_people.People = field(
        default_factory=consolidate_people.People, repr=False, compare=False
    )

    def close(self) -> None:
        from server.cli import move_ch

        move_ch.close_quietly(self.there[0], self.here[0])


def _checked(request: Request, say: Say) -> _Checked:
    """Refuse a source this deployment takes no orgs from: its own stores, a source of
    another authority or version, or one a table rebuild left part way. A source moved
    away or taken whole is held for the pass (`_Checked.moved_away`) before the checks it
    fails for that reason."""
    from server.cli import move_ch
    from server.settings import settings

    here_pg = _refuse_this_deployment(request)
    address = _address(request)
    source = move_ch.server_endpoint(address)
    target = move_ch.server_endpoint(_here(settings))
    if (address.host, address.port, address.database) == (
        settings.ch_host,
        int(settings.ch_port),
        settings.ch_database,
    ):
        raise AbsorbRefused("the source is this deployment's own ClickHouse")
    src = move_ch.connect(source)
    try:
        dst = move_ch.connect(target)
    except BaseException:
        move_ch.close_quietly(src)
        raise
    try:
        return _check_on(request, say, here_pg, (src, source), (dst, target))
    except BaseException:
        move_ch.close_quietly(src, dst)
        raise


def _check_on(
    request: Request, say: Say, here_pg: bool, there: tuple[Any, Any], here: tuple[Any, Any]
) -> _Checked:
    """`_checked`'s checks on the clients it opened."""
    from server.cli import move_ch
    from server.settings import settings

    (src, source), (dst, target) = there, here
    side = _PgSide(request.postgres, request.postgres_password, settings.pg_dsn, say)
    pg_side = side if here_pg else None
    _check_here_version(dst, target.database, pg_side)
    authority, deployment_id = _source_deployment(src, source.database)
    try:
        _refuse_moved_away(src, source.database, dst, target.database)
    except _Taken as e:
        # Stores a move or an absorb left behind stay at the build and type they were left
        # at, and their fence refuses the server start the checks below would ask for. A
        # Postgres a move left behind may be gone: the refusal then stands with its own
        # advice, since no absorb's key can be read to say more.
        try:
            held = _held_there(src, source.database, pg_side)
        except AbsorbRefused:
            raise e from None
        unread = _Telemetry(None, None)
        return _Checked(
            (src, source), (dst, target), pg_side, deployment_id, held, unread, moved_away=e
        )
    _source_checks(authority, here_pg)
    if pg_side is not None:
        _refuse_other_postgres(src, source.database, pg_side)
    try:
        move_ch.refuse_rebuilding(src, source.database)
    except move_ch.MoveRefused as e:
        raise AbsorbRefused(str(e)) from None
    _check_source_version(src, source.database, pg_side)
    _check_mode_steps(pg_side)
    telemetry = _check_roll_ups(src, source.database, dst, target.database)
    held_there = _held_there(src, source.database, pg_side)
    return _Checked((src, source), (dst, target), pg_side, deployment_id, held_there, telemetry)


@dataclass(frozen=True)
class _Telemetry:
    """The databases of the SLI roll-ups the schemas feed (`move_ch.telemetry_database`):
    the source's, and this deployment's, which holds one wherever the source does
    (`_check_roll_ups` refuses the rest)."""

    there: str | None
    here: str | None

    def pair(self) -> tuple[str, str] | None:
        """The source's roll-up database and this deployment's, which an absorb copies the
        orgs' minutes between; None where the source holds no roll-up."""
        if self.there is None:
            return None
        assert self.here is not None  # `_check_roll_ups` refuses a source roll-up with none here
        return self.there, self.here


def _check_roll_ups(src: Any, source_db: str, dst: Any, target_db: str) -> _Telemetry:
    """Refuse a source whose SLI roll-up this deployment has nowhere to take, or either
    side where more than one database's roll-up folds the schema's ledger."""
    from server.cli import move_ch

    try:
        theirs = move_ch.telemetry_database(src, source_db)
        ours = move_ch.telemetry_database(dst, target_db)
    except move_ch.MoveRefused as e:
        raise AbsorbRefused(str(e)) from None
    if theirs is not None and ours is None:
        raise AbsorbRefused(
            f"this deployment holds no SLI roll-up beside {target_db}: run this build's "
            "migrations here"
        )
    return _Telemetry(theirs, ours)


def absorb(request: Request, say: Say = print, stop: Callable[[], bool] = lambda: False) -> Outcome:
    """Run one absorb pass, a plan alone with `dry_run`; each line it reports goes to `say`.
    `stop` is asked between partitions: true ends the pass where it is, to resume later.
    The caller announces the orgs to this deployment's processes once they `landed`."""
    checked = _checked(request, say)
    try:
        return _absorb_checked(checked, request, say, stop)
    finally:
        checked.close()


def _absorb_checked(
    checked: _Checked, request: Request, say: Say, stop: Callable[[], bool]
) -> Outcome:
    """`absorb`'s pass on the clients `_checked` opened."""
    from server.cli import consolidate_ch as cc

    (src, source), (dst, target) = checked.there, checked.here
    pg_side, held_there = checked.pg_side, checked.held_there
    whole = _orgs_of_whole(checked) if not (request.orgs or held_there) else []
    named = whole or _absorbed_orgs(request, held_there, source)
    absorb_id = _pass_key(checked, named, request.as_org)
    if request.as_org:
        say(f"  {named[0]} lands here as {request.as_org}, history included")
        say("  Pending owner claims expire. Reissue them with org.update on the destination.")
    if cc.abandon_begun(dst, target.database, absorb_id):
        raise AbsorbRefused(
            f"an abandon of the absorb {absorb_id} began here and did not end: finish it with "
            f"`loom instance absorb --abandon {absorb_id}`, then absorb again"
        )
    try:
        if checked.moved_away is not None:
            raise checked.moved_away
        _refuse_absorbed_elsewhere(checked, named)
    except _Taken as e:
        raise _taken_elsewhere(checked, absorb_id, e, selected=named) from None
    done = cc.recorded(dst, target.database, absorb_id)
    if not done:
        _refuse_unheld(request.orgs, checked, absorb_id)
    fence = _Fence(
        (src, source.database),
        (dst, target.database),
        held_there,
        directory=pg_side is None,
        say=say,
    )
    landed = _move_row(dst, target.database, absorb_id, "target")
    if landed and landed["state"] == "moved":
        return _already_landed(request, named, cc.recorded_orgs(done), landed, fence, say)
    # Before the pass deletes or waits for anything; a landed absorb deletes nothing here.
    _refuse_default_org(checked, [request.as_org] if request.as_org else named, absorb_id)
    # An org named that the source let go since an earlier pass keeps the record's key and
    # leaves the pass, which deletes what was copied of it here (`_Landing._track_orgs`).
    orgs = [o for o in named if o in held_there]
    if request.as_org and not orgs:
        _refuse_unheld(named, checked, absorb_id)
    if not orgs:
        return _drop_left(request, checked, named, absorb_id, done, fence, say)
    if not done:
        if request.as_org or set(orgs) != set(held_there):
            _refuse_beside_whole(checked)
        if request.as_org:
            # Mapped records have already been checked on their source names.
            # Their target may itself be another org on this source.
            _refuse_beside_named(checked, orgs, own=absorb_id, originals_only=True)
        else:
            _refuse_beside_named(checked, orgs, own=absorb_id)
    copied = _committed(checked, absorb_id)
    _check_pass(request, copied)
    erasures = (
        _wait_for_erasures(src, source.database, orgs, request.wait_for_erasures, stop)
        if pg_side is None
        else frozenset()
    )
    owed = _preflight(request, checked, orgs, done, copied, say, own=absorb_id)
    copy = _Landing(
        checked,
        [request.as_org] if request.as_org else orgs,
        absorb_id,
        landed,
        fence,
        source_org=orgs[0] if request.as_org else "",
        erasures=erasures,
    )
    left = copy.orgs_left(done, copied)
    if request.dry_run:
        if left:
            say(
                f"  {', '.join(left)} left the source since an earlier pass: the run deletes "
                "what was copied of them here"
            )
        return Outcome(copy.orgs, owed=owed)
    if owed and not request.live:
        from server.cli.consolidate_pg import owed_text

        raise AbsorbRefused(owed_text(owed))
    return copy.run(request, done, owed, say, stop, committed=copied)


def _already_landed(
    request: Request,
    named: list[str],
    brought: list[str],
    landed: dict[str, Any],
    fence: _Fence,
    say: Say,
) -> Outcome:
    """Finish an interrupted fence without copying back the source's suspension."""
    destinations = [request.as_org] if request.as_org else named
    held = [request.as_org] if request.as_org else [o for o in named if o in fence.held_there]
    _refuse_taken_on(brought, held, postgres=not fence.directory)
    absorbed = [o for o in destinations if o in brought]
    say(f"✓ {', '.join(absorbed)} were absorbed here already")
    if request.dry_run:
        return Outcome(absorbed)
    fence.write(landed, named if request.as_org else absorbed)
    return Outcome(absorbed, landed=True)


def _orgs_of_whole(checked: _Checked) -> list[str]:
    """The orgs the absorb of every org the source held claims here, for a run of every org
    once the source holds none: the run resumes that absorb, which then fences the source it
    landed from, or deletes what it copied. Empty when none was begun here."""
    from server.cli import consolidate_ch as cc

    dst, target = checked.here
    prefix = _key_prefix(checked.deployment_id)
    return cc.begun_absorbs(dst, target.database, prefix).get(f"{prefix}*", [])


def _drop_left(
    request: Request,
    checked: _Checked,
    named: list[str],
    absorb_id: str,
    done: dict[Any, Any],
    fence: _Fence,
    say: Say,
) -> Outcome:
    """A pass of an absorb that did not land, none of whose orgs the source holds now: it
    copies nothing and deletes what earlier passes copied of them here
    (`_Landing._track_orgs`), and its outcome names the orgs whose copies it deletes.
    Refused when nothing of them is left here, and once the Postgres copy committed, when
    any change of the orgs refuses."""
    committed = _committed(checked, absorb_id)
    copy = _Landing(checked, [], absorb_id, None, fence)
    left = copy.orgs_left(done, committed) if done else []
    if not left:
        raise AbsorbRefused(
            f"{checked.there[1].describe} holds none of {', '.join(named)} now"
            + _abandon_hint(checked, absorb_id)
        )
    if request.dry_run:
        say(
            f"  {', '.join(left)} left the source since an earlier pass: the run deletes what "
            "was copied of them here and copies nothing"
        )
    else:
        copy._track_orgs(done, committed, say)
    return Outcome(left)


def abandon(absorb_id: str, *, dry_run: bool = True, say: Say = print) -> Outcome:
    """Abandon the absorb `absorb_id` begun here and not landed (`deployment.status` lists
    each): mark it abandoned, which every pass of it then refuses, delete its units, then
    what its passes copied here, as a pass deletes what it copied of an org the source let
    go (`_Landing._track_orgs`), then its record and mark and, last, its claim, which frees
    its orgs' names here; its callers then give the configured ones their directory row
    back (`give_rows_back`). Only the orgs its record names were copied: an org its claim
    alone names was refused, or not yet checked, and rows of it here are another's.
    It reads this deployment's stores alone, so a source that is gone keeps no claim here.
    Refused once the absorb landed, and once its Postgres copy committed, from when its
    orgs are served here. Its callers hold `ABSORB_LEASE` while it deletes, so no pass runs
    beside it; a dry run reports what it deletes, and an abandon stopped part way runs
    again."""
    from server.cli import move_ch
    from server.settings import settings

    here_pg = _refuse_lite_or_cell(postgres=False)
    target = move_ch.server_endpoint(_here(settings))
    dst = move_ch.connect(target)
    try:
        return _abandon_on(dst, target.database, here_pg, absorb_id, dry_run=dry_run, say=say)
    finally:
        move_ch.close_quietly(dst)


def _abandon_on(
    dst: Any, database: str, here_pg: bool, absorb_id: str, *, dry_run: bool, say: Say
) -> Outcome:
    """`abandon` on this deployment's ClickHouse client `dst`."""
    from server.cli import consolidate_ch as cc
    from server.cli import move_ch
    from server.core import object_store as objects
    from server.settings import settings

    absorb = next((a for a in absorbs_here.unlanded_in(dst, database) if a.key == absorb_id), None)
    if absorb is None:
        if _landed(dst, database, absorb_id):
            raise AbsorbRefused(f"the absorb {absorb_id} landed here: its orgs are served here")
        raise AbsorbRefused(
            f"no absorb {absorb_id} is begun here and not landed: `loom deployment status` "
            "lists those that are"
        )
    side = _PgSide(None, None, settings.pg_dsn, say) if here_pg else None
    if side is not None and side.copied(absorb_id):
        raise AbsorbRefused(
            "its last pass copied the source's Postgres, and its orgs are served here since: "
            "finish it with the last pass, the source stopped"
        )
    orgs = cc.recorded_orgs(cc.recorded(dst, database, absorb_id))
    try:
        sli = move_ch.telemetry_database(dst, database)
    except move_ch.MoveRefused as e:
        raise AbsorbRefused(str(e)) from None
    databases = [d for d in (database, sli) if d and orgs]
    whence = f"deployment {absorb.deployment}" + (f" ({absorb.source})" if absorb.source else "")
    say(f"Abandon the absorb of {', '.join(absorb.orgs)} from {whence}")
    here = absorb_objects.here()
    copies = cc.copied_objects(dst, database, orgs, here.root) if here and orgs else []
    if dry_run:
        rows = sum(
            n for d in databases for t in cc.held_rows(dst, d, orgs).values() for n in t.values()
        )
        state = ", and the vector state this deployment's workers derived" if side else ""
        say(
            f"  deletes what its passes copied here of {', '.join(orgs) or 'none of them'}: "
            f"{rows:,} rows, {len(copies):,} objects in this deployment's bucket{state}"
        )
        say("  then its record and its claim: the orgs' names are free here again")
        return Outcome(list(absorb.orgs))
    # The mark first: from then on every pass of the absorb refuses, so one run after an
    # abandon that stopped part way neither skips a unit whose rows are gone nor leaves
    # rows of a partition the source no longer holds. Then the units, then the objects: an
    # abandon that stops after them finds the rows naming them again.
    cc.mark_abandon(dst, database, absorb_id)
    cc.forget_units(dst, database, absorb_id)
    asyncio.run(objects.delete_locations(copies))
    dropped = {f"{d}.{t}": n for d in databases for t, n in cc.drop_orgs(dst, d, orgs).items()}
    derived = side.drop_worker_state(orgs) if side is not None and orgs else 0
    _forget_move(dst, database, absorb_id)
    cc.forget_absorb(dst, database, absorb_id)
    say(
        f"✓ abandoned: deleted {sum(dropped.values()):,} rows, {len(copies):,} objects in this "
        f"deployment's bucket and {derived:,} vector state rows it copied or derived here; "
        f"{', '.join(absorb.orgs)} are free here again"
    )
    return Outcome(list(absorb.orgs))


def record_key(deployment_id: str, orgs: list[str], held_there: list[str]) -> str:
    """The absorb's record: `*` for a pass that brings every org the source holds, named
    or not, however many it holds by the last pass; else the orgs it brings. Each unit is
    recorded with the run's orgs (`consolidate_ch.Absorb.org_set`), so an org that
    appeared since an earlier pass has its rows copied by the next."""
    whole = set(orgs) == set(held_there)
    return f"{_key_prefix(deployment_id)}{'*' if whole else ','.join(orgs)}"


def _key_prefix(deployment_id: str) -> str:
    """The start of the record key of every absorb from the source `deployment_id`."""
    return f"{absorbs_here.ABSORB_PREFIX}{deployment_id}:"


def _pass_key(checked: _Checked, named: list[str], target: str | None) -> str:
    """Bind the two names to one record. A pass that omits or changes the mapping
    must never treat the earlier copy as its own and replace or delete it."""
    from server.cli import consolidate_ch as cc
    from server.core import org_names

    if any(o.startswith("*=") for o in named):
        raise AbsorbRefused("an org starting with '*=' conflicts with an absorb record")
    if target is None:
        return _absorb_key(checked, named)
    if checked.pg_side is not None or len(named) != 1:
        raise AbsorbRefused("--as-org needs a single --org and ClickHouse authority")
    if reason := org_names.label_refusal(named[0]) or org_names.chosen_refusal(target, frozenset()):
        raise AbsorbRefused(f"--as-org needs two DNS labels: {reason}")
    if named[0] == target:
        raise AbsorbRefused("--as-org must name a different org")
    dst, here = checked.here
    prefix = _key_prefix(checked.deployment_id)
    key = f"{prefix}*={named[0]}={target}"
    _check_mapping(cc.begun_absorbs(dst, here.database, prefix), named, key)
    return key


def _rename(key: str) -> tuple[str, str] | None:
    """The source and target DNS labels in a renamed absorb's record."""
    suffix = key.removeprefix(_key_prefix(absorbs_here.deployment_of(key)))
    if not suffix.startswith("*="):
        return None
    old, sep, new = suffix[2:].partition("=")
    if not old or not sep or not new or "=" in new:
        raise AbsorbRefused(f"unrecognized absorb record {key!r}")
    return old, new


def _check_mapping(begun: Mapping[str, list[str]], named: list[str], own: str = "") -> None:
    # A name can be both a destination and a source. Prefer the command to resume it.
    conflict = None
    for previous, claimed in begun.items():
        if previous == own or not (pair := _rename(previous)):
            continue
        old, new = pair
        if old in named:
            raise AbsorbRefused(
                f"{old} already has an absorb here as {new}: run it with --org {old} --as-org {new}"
            )
        if not own and set(named).intersection(claimed):
            conflict = pair
    if conflict:
        old, new = conflict
        raise AbsorbRefused(
            f"{new} here is the destination of {old}. To bring the source's own {new}, "
            f"choose a free name with --org {new} --as-org <free-name>"
        )


def _absorb_key(checked: _Checked, orgs: list[str]) -> str:
    """`record_key`, but a pass of every org the source holds takes the record of exactly
    these orgs when no absorb of the whole source applies to them: none was begun here and
    one of these orgs was (the source let its other orgs go since), or under the ClickHouse
    authority one landed that brought none of them (the source, released, took them on and
    let the orgs it brought go). The `*` record would refuse either pass: its first pass
    the rows the named one copied (`_target_checks`), and once landed the orgs it did not
    bring (`_refuse_taken_on`).

    A pass whose own key no pass recorded takes the one begun absorb it is a pass of, once
    the source let some of that absorb's orgs go: the pass names only orgs it claims, and
    each of those the source still holds, and for `*` every org the source holds. The pass
    then deletes what was copied of the others (`_Landing._track_orgs`); without this, the
    run of exactly those orgs that `_refuse_beside_named` asks for would key a record of
    its own and be refused again."""
    from server.cli import consolidate_ch as cc

    dst, target = checked.here
    key = _orgs_key(checked, orgs)
    if cc.recorded(dst, target.database, key):
        return key
    prefix = _key_prefix(checked.deployment_id)
    named, held = set(orgs), set(checked.held_there)
    begun = cc.begun_absorbs(dst, target.database, prefix)
    _check_mapping(begun, orgs)
    found = [
        k
        for k, claimed in begun.items()
        if named <= set(claimed)
        and set(claimed) & held <= named
        and (k != f"{prefix}*" or held <= named)
    ]
    return found[0] if len(found) == 1 else key


def _orgs_key(checked: _Checked, orgs: list[str]) -> str:
    key = record_key(checked.deployment_id, orgs, checked.held_there)
    named = record_key(checked.deployment_id, orgs, [])
    if key == named:
        return key
    if _begun(checked, key):
        return named if _landed_apart(checked, key, orgs) else key
    return named if _begun(checked, named) else key


def _begun(checked: _Checked, key: str) -> bool:
    """Whether this deployment records a pass of the absorb `key`, landed or not."""
    from server.cli import consolidate_ch as cc

    dst, target = checked.here
    return bool(cc.recorded(dst, target.database, key)) or (
        _move_row(dst, target.database, key, "target") is not None
    )


def _landed_apart(checked: _Checked, key: str, orgs: list[str]) -> bool:
    """Whether the absorb `key` landed here bringing none of `orgs`, under the ClickHouse
    authority: under the Postgres one an absorb takes the whole source once, and an org the
    source took on since comes by a merge (`_refuse_taken_on`)."""
    from server.cli import consolidate_ch as cc

    if checked.pg_side is not None:
        return False
    dst, target = checked.here
    if not _landed(dst, target.database, key):
        return False
    return not set(cc.recorded_orgs(cc.recorded(dst, target.database, key))) & set(orgs)


def _refuse_taken_on(brought: list[str], orgs: list[str], *, postgres: bool) -> None:
    """Refuse orgs a landed absorb of every org the source held did not bring: the source,
    released to be reused, took them on since. Each comes by its own absorb, or
    under the Postgres authority, where an absorb brings every org the source holds and
    those it brought are held here, by a merge."""
    if taken := sorted(set(orgs) - set(brought)):
        them = "it" if len(taken) == 1 else "them"
        how = (
            f"merge {them} with `loom instance merge`"
            if postgres
            else f"bring {them} with " + " ".join(f"--org {o}" for o in taken)
        )
        raise AbsorbRefused(
            f"the absorb of every org the source held landed {', '.join(brought)} here; it "
            f"holds {', '.join(taken)} since: {how}"
        )


def _refuse_beside_whole(checked: _Checked) -> None:
    """Refuse a first pass of some of the source's orgs once an absorb of all of them was
    begun here and has not landed: that absorb copies these orgs already, and its last pass
    brings each org the source holds by then. Once it landed, an org the source took on
    since comes by its own absorb, and one it brought is refused as held here."""
    from server.cli import consolidate_ch as cc

    (dst, target), source = checked.here, checked.there[1]
    every = checked.held_there
    whole = record_key(checked.deployment_id, every, every)
    if _landed(dst, target.database, whole):
        return
    if cc.recorded(dst, target.database, whole):
        raise AbsorbRefused(
            f"an absorb of every org {source.describe} holds was begun here: run it again "
            "with no --org, which brings each org the source holds"
        )


def _refuse_beside_named(
    checked: _Checked, orgs: list[str], *, own: str, originals_only: bool = False
) -> None:
    """Refuse orgs new to the absorb, each on a first pass and then any the source took on
    since, once an absorb of some of them from the same source was begun here under another
    record, landed or not: the pass would copy them again, and `_target_checks` refuses the
    rows that absorb copied as held here, toward a merge that absorb's next pass deletes.
    Each such absorb goes on with its own --org, and the orgs none of them brought come by
    theirs. `own`: the pass's own record key, whose claim is left out."""
    from server.cli import consolidate_ch as cc

    (dst, target), source = checked.here, checked.there[1]
    database = target.database
    prefix = _key_prefix(checked.deployment_id)
    begun = {
        k: o
        for k, o in cc.begun_absorbs(dst, database, prefix).items()
        if k != own and not (originals_only and k.startswith(prefix + "*=")) and set(o) & set(orgs)
    }
    if not begun:
        return
    steps = [
        "run " + " ".join(f"--org {o}" for o in named) + " until it lands"
        for key, named in sorted(begun.items())
        if not _landed(dst, database, key)
    ]
    if rest := sorted(set(orgs).difference(*begun.values())):
        steps.append("bring the others with " + " ".join(f"--org {o}" for o in rest))
    which = " and of ".join(", ".join(named) for named in sorted(begun.values()))
    them = "an absorb of {} from {} was" if len(begun) == 1 else "absorbs of {} from {} were"
    raise AbsorbRefused(
        f"{them.format(which, source.describe)} begun here, which this pass would copy "
        f"again: {', then '.join(steps) or 'each landed here already'}"
    )


def _refuse_begun_elsewhere(
    checked: _Checked, orgs: list[str], *, resuming: bool, own: str
) -> None:
    """Refuse orgs new to the absorb that an absorb from another deployment claims here and
    has not landed. That absorb claims an org before it checks it and before the org's first
    rows land, and until it lands each of its passes deletes the org's rows here, in every unit
    it copies, as its own copies: those of an org of the same name this absorb would land
    meanwhile. Once it landed it deletes nothing, and the org's rows are held here
    (`_target_checks`). The refusal names each such absorb's source, and leads with the
    merge under other names, which keeps two teams' orgs of one name apart; `resuming`
    says the orgs joined the source since this absorb's first pass."""
    dst, target = checked.here
    ours = _key_prefix(checked.deployment_id)
    begun: dict[tuple[str, str], set[str]] = {}
    for absorb in absorbs_here.unlanded_in(dst, target.database):
        if not absorb.key.startswith(ours) and (taken := set(absorb.orgs) & set(orgs)):
            begun.setdefault((absorb.deployment, absorb.source), set()).update(taken)
    if not begun:
        return
    which = "; ".join(
        f"{', '.join(sorted(o))} from deployment {d}" + (f" ({s})" if s else "")
        for (d, s), o in sorted(begun.items())
    )
    named = sorted(set().union(*begun.values()))
    renamed = " ".join(f"--org {o}=<another name>" for o in named)
    raise AbsorbRefused(
        f"an absorb begun here and not landed names {which}: each of its passes deletes the "
        f"rows of its orgs here as its own copies. "
        + _begun_elsewhere_advice(
            f"`loom instance merge --from-env <the source's settings file> {renamed}`",
            postgres=checked.pg_side is not None,
            resuming=resuming,
            own=own,
        )
    )


def _begun_elsewhere_advice(merge: str, *, postgres: bool, resuming: bool, own: str) -> str:
    """What `_refuse_begun_elsewhere` asks for. Under the ClickHouse authority the source's
    other orgs come by --org, and an org the source took on since a `*` absorb began leaves
    the source by `org.delete`, as that absorb's next pass takes every org the source holds.
    Under the Postgres authority an absorb brings every org its source holds, and that
    source, with no org directory, lets none go: the orgs come by a merge, and once such
    an absorb began, it cannot land while the source holds them."""
    if postgres and resuming:
        return _postgres_stuck(own)
    if postgres:
        return (
            "Under the Postgres authority an absorb brings every org its source holds, which "
            f"that source cannot let go: merge the source's orgs instead, these with {merge} "
            "or, once that absorb landed, into its orgs, and each of the others with an --org"
        )
    if resuming:
        return (
            f"The source took these on since this absorb began: bring them under other names "
            f"with {merge} or, once that absorb landed, into its orgs. Then on the source "
            "suspend each with org.update, delete it with org.delete, immediate and with a "
            "reason, and run this absorb again once org.get reads it deleted"
        )
    return (
        f"Bring these under other names with {merge}, and the others with --org; to add "
        "them to that absorb's orgs instead, let it land first"
    )


def _postgres_stuck(own: str) -> str:
    """What a resumed pass under the Postgres authority says of an org the source took on
    since its absorb began that it cannot bring (another absorb claims it, or this
    deployment holds it): that source lets no org go, so the absorb `own` cannot land, and
    the way on is its abandon."""
    return (
        "The source took these on since this absorb began, and under the Postgres authority "
        "an absorb brings every org its source holds, which that source cannot let go: this "
        "absorb cannot land while the source holds them. Abandon it with `loom instance "
        f"absorb --abandon '{own}' --apply`, which deletes what it copied here, and merge "
        "the source's orgs with `loom instance merge` instead"
    )


def _check_claimed(checked: _Checked, orgs: list[str], own: str, *, resuming: bool) -> None:
    """The checks of the orgs new to an absorb (`_preflight`), again once the pass's claim
    `own` names them: another absorb that claimed one, or an import or a merge that wrote
    rows of one, since this pass checked is seen here. Of two absorbs that checked at once,
    the later to claim sees the other's claim, so at most one copies; an import that checked
    before this claim and writes after this check is not seen. A write of an org's
    directory or admin rows is read again under the org's lease (`_drop_started`)."""
    dst, target = checked.here
    _refuse_beside_named(checked, orgs, own=own)
    _refuse_begun_elsewhere(checked, orgs, resuming=resuming, own=own)
    stuck = _postgres_stuck(own) if checked.pg_side is not None and resuming else ""
    _target_checks(dst, target.database, checked.telemetry.here, orgs, stuck=stuck)
    if checked.pg_side is not None:
        checked.pg_side.refuse_held(orgs)


def _landed_rows(dst: Any, database: str, prefix: str) -> list[dict[str, Any]]:
    """The rows here of the absorbs that ran their cutover here whose key starts with
    `prefix`, whole."""
    from server.cli import move_ch
    from server.identity.store.deployment_moves import MOVE_COLUMNS

    rows = dst.query(
        f"SELECT {', '.join(MOVE_COLUMNS)} FROM {move_ch.quoted(database)}.deployment_moves FINAL "
        "WHERE role = 'target' AND state = 'moved' AND startsWith(move_id, {p:String}) "
        "ORDER BY move_id",
        parameters={"p": prefix},
    ).result_rows
    return [dict(zip(MOVE_COLUMNS, row, strict=True)) for row in rows]


def _landed(dst: Any, database: str, key: str) -> bool:
    """Whether the absorb `key` ran its cutover here."""
    landed = _move_row(dst, database, key, "target")
    return landed is not None and landed["state"] == "moved"


def _own_absorb(dst: Any, database: str, key: str, target: str, started_at: Any) -> bool:
    """Whether the source's row of the absorb `key`, naming `target` and `started_at`, is
    that of the absorb that landed here. Every deployment keys an absorb of a source alike,
    so the key alone does not tell (`_same_absorb`)."""
    landed = _move_row(dst, database, key, "target")
    return (
        landed is not None
        and landed["state"] == "moved"
        and _same_absorb({"target": target, "started_at": started_at}, landed)
    )


def _check_pass(request: Request, copied: bool) -> None:
    """Refuse a pass while the source serves once a last pass copied its Postgres: the orgs
    are served here since, and what the source wrote after would not match that copy."""
    if request.live and copied:
        raise AbsorbRefused(
            "the last pass copied the source's Postgres, and the orgs are served here since: "
            "finish with the last pass, the source stopped (no --live)"
        )


def _refuse_this_deployment(request: Request) -> bool:
    """Refuse a deployment no absorb lands in, and a source whose Postgres this request
    names or leaves out against this deployment's type; whether this one runs under the
    Postgres authority."""
    here_pg = _refuse_lite_or_cell(postgres=bool(request.postgres))
    if request.postgres and not here_pg:
        raise AbsorbRefused(f"--from-postgres: {rules.shape_refusal(POSTGRES, CLICKHOUSE)}")
    if here_pg and not request.postgres:
        raise AbsorbRefused(f"--from-postgres: {rules.NAME_THE_POSTGRES}")
    return here_pg


def _refuse_lite_or_cell(*, postgres: bool) -> bool:
    """Refuse Loom Lite and a cell, where no absorb lands; whether this deployment runs
    under the Postgres authority."""
    from server.core import pg
    from server.settings import settings

    if settings.storage == "chdb":
        raise AbsorbRefused(rules.absorb_on_lite(lite_flags(settings.chdb_path), postgres=postgres))
    if settings.cell:
        raise AbsorbRefused("a cell of a cells deployment places orgs with `loom cell`")
    return pg.enabled()


def _absorbed_orgs(request: Request, held_there: list[str], source: Any) -> list[str]:
    """The orgs the pass brings: those the request names, else every org the source holds;
    under the Postgres authority every org the source holds."""
    from server.core import pg
    from server.identity.domain.instance_map import org_refusal

    for org in request.orgs:
        if reason := org_refusal(org):
            raise AbsorbRefused(f"--org {org!r}: {reason}")
    if request.as_org is not None and len(request.orgs) != 1:
        raise AbsorbRefused("--as-org needs a single --org")
    orgs = sorted(set(request.orgs)) or sorted(held_there)
    if not orgs:
        raise AbsorbRefused(f"{source.describe} holds no org")
    if pg.enabled() and (left := sorted(set(held_there) - set(orgs))):
        raise AbsorbRefused(
            f"the source would keep serving {', '.join(left)}, and under the Postgres authority "
            "it has no org directory to refuse the orgs it gave away: absorb every org it "
            "holds, or merge some with `loom instance merge`"
        )
    return orgs


def _refuse_unheld(named: Sequence[str], checked: _Checked, absorb_id: str) -> None:
    """Refuse, on a first pass, an org the request names that the source holds no namespace
    of: a typo would key a record no absorb of every org finds. A later pass may name one
    the source let go since, which that first pass found there: the key finds the record,
    and the pass deletes what was copied of it here. A claim of `absorb_id` that a first
    pass stopped while it checked left here is named, with its abandon."""
    held_there = checked.held_there
    if missing := sorted(set(named) - set(held_there)):
        held = ", ".join(held_there[:20]) + (" …" if len(held_there) > 20 else "")
        raise AbsorbRefused(
            f"--org {', '.join(missing)}: {checked.there[1].describe} holds no such org (it "
            f"holds {held or 'none'}){_abandon_hint(checked, absorb_id)}"
        )


def _committed(checked: _Checked, absorb_id: str) -> bool:
    """Whether a last pass of the absorb `absorb_id` committed its Postgres copy here, from
    when its orgs are served here."""
    side = checked.pg_side
    return side is not None and side.copied(absorb_id)


def _served_here(checked: _Checked, absorb_id: str) -> list[str] | None:
    """The orgs the absorb `absorb_id` serves here: its record's once it landed, else the
    Postgres copy's once a last pass committed it. None before either, while an abandon
    lets the absorb go."""
    from server.cli import consolidate_ch as cc

    dst, target = checked.here
    if _landed(dst, target.database, absorb_id):
        return cc.recorded_orgs(cc.recorded(dst, target.database, absorb_id))
    side = checked.pg_side
    return side.copied_orgs(absorb_id) if side is not None else None


def _abandon_hint(checked: _Checked, absorb_id: str) -> str:
    """How to let go what the absorb `absorb_id` left here, once no pass can go on with it:
    a claim, which a first pass stopped while it checked leaves with no record, or a record
    whose orgs all left the source. Empty when it left none, and once its orgs are served
    here, which no abandon lets go."""
    if not _begun_here(checked, absorb_id) or _served_here(checked, absorb_id) is not None:
        return ""
    return _abandon_line(absorb_id)


def _begun_here(checked: _Checked, absorb_id: str) -> bool:
    """Whether a claim of the absorb `absorb_id` stands here."""
    from server.cli import consolidate_ch as cc

    dst, target = checked.here
    return absorb_id in cc.begun_absorbs(dst, target.database, absorb_id)


def _abandon_line(absorb_id: str) -> str:
    return (
        f"; the claim of the absorb {absorb_id} begun here is let go by "
        f"`loom instance absorb --abandon '{absorb_id}' --apply`, which deletes what its "
        "passes copied"
    )


def _taken_elsewhere(
    checked: _Checked, absorb_id: str, refused: _Taken, *, selected: Sequence[str] = ()
) -> AbsorbRefused:
    """`refused`, a refusal of a source or orgs another deployment took, with what to do
    here. Where this deployment serves any of those orgs from the source as well
    (`_served_from`), the deletion of each on one of the two deployments, in place of the
    refusal's own advice; a refusal of the whole source keeps that advice for the source's
    other orgs, which no absorb of it that landed here brought, whenever it landed. Else
    the abandon of the absorb `absorb_id` while one lets it go."""
    taken = refused.orgs
    landed = _landed_records(checked)
    both = [
        o for o in _served_from(checked, absorb_id, refused, landed) if taken is None or o in taken
    ]
    if not both:
        advice = refused.recovery(selected or checked.held_there)
        return AbsorbRefused(f"{advice}{_abandon_hint(checked, absorb_id)}")
    mapped = dict(pair for row, _ in landed if (pair := _rename(row["move_id"])))
    if refused.rename or any(o in mapped for o in both):
        names = ", ".join(f"{o} as {mapped[o]}" if o in mapped else o for o in both)
        return AbsorbRefused(
            f"{refused.fact}. An absorb brought {names} here as well. "
            "Check both deployments' org mappings and keep each copy on one deployment"
        )
    here = {*both, *(o for _, orgs in landed for o in orgs)}
    rest = [o for o in checked.held_there if o not in here] if taken is None else []
    listed = ", ".join(rest[:20]) + (" …" if len(rest) > 20 else "")
    others = f". For {listed}: {refused.advice}" if rest else ""
    return AbsorbRefused(
        f"{refused.fact}. An absorb brought {', '.join(both)} here as well: keep each org on "
        f"one deployment, and delete it on the other with org.delete{others}"
    )


def _served_from(
    checked: _Checked,
    absorb_id: str,
    refused: _Taken,
    landed: list[tuple[dict[str, Any], list[str]]],
) -> list[str]:
    """The orgs this deployment serves from the source that the source still served when
    the row `refused` names was written there: those of each absorb of the source that
    landed here before that time, whatever its key, and under the Postgres authority those
    the committed copy of the absorb `absorb_id` brought, while it has not landed. An
    absorb that landed later read the stores the source moved to, or the orgs another
    deployment left it, unless the source's row under its key is another deployment's
    `moved` fence: that landing passed its last check before the fence was written, and
    both serve its orgs (`_Fence.write`). One whose fence the source holds (its row reads
    `copied`, this absorb's own, `_same_absorb`) left the source refusing its orgs, all
    but those an admin reactivated in the source's directory since. A pass's key need not
    be the key of the absorb that brought the orgs. `landed` holds each absorb of the
    source that landed here with the orgs it recorded (`_landed_records`)."""
    src, source = checked.there
    served: list[str] = []
    active: set[str] | None = None
    for row, recorded in landed:
        key = str(row["move_id"])
        fence = _move_row(src, source.database, key, "source")
        mine = fence is not None and _same_absorb(fence, row)
        raced = fence is not None and fence["state"] == "moved" and not mine
        if not raced and as_aware_utc(row["updated_at"]) >= as_aware_utc(refused.at):
            continue
        if fence is not None and fence["state"] == "copied" and mine:
            if active is None:
                active = _active_there(checked)
            recorded = [o for o in recorded if o in active]
        served += recorded
    side = checked.pg_side
    if side is not None and absorb_id not in {str(row["move_id"]) for row, _ in landed}:
        served += side.copied_orgs(absorb_id) or []
    return list(dict.fromkeys(served))


def _landed_records(checked: _Checked) -> list[tuple[dict[str, Any], list[str]]]:
    """The source names of each landed absorb, for comparison with source fences."""
    from server.cli import consolidate_ch as cc

    dst, target = checked.here
    landed = []
    for row in _landed_rows(dst, target.database, _key_prefix(checked.deployment_id)):
        key = str(row["move_id"])
        pair = _rename(key)
        orgs = [pair[0]] if pair else cc.recorded_orgs(cc.recorded(dst, target.database, key))
        landed.append((row, orgs))
    return landed


def _active_there(checked: _Checked) -> set[str]:
    """The orgs the source's own org directory holds active; none under the Postgres
    authority, where nothing reads it (`_Fence.directory`)."""
    if checked.pg_side is not None:
        return set()
    src, source = checked.there
    return {
        o for o, row in _directory_states(src, source.database).items() if row["state"] == "active"
    }


def _preflight(
    request: Request,
    checked: _Checked,
    orgs: list[str],
    done: Mapping[Any, Any],
    copied: bool,
    say: Say,
    *,
    own: str,
) -> dict[str, int]:
    """The checks before a copy, then its plan: what the source's Postgres still owes.
    `done` holds what earlier passes recorded, `copied` says whether one's Postgres copy
    committed here, and `own` is the absorb's record key, whose claim is its own."""
    from server.cli import consolidate_ch as cc

    (src, source), (dst, target), side = checked.there, checked.here, checked.pg_side
    resuming = bool(done) or copied
    # The orgs new to the absorb: each on a first pass, then any the source took on since,
    # which joins the record unchecked otherwise, and whose rows here each pass's copy
    # would then delete as its own.
    here = [request.as_org] if request.as_org else orgs
    fresh = sorted(set(here) - set(cc.recorded_orgs(done))) if resuming else here
    if copied and fresh:
        # Before the checks of those orgs, whose advice is an abandon, which refuses now.
        raise _changed_since_copy(cc.recorded_orgs(done), orgs)
    if resuming and fresh:
        _refuse_beside_named(checked, fresh, own=own)
    # Before the rows held here, whose refusal advises a merge that absorb would delete.
    _refuse_begun_elsewhere(checked, fresh, resuming=resuming, own=own)
    stuck = _postgres_stuck(own) if side is not None and resuming else ""
    _target_checks(dst, target.database, checked.telemetry.here, fresh, stuck=stuck)
    _refuse_custom_retention(src, source.database, orgs, side)
    if request.as_org:
        _check_rename(src, source.database, orgs[0])
        from server.cli import move_ch

        try:
            cc.check_renamed_ids(src, source, orgs[0], request.as_org)
            checked.people.prepare(
                (src, source.database),
                (dst, target.database),
                orgs[0],
                request.as_org,
                _resealer(request.source_root),
                addresses_file=request.person_addresses_file,
            )
        except move_ch.MoveRefused as e:
            raise AbsorbRefused(f"--as-org: {e}") from e
    _refuse_unrevoked(checked, orgs, new_org=request.as_org or "")
    found = {"ClickHouse": _bucket_objects(src, source.database, orgs, catalog=side is None)}
    if side is not None:
        found["Postgres"] = side.check(orgs, fresh)
    _check_bucket_objects(found, say)
    live = _serving(src, source.database) + (side.serving() if side is not None else [])
    if live and not request.live:
        raise AbsorbRefused(
            "the source still serves (" + ", ".join(live) + "): stop every process of it, or "
            "pass --live for a pass that holds back its accounts"
        )
    sli = checked.telemetry.there
    _plan(src, source, orgs, request, resuming, say, sli=sli, postgres=side is not None)
    return side.plan(orgs, request.live, copied) if side is not None else {}


def _refuse_default_org(checked: _Checked, orgs: Sequence[str], absorb_id: str) -> None:
    """Refuse, on every pass until the absorb `absorb_id` lands, the org a call that names
    no org acts in here (`self_signup_org`): with auth off every call without a token, and
    with auth on a `*` token's call off an org host (`context.caller_org`, which MCP fills
    and the `/v1/me` routes serve). Each pass deletes the rows of its orgs here as its own
    copies, so those calls' rows would go with them. A first pass may land the org under
    another name (`--as-org`, ClickHouse alone); a begun absorb is let go by its abandon,
    since a new `--as-org` absorb of the org would be refused beside it; one whose orgs are
    served here (its Postgres copy committed) waits for the setting alone."""
    from server.settings import settings

    org = settings.self_signup_org
    if org not in orgs:
        return
    way = ""
    if not _begun_here(checked, absorb_id):
        if checked.pg_side is None:  # --as-org is ClickHouse's alone
            way = ", or land the org under another name with --as-org"
    elif _served_here(checked, absorb_id) is None:
        way = _abandon_line(absorb_id)
    raise AbsorbRefused(
        f"every call that names no org acts in {_orgs_named([org])} here (self_signup_org: with "
        "auth off each call without a token, with auth on a `*` token's), and an absorb lands "
        "orgs that are new here: set self_signup_org on every process here to a name no org "
        f"uses and keep it until the absorb lands{way}"
    )


def _wait_for_erasures(
    src: Any, database: str, orgs: list[str], seconds: int, stop: Callable[[], bool]
) -> frozenset[tuple[str, str]]:
    """Remember completed requests too. A new one can finish while the copy runs."""
    from server.cli import consolidate_ch as cc
    from server.cli import move_ch

    until = time.monotonic() + seconds
    while not stop():
        rows = src.query(
            f"SELECT org, toString(id), status != 'completed' "
            f"FROM {move_ch.quoted(database)}.erasure_requests FINAL "
            f"WHERE org IN {{orgs:Array(String)}} AND {LIVE_SESSION_ROWS}",
            parameters={"orgs": orgs},
            settings=dict(cc.FRESH_READS),
        ).result_rows
        if not any(pending for _, _, pending in rows):
            return frozenset((org, rid) for org, rid, _ in rows)
        if (left := until - time.monotonic()) <= 0:
            if seconds:
                raise AbsorbRefused("timed out waiting for source erasures")
            raise AbsorbRefused(
                "source erasures have not completed for the selected orgs. "
                "Let the source workers finish them before absorbing"
            )
        time.sleep(min(left, 1.0))
    raise AbsorbRefused("the absorb stopped while waiting for source erasures")


def _check_rename(src: Any, database: str, org: str) -> None:
    """An org-salted digest cannot be moved by changing its row's org. Fail before
    claiming the name, including on the final pass after a live copy."""
    from server.cli import consolidate_ch as cc
    from server.cli import move_ch
    from server.core.principals import PERSONAL_PREFIX
    from server.memory.domain import assistant_rules
    from server.memory.domain.decision_schema import MAKER_TAG, OWNER_TAG, REF_FIELDS
    from server.memory.domain.definitions import PRIVATE_CANDIDATE_KINDS
    from server.memory.domain.fact_scope import PERSON_PREFIX

    refs = " OR ".join(
        f"notEmpty(JSONExtract(JSONExtractString(record_json, '{name}'), 'keys', 'Array(String)'))"
        for name in REF_FIELDS
    )
    checks = {
        "speaker_suppressions": " OR ".join(
            f"notEmpty({column})" for column in consolidate_people.OTHER_IDENTIFIERS
        ),
        "speaker_outside_rows": (
            "empty(removed_by) OR notEmpty(person_sha256) OR notEmpty(runs_sha256)"
        ),
        "memory_records": f"schema_name = 'decision' AND ({refs})",
        "memory_record_versions": f"schema_name = 'decision' AND ({refs})",
        "memory_record_fields": (
            "schema_name = 'decision' AND field_name IN {refs:Array(String)} "
            "AND notEmpty(JSONExtract(value_string, 'keys', 'Array(String)'))"
        ),
        "memory_record_conflicts": (
            "schema_name = 'decision' AND field_name IN {refs:Array(String)} AND ("
            "notEmpty(JSONExtract(JSONExtractString(prior_value), 'keys', 'Array(String)')) OR "
            "notEmpty(JSONExtract(JSONExtractString(incoming_value), 'keys', 'Array(String)')))"
        ),
        # Completed scope receipts name a user, namespace or session directly.
        # A completed speaker scope is checked against the source directory below.
        "erasure_requests": (
            f"({LIVE_SESSION_ROWS} AND status != 'completed') OR scope_type NOT IN "
            "('user_id', 'session', 'namespace', 'namespace_list', 'speaker')"
        ),
        # A rejection outlives the suggestion whose org, keys and kind produced
        # its fingerprint. The suggestion's public id uses that fingerprint too.
        "memory_suggestion_rejections": "1",
        "memory_suggestions": "1",
        "learnings_queue": "source_kind IN {draft_kinds:Array(String)}",
        "corrections": "1",
        # Replayed turns use the org to find the user's original decision.
        "memory_user_corrections": "1",
        "namespaces": (
            "attribution_opt_out NOT IN ('', '[]') OR startsWith(namespace, {personal:String})"
        ),
        "memory_versions": (
            "arrayExists(tag -> startsWith(tag, {person:String}) OR "
            "startsWith(tag, {maker:String}) OR startsWith(tag, {owner:String}), tags)"
        ),
    }
    for table, predicate in checks.items():
        final = " FINAL" if table in {"namespaces", "erasure_requests"} else ""
        if src.query(
            f"SELECT 1 FROM {move_ch.quoted(database)}.{move_ch.quoted(table)}{final} "
            f"WHERE org = {{org:String}} AND ({predicate}) LIMIT 1",
            parameters={
                "org": org,
                "personal": PERSONAL_PREFIX,
                "person": PERSON_PREFIX,
                "maker": MAKER_TAG,
                "refs": list(REF_FIELDS),
                "owner": OWNER_TAG,
                "draft_kinds": [*PRIVATE_CANDIDATE_KINDS, assistant_rules.SOURCE_KIND],
            },
            settings=dict(cc.FRESH_READS),
        ).result_rows:
            raise AbsorbRefused(
                f"--as-org: {org} holds records tied to its original name in {table}. "
                "Absorb under the original name or use a selective merge and keep the source"
            )


def _refuse_unrevoked(checked: _Checked, orgs: list[str], *, new_org: str = "") -> None:
    """Refuse while the source revokes outright a subject that names no org and this
    deployment does not (`absorb_revocations.refusal`), each side read from its authority."""
    from server.cli import absorb_revocations as ar

    (src, source), (dst, target), side = checked.there, checked.here, checked.pg_side
    if side is not None:
        why = side.revocation_refusal(orgs)
    else:
        why = ar.ch_refusal(src, source.database, dst, target.database, orgs, new_org=new_org)
    if why:
        raise AbsorbRefused(why)


@dataclass
class _Landing:
    """A pass's copy and, after its last run, the cutover: the record here, then the
    source's fence. Its stores are those its source's checks read (`checked`)."""

    checked: _Checked
    orgs: list[str]
    absorb_id: str
    landed: dict[str, Any] | None  # the record an earlier run left here
    fence: _Fence
    source_org: str = ""
    erasures: frozenset[tuple[str, str]] = frozenset()

    @property
    def source_orgs(self) -> list[str]:
        return [self.source_org] if self.source_org else self.orgs

    @property
    def there(self) -> tuple[Any, Any]:
        """The source's client and endpoint."""
        return self.checked.there

    @property
    def here(self) -> tuple[Any, Any]:
        """This deployment's client and endpoint."""
        return self.checked.here

    @property
    def side(self) -> _PgSide | None:
        return self.checked.pg_side

    @property
    def telemetry(self) -> _Telemetry:
        return self.checked.telemetry

    def run(
        self,
        request: Request,
        done: dict[Any, Any],
        owed: dict[str, int],
        say: Say,
        stop: Callable[[], bool],
        *,
        committed: bool = False,
    ) -> Outcome:
        """`committed`: an earlier run's Postgres copy committed here."""
        from server.cli import consolidate_ch as cc
        from server.cli import move_ch
        from server.core import object_store as objects

        (_, source), (dst, target), orgs = self.there, self.here, self.orgs
        reseal = _resealer(request.source_root)
        a = cc.Absorb(
            source=source,
            target=target,
            orgs=list(orgs),
            source_org=self.source_org,
            people=self.checked.people,
            run_id=uuid.uuid4().hex[:12],
            absorb_id=self.absorb_id,
            reseal=reseal,
            final=not request.live,
            progress=say,
            stop=stop,
            relocation=absorb_objects.here(),
            catalog=self.side is None,
            committed=committed,
        )
        if self.source_org and a.relocation is not None:
            a.relocation.new_org = orgs[0]
        side = self.side
        if side is not None:
            a.after_copy = frozenset(absorb_objects.CH_TABLES)

        def commit() -> None:
            self.refuse_taken_meanwhile()
            if side is not None:
                # Every last pass: a copy recorded already is checked against the source again.
                side.copy(a, reseal)
            else:
                self._refuse_new_erasures()
                self._revocations(say, a.held)

        a.commit = commit
        if not request.live:
            self._settle(say, stop)
        # The claim of the orgs, their check and their record first: a pass the check
        # refuses writes no move row here.
        self._track_orgs(done, committed, say)
        row = self._row(request, source, target)
        _record_move(dst, target.database, row, say)
        try:
            sli = cc.absorb_telemetry(a, self.telemetry.pair())
            report = cc.absorb_all(a)
            if sli:
                report.tables[:0] = sli.tables
        except cc.Diverged as e:
            raise AbsorbRefused(str(e)) from None
        except (move_ch.MoveRefused, RuntimeError, objects.ObjectStoreError) as e:
            raise AbsorbRefused(f"{e}; run it again to resume") from None
        # A live pass skips the commit callback that releases the accounts.
        if self.side is None:
            self._refuse_new_erasures()
        say(f"✓ copied {report.rows:,} rows of {', '.join(orgs)}")
        if request.live:
            held = (
                "accounts, bots, grants and sign-in links"
                if self.side is None
                else "Postgres, the originals' rows, accounts, bots, grants and sign-in links"
            )
            say(f"  {held} wait for the last run, with the source stopped")
            return Outcome(orgs, rows=report.rows, owed=owed)
        self.refuse_taken_meanwhile()
        landed = {**row, "state": "moved", "updated_at": datetime.now(UTC)}
        _record_move(dst, target.database, landed, say)
        self.fence.write(landed, self.source_orgs)
        return Outcome(orgs, rows=report.rows, landed=True)

    def refuse_taken_meanwhile(self) -> None:
        """Refuse the pass when, since its checks, an absorb into another deployment fenced
        the source or took these orgs: last passes of two deployments over one stopped
        source both copy, and only the first to land may serve the orgs. It runs before
        the identity tables and the Postgres copy, from whose commit the orgs are served
        here under that authority, and again just before the record that lands them; the
        fence judges the source's row once more (`_Fence.write`). Once the Postgres copy
        committed, both deployments serve the orgs, and the refusal says so
        (`_taken_elsewhere`)."""
        (src, source), (dst, target) = self.there, self.here
        try:
            _refuse_moved_away(src, source.database, dst, target.database)
            _refuse_absorbed_elsewhere(self.checked, self.source_orgs)
        except _Taken as e:
            raise _taken_elsewhere(
                self.checked, self.absorb_id, e, selected=self.source_orgs
            ) from None

    def _refuse_new_erasures(self) -> None:
        src, source = self.there
        current = _wait_for_erasures(src, source.database, self.source_orgs, 0, lambda: False)
        if current - self.erasures:
            raise AbsorbRefused(
                "an erasure was requested on the source during the copy. "
                "Run the absorb again with the source stopped"
            )

    def _revocations(self, say: Say, held: list[str]) -> None:
        """With ClickHouse alone, copy the orgs' token revocations before the identity
        tables land (`absorb_revocations.carry_ch`), past the bots `held` leaves out; each
        last pass copies them again."""
        from server.cli import absorb_revocations as ar

        (src, source), (dst, target) = self.there, self.here
        n = ar.carry_ch(
            src,
            source.database,
            dst,
            target.database,
            self.source_orgs,
            held,
            new_org=self.orgs[0] if self.source_org else "",
        )
        say(f"  ✓ revoked_tokens: {n:,} revocation(s) of the orgs and their bots")

    def _settle(self, say: Say, stop: Callable[[], bool]) -> None:
        """Wait, before a last pass copies, until the source's roll-ups fold what its
        processes took last. A roll-up of the ledger still behind refuses: this deployment
        folds none of the ledger rows the absorb copies (`consolidate_ch.RESET`), so a row
        the source's views have not folded would count in no roll-up. The others are named.
        A pass `stop` cuts off ends as one stopped while it copies does."""
        from server.cli import move_ch

        (src, source), sli = self.there, self.telemetry.there
        late = move_ch.settle_ledger(src, source.database, say, telemetry=sli, stop=stop)
        if stop():
            raise AbsorbRefused("the absorb was stopped part way; run it again to resume")
        if late:
            raise AbsorbRefused(
                f"the source's roll-ups {', '.join(late)} have not folded the last rows of "
                "its ledger, and this deployment folds none of the ledger rows an absorb "
                "copies: let them catch up (the source's `system.view_refreshes` holds each "
                "one's status and last exception), then run the absorb again"
            )
        beat = self.side.last_beat_ms() if self.side is not None else 0
        behind = move_ch.settle_roll_ups(
            src, source.database, say, telemetry=sli, beat_ms=beat, stop=stop
        )
        if stop():
            raise AbsorbRefused("the absorb was stopped part way; run it again to resume")
        if behind:
            say(
                f"  the source's roll-ups {', '.join(behind)} have not refreshed since its "
                "processes stopped: their roll-ups of what it took last stay behind"
            )

    def _track_orgs(self, done: Mapping[Any, Any], committed: bool, say: Say) -> None:
        """Claim the absorb's orgs (`ORGS_CLAIM`), check those new to its record again,
        delete the directory row a start gave each here under the ClickHouse authority
        (`_drop_started`, under its lease), record them (`ORGS_RECORD`), and delete what
        earlier passes copied of an org the source no longer holds, which a pass of every
        org it holds left behind otherwise: the org never landed here, so those rows, the
        objects they name in this deployment's bucket and the state this deployment's
        workers derived from them are the absorb's alone, and a configured one gets its
        directory row back once the pass ends, done or failed (`give_rows_back`). The claim
        holds every org the record names, so it is written before the record grows and after
        it shrinks. Once the Postgres copy committed, the orgs are served here and any
        change of them refuses, an org taken on included, before a unit copies its rows."""
        from server.cli import consolidate_ch as cc
        from server.core import object_store as objects

        (dst, target), orgs = self.here, self.orgs
        database = target.database
        before = cc.recorded_orgs(done)
        left = self.orgs_left(done, committed)
        new = sorted(set(orgs) - set(before))
        # A start writes the row under ClickHouse alone.
        runner = _runner_here() if new and self.side is None else None
        claimed = cc.claim_orgs(dst, database, self.absorb_id, [*before, *orgs])
        if new:
            begun = cc.ORGS_RECORD in done
            try:
                _check_claimed(self.checked, new, self.absorb_id, resuming=begun)
                if runner and (cleared := _drop_started(runner, dst, database, new)):
                    say(
                        f"  deleted the directory row a start gave {_orgs_named(cleared)} "
                        "here: org.update and org.admin.add refuse them until the absorb lands "
                        "them or lets them go"
                    )
            except BaseException:
                # The claim back to the record, whatever stopped the check. Should that
                # write fail too, the claim still refuses others the new orgs, and the
                # next pass checks them again: no record names them, and only the record
                # says what a pass may delete as its own.
                if begun:
                    cc.claim_orgs(dst, database, self.absorb_id, before, after=claimed)
                else:
                    cc.forget_claim(dst, database, self.absorb_id)
                raise
            cc.record_orgs(dst, database, self.absorb_id, [*before, *orgs])
        if not left:
            return
        # The objects first: a run that stops after them finds the rows naming them again.
        here = absorb_objects.here()
        copies = cc.copied_objects(dst, database, left, here.root) if here else []
        asyncio.run(objects.delete_locations(copies))
        dropped = cc.drop_orgs(dst, database, left)
        if sli := self.telemetry.here:
            dropped |= {f"{sli}.{t}": n for t, n in cc.drop_orgs(dst, sli, left).items()}
        state = self.side.drop_worker_state(left) if self.side is not None else 0
        cc.record_orgs(dst, database, self.absorb_id, orgs)
        cc.claim_orgs(dst, database, self.absorb_id, orgs, after=claimed)
        say(
            f"  {', '.join(left)} left the source since an earlier pass; deleted what was "
            f"copied of them here: {sum(dropped.values()):,} rows, {len(copies):,} objects in "
            f"this deployment's bucket, {state:,} vector state rows"
        )

    def orgs_left(self, done: Mapping[Any, Any], committed: bool) -> list[str]:
        """The orgs earlier passes copied rows of that the source no longer holds; refused
        once the Postgres copy committed, when any change of the orgs refuses."""
        from server.cli import consolidate_ch as cc

        before = cc.recorded_orgs(done)
        if committed and set(self.orgs) != set(before):
            raise _changed_since_copy(before, self.orgs)
        return sorted(set(before) - set(self.orgs))

    def _row(self, request: Request, source: Any, target: Any) -> dict[str, Any]:
        """The pass's record here, in state `copying`."""
        shape = POSTGRES if self.side is not None else CLICKHOUSE
        return {
            "move_id": self.absorb_id,
            "role": "target",
            "source": source.describe,
            "target": target.describe,
            "from_shape": shape,
            "to_shape": shape,
            "state": "copying",
            "started_at": self.landed["started_at"] if self.landed else datetime.now(UTC),
            "updated_at": datetime.now(UTC),
            "actor": request.actor,
        }


def _runner_here() -> tuple[asyncio.AbstractEventLoop, Any]:
    """The loop and client of the run holding `ABSORB_LEASE` (`alone`), which every runner
    of a pass that applies holds."""
    if (runner := _RUNNER.get()) is None:
        raise RuntimeError("a pass that applies runs outside the absorb's lease")
    return runner


def _drop_started(
    runner: tuple[asyncio.AbstractEventLoop, Any], dst: Any, database: str, orgs: list[str]
) -> list[str]:
    """`consolidate_ch.drop_started` of `orgs` under their leases (`org_admins.lease_name`),
    once a second read of their directory and admin rows finds none but a start's, so that
    no write of them is missed (docs/architecture/deployment-moves.md, "Absorbing an
    installation"). The step runs on `runner`'s loop (`_runner_here`), and its statements in
    a thread, so that loop keeps renewing `ABSORB_LEASE`; this pass's thread waits for it.
    The orgs whose row it deleted; AbsorbRefused when a lease is busy or not taken, or the
    step ran past its share of the leases."""
    from server.cli import consolidate_ch as cc
    from server.core import leases, org_admins
    from server.core.shielded import in_thread

    loop, ch = runner
    named = _orgs_named(orgs)

    def drop() -> list[str]:
        if rows := cc.held_rows(dst, database, orgs, but_started=True, tables=cc.LEASED_TABLES):
            raise _rows_refusal(rows, _NEW_HERE)
        return cc.drop_started(dst, database, orgs)

    async def leased() -> list[str]:
        names = [org_admins.lease_name(o) for o in orgs]
        try:
            async with leases.holding_all(
                names, ttl_s=org_admins.LEASE_TTL_S, wait_s=org_admins.LEASE_WAIT_S, ch=ch
            ) as held:
                if not held:
                    raise AbsorbRefused(f"another change of {named} is running: run the pass again")
                return await in_thread(drop)
        except leases.ClaimExpired:
            raise AbsorbRefused(
                f"reading and deleting the start's rows of {named} ran past its share of "
                "their leases, and may have deleted them: run the pass again"
            ) from None
        except leases.LeaseUnavailable as e:
            raise AbsorbRefused(
                f"the leases of {named} were not taken ({e}): run the pass again"
            ) from None

    return asyncio.run_coroutine_threadsafe(leased(), loop).result()


def _orgs_named(orgs: Sequence[str]) -> str:
    """`orgs` as a refusal names them: all of them, quoted, or how many (`quoted_names`)."""
    if len(orgs) == 1:
        return f"org {quoted_name(orgs[0])}"
    listed = quoted_names(orgs)
    return f"orgs {listed}" if listed else f"{len(orgs)} orgs"


def _changed_since_copy(before: Sequence[str], now: Sequence[str]) -> AbsorbRefused:
    """The refusal of a pass whose source's orgs changed since its absorb's Postgres copy
    committed here, from when those orgs are served here."""
    return AbsorbRefused(
        f"this absorb's Postgres copy brought {', '.join(before)}, and the source holds "
        f"{', '.join(now) or 'none of them'} now. The orgs have been served here since that "
        "copy, so neither side is overwritten: keep the source stopped from the last pass on"
    )


def _refuse_held_here(held: dict[str, int]) -> None:
    """Refuse orgs new to the absorb that this Postgres holds rows of (`held`, table ->
    rows)."""
    if held:
        raise AbsorbRefused(
            "this deployment's Postgres already holds rows of these orgs ("
            + ", ".join(f"{t} {n:,}" for t, n in sorted(held.items())[:5])
            + "): an absorb lands orgs that are new here"
        )


def _on_one(dsn: str, password: str | None, whose: str, work: Any) -> Any:
    """`work` run on one connection to the Postgres at `dsn`, closed after; refused, naming
    `whose` Postgres it is, when that Postgres cannot be reached or refuses the connection
    (its database dropped, its login refused or withdrawn, the server full or starting):
    no read of it follows."""
    from server.cli import move_pg
    from server.core.errors import caller_text

    async def go() -> Any:
        import asyncpg

        try:
            conn = await move_pg.connect(dsn, password=password)
        except asyncpg.PostgresError as e:
            raise AbsorbRefused(f"{whose} refused the connection: {caller_text(e)}") from None
        try:
            return await work(conn)
        finally:
            await conn.close()

    try:
        return asyncio.run(go())
    except OSError as e:
        raise AbsorbRefused(f"{whose} could not be reached: {e}") from None


@dataclass(frozen=True)
class _PgSide:
    """The Postgres half of an absorb between two deployments under the Postgres authority:
    the source's DSN (its password apart), and this deployment's."""

    dsn: str | None
    password: str | None
    here: str
    say: Say = print

    def _run(self, work: Any) -> Any:
        from server.cli import move_pg

        async def go() -> Any:
            pair = move_pg.connected_pair(str(self.dsn), self.here, password=self.password)
            async with pair as (conn, here):
                return await work(conn, here)

        try:
            return asyncio.run(go())
        except OSError as e:
            raise AbsorbRefused(f"a Postgres could not be reached: {e}") from None

    def mode_state(self) -> tuple[list[str], list[str], bool]:
        """The first Postgres-mode boot's one-time steps open on the source's Postgres and on
        this deployment's (`_ch.open_mode_steps`), and whether a boot sealed the source's
        memory rows stored plain (`content_keys.SEALED_MARK`)."""
        from server.cli._ch import open_mode_steps
        from server.core.content_keys import SEALED_MARK

        async def both(there: Any, here: Any) -> tuple[list[str], list[str], bool]:
            steps = await open_mode_steps(there), await open_mode_steps(here)
            return (*steps, bool(await there.fetchval(SEALED_MARK)))

        got: tuple[list[str], list[str], bool] = self._run(both)
        return got

    def serving(self) -> list[str]:
        """The source's processes beating in its Postgres, where under the Postgres
        authority they beat (`move_pg.live_processes`)."""
        from server.cli import move_pg
        from server.core.instances import live_window_s

        window = live_window_s()
        rows = self._on_source(lambda conn: move_pg.live_processes(conn, window))
        return [f"{host} ({label})" for host, label, _ in rows]

    def last_beat_ms(self) -> int:
        """When a process of the source last beat in its Postgres (`move_pg.last_beat_ms`)."""
        from server.cli import move_pg

        return int(self._on_source(move_pg.last_beat_ms))

    def deployment(self) -> tuple[str, int]:
        """The (deployment id, epoch) the source's Postgres records (`loom.authority`);
        ('', 0) when it records none."""

        async def read(conn: Any) -> tuple[str, int]:
            row = await conn.fetchrow("SELECT deployment_id, epoch FROM loom.authority")
            return (str(row["deployment_id"]), int(row["epoch"])) if row else ("", 0)

        got: tuple[str, int] = self._on_source(read)
        return got

    def _on_source(self, work: Any) -> Any:
        """`work` run on a connection to the source's Postgres alone."""
        return _on_one(str(self.dsn), self.password, "the source's Postgres", work)

    def _on_here(self, work: Any) -> Any:
        """`work` run on a connection to this deployment's Postgres alone."""
        return _on_one(self.here, None, "this deployment's Postgres", work)

    def orgs(self) -> list[str]:
        """Every org the source's Postgres holds namespaces of."""
        from server.cli import consolidate_pg as cp

        got: list[str] = self._on_source(cp.source_orgs)
        return got

    def own_retention(self, orgs: list[str]) -> list[str]:
        """The orgs and namespaces of `orgs` with retention of their own in the source's
        Postgres (`consolidate_pg.own_retention`)."""
        from server.cli import consolidate_pg as cp

        async def work(conn: Any) -> list[str]:
            return await cp.own_retention(conn, orgs)

        got: list[str] = self._on_source(work)
        return got

    def revocation_refusal(self, orgs: list[str]) -> str | None:
        """`absorb_revocations.refusal` over the source's Postgres and this one."""
        from server.cli import absorb_revocations_pg
        from server.cli import consolidate_pg as cp

        async def work(src: Any, here: Any) -> str | None:
            held = await cp.held_bots(here, orgs)
            return await absorb_revocations_pg.refusal(src, here, orgs, held)

        why: str | None = self._run(work)
        return why

    def copied(self, absorb_id: str) -> bool:
        """Whether the absorb's Postgres copy committed on this deployment's Postgres."""
        return self.copied_orgs(absorb_id) is not None

    def copied_orgs(self, absorb_id: str) -> list[str] | None:
        """The orgs the absorb's committed Postgres copy brought here; None before it
        committed."""
        from server.cli import consolidate_pg as cp

        async def work(here: Any) -> list[str] | None:
            got = await cp.copied(here, absorb_id)
            return None if got is None else list(got.orgs)

        orgs: list[str] | None = self._on_here(work)
        return orgs

    def drop_worker_state(self, orgs: list[str]) -> int:
        """Delete the vector state this deployment's workers wrote of `orgs`."""
        from server.cli import consolidate_pg as cp

        n: int = self._on_here(lambda here: cp.drop_worker_state(here, orgs))
        return n

    def source_ledger(self) -> list[str]:
        """The migration files the source's Postgres applied."""
        from server.cli.deployment_version import postgres_ledger

        got: list[str] = self._on_source(postgres_ledger)
        return got

    def here_ledger(self) -> list[str]:
        """The migration files this deployment's Postgres applied."""
        from server.cli.deployment_version import postgres_ledger

        got: list[str] = self._on_here(postgres_ledger)
        return got

    def check(self, orgs: list[str], fresh: list[str]) -> tuple[int, dict[str, str]]:
        """Refuse the orgs new to the absorb (`fresh`) that this Postgres holds rows of;
        return how many of the source's Postgres rows of `orgs` name objects in its bucket,
        and under each root one object a pass copies, '' for none (`bucket_objects`)."""
        from server.cli import consolidate_pg as cp

        async def work(src: Any, here: Any) -> tuple[tuple[int, dict[str, str]], dict[str, int]]:
            held = await cp.held(here, fresh) if fresh else {}
            return await cp.bucket_objects(src, orgs), held

        found, held = self._run(work)
        _refuse_held_here(held)
        objects: tuple[int, dict[str, str]] = found
        return objects

    def refuse_held(self, orgs: list[str]) -> None:
        """Refuse `orgs` that this Postgres holds rows of, read from it alone."""
        from server.cli import consolidate_pg as cp

        _refuse_held_here(self._on_here(lambda here: cp.held(here, orgs)))

    def plan(self, orgs: list[str], live: bool, copied: bool) -> dict[str, int]:
        """Print what the Postgres copy brings, or that an earlier run's committed, and what
        the source still owes; return it."""
        from server.cli import consolidate_pg as cp

        async def work(src: Any, _here: Any) -> tuple[dict[str, int], dict[str, int]]:
            return await cp.held(src, orgs), await cp.owed(src, orgs)

        counts, owed = self._run(work)
        if copied:
            self.say(
                f"  postgres, copied by an earlier run: {sum(counts.values()):,} rows at the "
                "source, which the last run compares with what that copy recorded"
            )
        else:
            when = "the last run, with the source stopped" if live else "this run"
            self.say(f"  postgres, copied by {when}: {sum(counts.values()):,} rows")
        for table, n in sorted(counts.items()):
            self.say(f"    {table}: {n:,} rows")
        for what, n in sorted(owed.items()):
            self.say(f"  ✗ owed by the source: {n:,} {what}")
        return dict(owed)

    def copy(self, a: Any, reseal: Any) -> None:
        """The Postgres copy, which records itself in this deployment's Postgres in its own
        transaction (`loom.absorb_copies`); from then on no unit deletes a row of the orgs
        here (`Absorb.committed`)."""
        from server.cli import consolidate_pg as cp
        from server.cli.move_ch import MoveRefused

        try:
            report = asyncio.run(
                cp.absorb_postgres(
                    str(self.dsn),
                    self.here,
                    a.orgs,
                    reseal=reseal,
                    progress=a.progress,
                    source_password=self.password,
                    relocation=a.relocation,
                    absorb_id=a.absorb_id,
                )
            )
        except OSError as e:
            raise MoveRefused(f"a Postgres could not be reached: {e}") from None
        a.committed = True
        if report.copied_before:
            a.progress(
                f"  ✓ postgres: {report.rows:,} rows copied by an earlier run, which the "
                "source's rows still match"
            )
            return
        a.progress(
            f"  ✓ postgres: {report.rows:,} rows and {report.revocations:,} token "
            f"revocation(s) in one transaction, {report.partitions_added} hourly "
            f"partition(s) added, {report.objects:,} object(s) copied into this deployment's "
            "bucket"
        )


async def announce(orgs: list[str]) -> None:
    """Tell this deployment's processes the orgs' accounts, grants, namespaces, label state,
    code audiences, public-grant switches, field class declarations and open publication
    requests changed, as a write of them would: their caches read again at once rather than
    at their TTL."""
    from server.auth import namespace_labels
    from server.core import grant_cache, pg, pg_generations

    for org in orgs:
        for kind in (
            grant_cache.GRANTS,
            grant_cache.GROUPS,
            grant_cache.COLLECTIONS,
            grant_cache.CODE_AUDIENCE,
            grant_cache.PUBLIC_GRANTS,
            grant_cache.FIELD_CLASSES,
            grant_cache.PUBLICATION_REQUESTS,
            namespace_labels.KIND,
            namespace_labels.REMOVALS,
            namespace_labels.SETS,
            namespace_labels.REVIEW,
        ):
            await grant_cache.changed(org, kind=kind)
        if pg.enabled():
            async with pg.transaction() as conn:
                notices = await pg_generations.bump(conn, org, ANNOUNCED)
            await pg_generations.notify(notices)


async def give_rows_back(say: Say) -> None:
    """Give each org this deployment's configuration names the directory row a start gives
    it, where it has none and no absorb begun here brings it, by the server's start step
    (`boot.configure_org_directory`), and say which. A pass or an abandon that applies runs
    this under `ABSORB_LEASE` once it ended, done or failed, so no pass claims an org beside
    it: a pass deletes that row of each org it claims (`consolidate_ch.drop_started`), and
    the org is left with none once the absorb is abandoned, lets it go, or lands it from a
    source that held no directory row of it."""
    from server import boot
    from server.core.errors import caller_text

    try:
        written = await boot.configure_org_directory()
    except Exception as e:  # noqa: BLE001 — the pass or abandon is done; a start writes them
        logging.getLogger(__name__).warning("writing configured orgs' directory rows failed: %s", e)
        say(
            "  writing the directory rows of configured orgs that have none failed "
            f"({caller_text(e)}): a server's next start or `loom org admin add` writes "
            "those still missing"
        )
        return
    if written:
        say(f"  gave {', '.join(written)} the directory row a start gives a configured org")


def _announce(orgs: list[str]) -> None:
    from server.cli._ch import run_connected

    async def run(_ch: Any) -> None:
        await announce(orgs)

    run_connected(run, orgs=orgs)


def _here(settings: Any) -> Any:
    from server.cli.move_ch import ServerAddress
    from server.core.ch_target import ch_secure

    return ServerAddress(
        settings.ch_host,
        int(settings.ch_port),
        settings.ch_user,
        settings.ch_password,
        ch_secure(),
        settings.ch_database,
    )


def _source_deployment(src: Any, database: str) -> tuple[str, str]:
    """The memory authority the source records and its deployment id, refused when it
    records no deployment."""
    from server.cli import move_ch

    rows = src.query(
        "SELECT authority, deployment_id FROM "
        f"{move_ch.quoted(database)}.storage_authority FINAL LIMIT 1"
    ).result_rows
    if not rows or not rows[0][1]:
        raise AbsorbRefused("the source records no deployment: start a server on it once")
    return str(rows[0][0]), str(rows[0][1])


def _source_checks(authority: str, here_pg: bool) -> None:
    """Refuse a source unless it runs this deployment's memory authority."""
    if authority == "migrating":
        # Its Postgres holds the precopied memory heads alone: no documents, refusals or
        # erasure ledger yet.
        raise AbsorbRefused(
            "the source records `migrating`: its switch to Postgres has begun; finish it there "
            "with `loom authority switch --apply`, or undo it with `loom authority switch --abort`"
        )
    if authority not in ("clickhouse", "postgres"):
        raise AbsorbRefused(f"the source records the memory authority {authority!r}")
    there = CLICKHOUSE if authority == "clickhouse" else POSTGRES
    if why := rules.shape_refusal(there, POSTGRES if here_pg else CLICKHOUSE):
        raise AbsorbRefused(why)


def _refuse_other_postgres(src: Any, database: str, side: _PgSide) -> None:
    """Refuse a source Postgres that records another deployment than the source's
    ClickHouse, or the same one at another epoch, as a boot refuses that pair
    (`pg.same_deployment`): another deployment's Postgres, or one a move of the Postgres
    alone left behind, whose heads its servers no longer write beside these rows."""
    from server.cli import move_ch

    rows = src.query(
        "SELECT deployment_id, epoch FROM "
        f"{move_ch.quoted(database)}.storage_authority FINAL LIMIT 1"
    ).result_rows
    there = (str(rows[0][0]), int(rows[0][1])) if rows else ("", 0)
    mismatch = postgres_mismatch(side.deployment(), there, whose="the source's")
    if mismatch:
        raise AbsorbRefused(mismatch)


def _refuse_moved_away(src: Any, database: str, dst: Any, here: str) -> None:
    """Refuse a source whose stores `loom deployment move` moved away, or whose every org an
    absorb into another deployment took: they hold its copy of that time, and the orgs are
    served from that deployment, where an absorb would not see what they took since. No
    process of it beats in these stores, so the check that the source stopped would pass.
    The row of the absorb that landed here (`_own_absorb`) is judged by `_refuse_taken_on`.
    A source released since (`--release-source`) serves again: its rows read `released`."""
    from server.cli import move_ch
    from server.core import ch_errors

    try:
        rows = src.query(
            f"SELECT move_id, target, started_at, updated_at FROM {move_ch.quoted(database)}."
            "deployment_moves FINAL WHERE role = 'source' AND state = 'moved' "
            "ORDER BY updated_at DESC"
        ).result_rows
    except Exception as e:  # a source before the table was never moved; the rest raise
        if ch_errors.error_code(e) != ch_errors.UNKNOWN_TABLE_CODE:
            raise
        return
    for move_id, target, started_at, moved_at in rows:
        if not str(move_id).startswith(absorbs_here.ABSORB_PREFIX):
            raise _Taken(
                f"the source moved to {target} at {iso_utc_ms(moved_at)}: its stores hold "
                "its copy of that time",
                "Absorb from the stores it moved to",
                at=moved_at,
            )
        if _own_absorb(dst, here, str(move_id), target, started_at):
            continue
        raise _Taken(
            f"an absorb into {target} took every org of the source at {iso_utc_ms(moved_at)}: "
            "its stores hold their copy of that time, and that deployment serves them",
            "Absorb from that deployment's stores",
            at=moved_at,
            rename=_rename(str(move_id)),
        )


def _refuse_absorbed_elsewhere(checked: _Checked, orgs: list[str]) -> None:
    """Refuse orgs an absorb into another deployment took from the source while the source
    kept others (its row there reads `copied`): that deployment serves them. A partial
    absorb's key names the orgs it took; one of every org that left some behind took orgs
    the source then suspended in its directory, which are refused, whatever suspended them.
    The row of the absorb that landed here (`_own_absorb`) refuses nothing."""
    from server.cli import move_ch

    (src, source), (dst, target) = checked.there, checked.here
    suspended: list[str] | None = None
    for move_id, where, started_at, at in src.query(
        f"SELECT move_id, target, started_at, updated_at FROM {move_ch.quoted(source.database)}."
        "deployment_moves FINAL WHERE role = 'source' AND state = 'copied' "
        "AND startsWith(move_id, {p:String}) ORDER BY updated_at",
        parameters={"p": absorbs_here.ABSORB_PREFIX},
    ).result_rows:
        key = str(move_id)
        if _own_absorb(dst, target.database, key, where, started_at):
            continue
        brought = key.removeprefix(_key_prefix(absorbs_here.deployment_of(key)))
        pair = _rename(key)
        if pair:
            brought = pair[0]
        if brought != "*":
            if refused := sorted(set(orgs) & set(brought.split(","))):
                raise _Taken(
                    f"an absorb into {where} took {', '.join(refused)} from the source at "
                    f"{iso_utc_ms(at)}, and that deployment serves them",
                    "absorb them from its stores, or name the source's other orgs with --org",
                    ": ",
                    refused,
                    at=at,
                    rename=pair,
                )
            continue
        if suspended is None:
            states = _directory_states(src, source.database)
            suspended = [o for o, row in states.items() if row["state"] != "active"]
        if refused := sorted(set(orgs) & set(suspended)):
            raise _Taken(
                f"an absorb into {where} took the orgs the source suspended at "
                f"{iso_utc_ms(at)}, and that deployment serves them",
                f"leave {', '.join(refused)} out with --org naming the source's other orgs, "
                "or absorb them from that deployment's stores",
                ": ",
                refused,
                at=at,
            )


def _check_here_version(dst: Any, database: str, side: _PgSide | None) -> None:
    """This deployment's stores are at this build's version. It reads this deployment's
    stores alone: it runs before the source is judged, whose Postgres may be one a move
    left behind, or down."""
    ledger = side.here_ledger if side is not None else None
    if why := rules.here_refusal(_standings(dst, database, ledger)):
        raise AbsorbRefused(why)


def _check_source_version(src: Any, database: str, side: _PgSide | None) -> None:
    """The source's stores are at this build's version."""
    ledger = side.source_ledger if side is not None else None
    if why := rules.source_refusal(_standings(src, database, ledger)):
        raise AbsorbRefused(why)


def _standings(client: Any, database: str, pg_ledger: Callable[[], list[str]] | None) -> list[Any]:
    """The version standing of one side's stores: its ClickHouse, and under the Postgres
    authority its Postgres, whose ledger `pg_ledger` reads."""
    from server.cli import deployment_version as dv

    standing = [dv.clickhouse_standing(dv.clickhouse_ledger(client, database))]
    if pg_ledger is not None:
        standing.append(dv.postgres_standing(pg_ledger()))
    return standing


def _check_mode_steps(side: _PgSide | None) -> None:
    """Under the Postgres authority, refuse while a one-time step of the first Postgres-mode
    boot is open on either side: the copy carries the source's Postgres rows as its steps
    left them (a record head half built, say), and this deployment ran its own steps once.
    Refuse too while no boot of this build sealed the source's memory rows stored plain
    (`content_seal`), which `loom migrate` does not: rows copied plain stay plain once a
    boot here has sealed, which may come between two passes, and a source sealed after a
    pass copied them no longer matches that copy. A source of this build that has served is
    sealed, so the source's refusals name a server start alone."""
    if side is None:
        return
    there, here, sealed = side.mode_state()
    if here:
        raise AbsorbRefused(
            f"this deployment's Postgres-mode step {here[0]} has not passed: run this build's "
            "`loom migrate` here, or start a server and wait until it serves"
        )
    if there:
        raise AbsorbRefused(
            f"the source's Postgres-mode step {there[0]} has not passed: start a server on the "
            "source and wait until it serves"
        )
    if not sealed:
        raise AbsorbRefused(
            "the source's Postgres holds memory rows stored plain, which a boot of this build "
            "seals once and `loom migrate` does not: start a server on the source and wait "
            "until it serves"
        )


def _target_checks(
    dst: Any, database: str, sli: str | None, orgs: list[str], *, stuck: str = ""
) -> None:
    """Refuse orgs new to the absorb that this deployment's ClickHouse holds rows of, in
    its database or in the SLI roll-up's beside it (`sli`), but the directory row a start
    writes (`consolidate_ch.STARTED`), which the pass deletes once its claim names the org:
    every pass, the first included, deletes the orgs' rows in each unit it copies as its own
    copies. The refusal advises a merge, or says `stuck`: a resumed pass under the Postgres
    authority, whose absorb still brings the orgs, which a merge leaves held here
    (`_postgres_stuck`)."""
    from server.cli import consolidate_ch as cc

    if not orgs:
        return
    advice = stuck or _NEW_HERE
    if held := cc.held_orgs(dst, database, orgs):
        raise AbsorbRefused(
            "this deployment already holds "
            + ", ".join(sorted(held))
            + f": an absorb lands orgs that are new here. {advice}"
        )
    rows = {
        (name if db == database else f"{db}.{name}"): by_org
        for db in filter(None, (database, sli))
        for name, by_org in cc.held_rows(dst, db, orgs, but_started=True).items()
    }
    if rows:
        raise _rows_refusal(rows, advice)


# What the refusal of orgs this deployment holds advises, where a resumed pass under the
# Postgres authority does not say why it is stuck instead (`_postgres_stuck`).
_NEW_HERE = (
    "To add current data, use `loom instance merge`. The org's memory history, "
    "conversations and tasks stay on the source. On ClickHouse alone, use "
    "`loom instance absorb --org <source> --as-org <new-name>` to include history."
)


def _rows_refusal(rows: Mapping[str, Mapping[str, int]], advice: str) -> AbsorbRefused:
    """The refusal of the orgs that `rows` (table -> org -> rows) finds here, though no
    account, namespace or memory of them (`_target_checks`)."""
    named = sorted({org for by_org in rows.values() for org in by_org})
    shown = [f"{t} {sum(by_org.values()):,}" for t, by_org in sorted(rows.items())[:5]]
    more = f", and {len(rows) - 5} tables more" if len(rows) > 5 else ""
    return AbsorbRefused(
        f"this deployment's ClickHouse holds rows of {_orgs_named(named)} ("
        + ", ".join(shown)
        + f"{more}), though no account, namespace or memory: an absorb replaces the orgs' "
        f"rows in each table it copies, so it lands orgs that hold none here. {advice}"
    )


def _refuse_custom_retention(
    src: Any, database: str, orgs: list[str], side: _PgSide | None
) -> None:
    """An org or namespace with retention of its own: this deployment's TTLs would apply
    its defaults to the copied rows until its reconcile installs the source's values. Under
    the Postgres authority both are read from the source's Postgres: its ClickHouse keeps no
    org retention past the upgrade's copy, and mirrors its namespaces a delivery behind."""
    from server.cli import move_ch

    if side is not None:
        found = side.own_retention(orgs)
    else:
        found = [
            f"{o}/{n}" if n else o
            for o, n in src.query(
                f"SELECT org, '' FROM {move_ch.quoted(database)}.org_retention FINAL "
                "WHERE org IN {orgs:Array(String)} AND retention_days > 0 UNION ALL "
                f"SELECT org, namespace FROM {move_ch.quoted(database)}.namespaces FINAL "
                "WHERE org IN {orgs:Array(String)} AND (retention_days > 0 OR warm_days > 0)",
                parameters={"orgs": orgs},
            ).result_rows
        ]
    if found:
        raise AbsorbRefused(
            "retention of their own: "
            + ", ".join(sorted(found)[:10])
            + ". This deployment's TTLs would expire their rows by its defaults before its "
            "reconcile installs those values: clear them on the source, or merge with "
            "`loom instance merge`"
        )


def _bucket_objects(
    src: Any, database: str, orgs: list[str], *, catalog: bool = True
) -> tuple[int, dict[str, str]]:
    """How many rows of the source's ClickHouse name objects it keeps in its bucket
    (document_object_store=s3), and the roots they sit under, each with one object a pass
    copies ('' for none). Only the catalog's rows (`absorb_objects.CH_COPIED`) name objects
    a pass copies, under the ClickHouse authority (`catalog`), each key's latest version
    read with FINAL as the copy reads it; an upload record can name an object the source
    deleted since, and is counted alone."""
    from server.cli import move_ch

    engines = dict(
        src.query(
            "SELECT name, engine FROM system.tables WHERE database = {db:String} "
            "AND name IN {tables:Array(String)}",
            parameters={"db": database, "tables": list(absorb_objects.CH_TABLES)},
        ).result_rows
    )
    count, roots = 0, dict[str, str]()
    for table in absorb_objects.CH_TABLES:
        copied = catalog and table in absorb_objects.CH_COPIED
        final = " FINAL" if copied and move_ch.collapses(str(engines.get(table, ""))) else ""
        for root, n, sample in src.query(
            f"SELECT {absorb_objects.CH_ROOT} AS root, count(), any(location) "
            f"FROM {move_ch.quoted(database)}.{move_ch.quoted(table)}{final} "
            "WHERE org IN {orgs:Array(String)} AND location != '' GROUP BY root",
            parameters={"orgs": orgs},
        ).result_rows:
            count += int(n)
            absorb_objects.sampled(roots, str(root), str(sample) if copied else "")
    return count, roots


def _check_bucket_objects(found: dict[str, tuple[int, dict[str, str]]], say: Say) -> None:
    """Refuse the objects the source keeps in its bucket that this deployment cannot copy
    (`absorb_objects`), or whose bucket its credentials do not read (one object a pass
    copies under each root); else say where they go. `found` holds `_bucket_objects` per
    source store: under the Postgres authority its Postgres rows name the originals a pass
    copies, and its context offloads."""
    from server.core import object_store as objects

    count = max((n for n, _ in found.values()), default=0)
    roots: dict[str, str] = {}
    for _, held in found.values():
        for root, sample in held.items():
            absorb_objects.sampled(roots, root, sample)
    if not count:
        return
    here = absorb_objects.here()
    if refused := absorb_objects.refusal(count, roots, here):
        raise AbsorbRefused(refused)
    assert here is not None
    unread = sorted(
        r for r, uri in roots.items() if uri and not objects.readable(objects.Location.parse(uri))
    )
    if unread:
        raise AbsorbRefused(
            f"this deployment's bucket credentials do not read the source's objects under "
            f"{', '.join(unread)}: grant them read access there, or merge with "
            "`loom instance merge`, which carries their bytes"
        )
    say(
        f"  {count:,} rows name objects under {', '.join(sorted(roots))}: each object the "
        f"catalog or the offloads name is copied into this deployment's bucket ({here.root}) "
        "before its row lands, and every row names its place there"
    )


def _serving(src: Any, database: str) -> list[str]:
    """The source's processes beating in its ClickHouse (`move_ch.live_processes`)."""
    from server.cli import move_ch
    from server.core.instances import live_window_s

    rows = move_ch.live_processes(src, database, live_window_s())
    return [f"{host} ({label})" for host, label, _ in rows]


def _plan(
    src: Any,
    source: Any,
    orgs: list[str],
    request: Request,
    resuming: bool,
    say: Say,
    *,
    sli: str | None,
    postgres: bool = False,
) -> None:
    """Print the rows each table brings, the SLI roll-up's (in `sli`) included, those a pass
    while the source serves leaves to the last run marked: the identity tables, and under the
    Postgres authority (`postgres`) the originals' tables too (`Absorb.after_copy`)."""
    from server.cli import consolidate_ch as cc
    from server.core.ch_names import TELEMETRY

    tables = cc.org_tables(src, source.database)
    late = set(absorb_objects.CH_TABLES) if postgres else set()
    say(f"absorb {', '.join(orgs)} from {source.describe}{' (resuming)' if resuming else ''}")
    total = 0
    if sli:
        # Copied first in each pass (`consolidate_ch.absorb_telemetry`).
        for name, table in cc.org_tables(src, sli).items():
            n, _ = cc.org_tally(src, sli, table, orgs, None)
            if n:
                total += n
                say(f"  {TELEMETRY}.{name}: {n:,} rows")
    for name in cc.ordered(tables, late):
        n, _ = cc.org_tally(src, source.database, tables[name], orgs, None)
        if n:
            total += n
            last = request.live and (name in cc.IDENTITY_LAST or name in late)
            say(f"  {name}: {n:,} rows{' (with the last run)' if last else ''}")
    say(f"  {total:,} rows in all")
    sealed = sorted(set(cc.sealed_columns()) & set(tables))
    if request.source_root is None:
        held = ", ".join(sealed)
        say(f"  stays behind without the source's sealing root: the credentials in {held}")
    say("  stays behind: tokens and sign-in sessions (people sign in again), crawl approvals,")
    say("  caches, leases, entity records (each comes back when its origin writes it again),")
    say("  and bots whose name another org holds here or that wield platform_admin; this")
    say("  deployment's audit verifier reports the windows the copied audit rows land in as")
    say("  late inserts; a copied row that names a document by a keyed hash (address_hmac)")
    say("  keeps the value the source's root secret made, so no document check here matches it:")
    say("  run the document checks the team needs on the source before the absorb")
    if request.live:
        say("  until the last run lands, use no token for these orgs here: each pass replaces")
        say("  their rows in the partitions it copies again, rows such a token wrote included")


def _root(path: Path | None) -> str | None:
    """The source's sealing root, from `--source-secret-file`."""
    if path is None:
        return None
    try:
        root = path.read_text().strip()
    except OSError as e:
        raise AbsorbRefused(f"--source-secret-file: {e}") from None
    if not root:
        raise AbsorbRefused(f"--source-secret-file: {path} is empty")
    return root


def _resealer(root: str | None) -> Any:
    if root is None:
        return None
    from server.core.secrets_at_rest import sealed_from

    return lambda purpose, enc: sealed_from(purpose, enc, root)


@dataclass(frozen=True)
class _Fence:
    """What keeps the source from serving what is served here now."""

    there: tuple[Any, str]  # the source's client, its database
    here: tuple[Any, str]  # this deployment's
    held_there: list[str]  # every org the source holds
    # Whether the source keeps its own org directory, as under the ClickHouse authority
    # (`org_admins.local`): under the Postgres authority nothing reads its ClickHouse copy.
    directory: bool
    say: Say = print

    def write(self, landed: dict[str, Any], orgs: list[str]) -> None:
        """The whole source when no org of it is left (it then refuses to start), else each
        absorbed org, which the source's own org directory suspends; it suspends them in the
        whole source's case too, before its record, so that a release serves none of them
        with auth on.
        An org left counts unless it is suspended there and held here, given by an earlier
        absorb: one suspended for another reason keeps its rows where they are served from,
        and an active one in its directory with no namespace yet counts too, unless its row
        is the one a start writes (`consolidate_ch.is_start_row`), which shows no use of it;
        under the Postgres authority the source has no directory, and every org it holds is
        absorbed. A rerun after a crash between the target's record and this finishes it. A
        rerun after the source was recorded `copied` judges the absorbed orgs as well, so
        one reactivated there (once deleted here, one deployment serving each org) keeps it
        serving, and fences it whole once no org is left, unless it was released since; a
        source this absorb fenced whole, or released since, stays as it is. Every deployment
        keys an absorb of a source alike. Another deployment's row under the key that reads
        `moved` is that deployment's fence, whenever it was written: both serve the orgs,
        and it is refused (`_Landing.refuse_taken_meanwhile` checks for it just before the
        landing). One that reads `released` or `copied` is fenced over when it was written
        before this absorb landed, and stays and is named when written after, that
        deployment's own. The two times are stamped by the hosts of two deployments, so
        their order holds while their clocks agree to within the time between the two
        writes."""
        from server.cli import consolidate_ch as cc

        (src, database), (dst, here_db), say = self.there, self.here, self.say
        written = _move_row(src, database, landed["move_id"], "source")
        if written is not None and not _same_absorb(written, landed):
            where, at = written["target"], written["updated_at"]
            if written["state"] == "moved":
                if pair := _rename(landed["move_id"]):
                    raise AbsorbRefused(
                        f"both this deployment and {where} absorbed {pair[0]} as {pair[1]}. "
                        f"Check both copies of {pair[1]} and keep it on one deployment"
                    )
                raise AbsorbRefused(
                    f"an absorb into {where} fenced the source at {iso_utc_ms(at)}, and this "
                    f"one landed here at {iso_utc_ms(landed['updated_at'])}: both deployments "
                    f"serve {', '.join(orgs)}, so keep them on one deployment, and delete them "
                    "on the other with org.delete"
                )
            if as_aware_utc(at) >= as_aware_utc(landed["updated_at"]):
                say(
                    f"  the source's row of this absorb names {where}, recorded "
                    f"{written['state']} at {iso_utc_ms(at)}, after this absorb landed: it is "
                    "left as it is"
                )
                return
            # Another deployment's absorb under this key, recorded before this one landed:
            # released since, or `copied` with orgs that deployment no longer holds. This
            # absorb fences the source for itself.
            written = None
        if written is not None and (
            written["state"] != "copied" or _released_since(src, database, written["updated_at"])
        ):
            return
        states = _directory_states(src, database) if self.directory else {}
        active = [
            o for o, row in states.items() if row["state"] == "active" and not cc.is_start_row(row)
        ]
        judged = [
            o
            for o in dict.fromkeys([*self.held_there, *active])
            if written is not None or o not in orgs
        ]
        # After a previous rename, the suspended org's copy lives under its new
        # name. Its old name here can belong to a different team.
        given = _given_orgs(dst, here_db, landed["move_id"], judged)
        left = [
            o
            for o in judged
            if states.get(o, {}).get("state", "active") == "active" or o not in given
        ]
        row = {**landed, "role": "source", "updated_at": datetime.now(UTC)}
        if not left:
            if self.directory:
                # So a release serves none of them where the source gates orgs on its
                # directory (auth on), and before the record: a rerun returns once the row
                # reads `moved`, so a crash after the record would leave them active for good.
                _suspend(src, database, orgs, states)
            _record_move(src, database, {**row, "state": "moved"}, say)
            say("✓ absorbed. The source now refuses to start: its orgs are served here")
        elif written is not None:
            say(
                f"  the source still serves {', '.join(left)}: run this again once they are "
                "deleted there, and it refuses to start"
            )
            return
        else:
            _suspend(src, database, orgs, states)
            _record_move(src, database, {**row, "state": "copied"}, say)
            say(
                f"✓ absorbed. The source still holds {', '.join(left)}. With auth on it serves "
                f"them and refuses {', '.join(orgs)}, suspended in its org directory: delete "
                "them there with org.delete once this deployment serves them. With auth off "
                f"nothing there holds {', '.join(orgs)} back: keep its servers stopped until its "
                "last org is absorbed"
            )
        say("  Each person signs in here again, and agents and bots take new tokens from here.")


def _given_orgs(dst: Any, database: str, move_id: str, judged: list[str]) -> set[str]:
    """Source names whose copies are held here. After A lands as B, a suspended
    B still on that source has no copy here unless it too landed under a new name."""
    from server.cli import consolidate_ch as cc

    if not judged:
        return set()
    prefix = _key_prefix(absorbs_here.deployment_of(move_id))
    claims = cc.begun_absorbs(dst, database, prefix)
    names: dict[str, str] = {}
    for move in _landed_rows(dst, database, prefix):
        key = move["move_id"]
        if pair := _rename(key):
            if pair[0] in judged:
                names[pair[0]] = pair[1]
        else:
            # A matching name alone could be a different team's org, or a live
            # copy whose cutover has yet to run. Only a landed claim counts.
            names.update({o: o for o in claims.get(key, []) if o in judged})
    held = cc.held_orgs(dst, database, list(names.values())) if names else {}
    return {o for o, name in names.items() if name in held}


def _same_absorb(source_row: dict[str, Any], landed: dict[str, Any]) -> bool:
    """Whether the source's row is this absorb's: the fence writes it from the row that
    landed here, so it names the same target and start. Every deployment keys an absorb of
    a source alike, so the key alone does not tell. ClickHouse answers a time naive and
    a first run's record holds an aware one, so both are compared as aware UTC."""
    return (source_row["target"], as_aware_utc(source_row["started_at"])) == (
        landed["target"],
        as_aware_utc(landed["started_at"]),
    )


def _move_row(client: Any, database: str, move_id: str, role: str) -> dict[str, Any] | None:
    """The absorb's record in `database`.deployment_moves for `role`, a whole row."""
    from server.cli import move_ch
    from server.identity.store.deployment_moves import MOVE_COLUMNS

    rows = client.query(
        f"SELECT {', '.join(MOVE_COLUMNS)} FROM {move_ch.quoted(database)}.deployment_moves FINAL "
        "WHERE move_id = {m:String} AND role = {r:String}",
        parameters={"m": move_id, "r": role},
    ).result_rows
    return dict(zip(MOVE_COLUMNS, rows[0], strict=True)) if rows else None


def _released_since(src: Any, database: str, since: datetime) -> bool:
    """Whether the source was released (`loom deployment move --release-source`) at or
    after `since`: an operator who took it back after an absorb keeps it serving."""
    from server.cli import move_ch

    rows = src.query(
        f"SELECT count() FROM {move_ch.quoted(database)}.deployment_moves FINAL "
        "WHERE role = 'source' AND state = 'released' AND updated_at >= {since:DateTime64(3)}",
        parameters={"since": since},
    ).result_rows
    return bool(rows and rows[0][0])


def _directory_states(src: Any, database: str) -> dict[str, dict[str, Any]]:
    """The source's own org directory, a whole row per org."""
    from server.auth.local_orgs import COLUMNS
    from server.cli import move_ch

    rows = src.query(
        f"SELECT {', '.join(COLUMNS)} FROM {move_ch.quoted(database)}.org_directory FINAL"
    ).result_rows
    return {r[0]: dict(zip(COLUMNS, r, strict=True)) for r in rows}


def _suspend(src: Any, database: str, orgs: list[str], rows: dict[str, dict[str, Any]]) -> None:
    """Suspend each absorbed org in the source's own directory, as a platform admin's
    org.update would: the next version of its row, or a first row for an org that served
    from its tokens' claim alone. Its processes refuse the org (403 ORG_SUSPENDED) and
    their workers take none of its items; nothing of it is deleted."""
    from server.auth.local_orgs import COLUMNS

    now = datetime.now(UTC)
    written = []
    for org in orgs:
        row = rows.get(org)
        if row is not None and row["state"] != "active":
            continue  # suspended already, or deleting: either is refused
        if row is None:
            row = {c: None for c in COLUMNS} | {
                "org": org,
                "display_name": org,
                "origin": "backfill",
                "request_hash": "",
                "owner_claim_sha256": "",
                "owner_claim_version": 0,
                "owner_email": "",
                "delete_requested_by": "",
                "delete_reason": "",
                "delete_receipt_sha256": "",
                "created_at": now,
                "version": 0,
            }
        written.append(
            {
                **row,
                "version": row["version"] + 1,
                "updated_at": now,
                "state": "suspended",
                "suspended_at": now,
            }
        )
    if written:
        src.insert(
            f"{database}.org_directory",
            [[w[c] for c in COLUMNS] for w in written],
            column_names=list(COLUMNS),
            settings={"async_insert": 0},
        )


def _forget_move(client: Any, database: str, move_id: str) -> None:
    """Delete an abandoned absorb's record in `database`.deployment_moves: it did not land,
    and a later absorb of the source would read it as begun."""
    from server.cli import move_ch

    client.command(
        f"DELETE FROM {move_ch.quoted(database)}.deployment_moves WHERE move_id = {{m:String}} "
        "AND role = 'target'",
        parameters={"m": move_id},
        settings={"lightweight_deletes_sync": 2},
    )


def _record_move(client: Any, database: str, row: dict[str, Any], say: Say = print) -> None:
    cols = list(row)
    client.insert(
        f"{database}.deployment_moves",
        [[row[c] for c in cols]],
        column_names=cols,
        settings={"async_insert": 0},
    )
    say(f"  recorded in {database}.deployment_moves ({row['role']})")
