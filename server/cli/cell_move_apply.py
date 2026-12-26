"""`loom cell move apply`: the flip of an org's move from the cell that holds it (C1) to
this cell (C2), after `precopy` has copied it (docs/architecture/cells.md, "Moving an
org"). C1 keeps its copy; `remove` deletes it later.

1. **Drain.** C1's row `held -> draining`, then a wait for every transaction that may have
   read `held`; a baseline pass copies every unit again, and the drain loop copies the
   rows C1's fence marks dirty while it waits for the org's knowledge jobs, open erasures
   and unfinished mutations at C1.
2. **Fence Postgres.** `draining -> moving`, and the same wait. The write pause starts.
3. **Delivery drain.** Every delivery and outbox row of the org at C1 has gone out.
4. **Fence ClickHouse.** A constraint on each `fenced` table of C1 refuses the org's
   inserts; once every server shows it, the inserts already running are waited for. A job,
   erasure or mutation that started meanwhile sends C1 back to `draining` (at most three
   times).
5. **Delta.** The marked rows' units, every ClickHouse unit whose fingerprint changed and
   the `window` tables. A ClickHouse unit is read only where its partition's part set is not
   the one recorded with it (`ch_differs`).
6. **Final check.** Nothing marked, nothing unrecorded, C1's and C2's fingerprints of every
   `fenced` unit equal the records, and nothing owed or running at C1; a difference is
   copied again (at most three times).
7. **Seal.** At least `LEDGER_CLOCK_MARGIN_S` after the last `moving` commit, C1's row
   `moving -> sealed` at seq s, the wait again, then every C1 reader row acknowledges s or
   is older than its own window: no C1 process serves the org any more.
8. **Last pass.** Mutations naming the org finish at C1 and its async inserts flush; every
   unit that changed, and the `revocation` tables, are copied again.
9. **Flip.** (a) The router's move `open -> flipping`, only while the org's directory row
   is `active`; the row is written into C2's `loom.orgs`. (b) C2's task stamps move above
   the org's copied ones. (c) One C2 transaction, once every C2 reader row acknowledges the
   org's registry row: C2's row `incoming -> held`, the org's cache generations bumped.
   This commit is the authority switch, and ends the write pause. Then C2's audit trail of
   the org gains an `org.move_in` row. (d) The router moves the placement to C2.
10. **C1.** C1's row `sealed -> moved`, naming C2 and the org's host there.

Before 9a a passed `--max-window` or a failed check lifts the run: C1's constraints
dropped, C1's row back to `held`, its dirty and claimed rows deleted, C2's verified units
and the move kept (exit 3). A failed call at 9a lifts only once the router answers that the
move is still `open`. A re-run of a crashed apply lifts what it finds before 9a and starts
again from the drain; from 9a on it finishes the flip, once C1's row reads `sealed` or
`moved`.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from server.cli import cell_attach_pg, cell_move
from server.cli import cell_move_copy as copy
from server.cli import cell_move_fence as fence
from server.cli import cell_move_inventory as inventory
from server.cli.cell_move import Blocked, Lifted, Refused
from server.core import org_move, org_registry, pg, pg_generations
from server.core.cell_ch import Refused as WaitRefused
from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S
from server.settings import settings

# How many times the ClickHouse fence and the final check try before the run lifts.
FENCE_TRIES = 3  # not a setting: a bound on retries
CHECK_TRIES = 3  # not a setting: a bound on retries
POLL_S = 1.0  # not a setting: a poll interval
# A line on stderr while 9c waits for C2's readers, at most this often.
WAITING_LINE_S = 30.0  # not a setting: an operator's line
# The cache kinds whose entries a C2 process may have filled for the org before the flip.
FLIP_GENERATIONS = ("blacklist", "collections", "grants", "groups", "namespaces")
MOVE_IN = "org.move_in"

# A ClickHouse unit: the table and one partition id.
Unit = tuple[copy.ChTable, str]


@dataclass(frozen=True)
class Limits:
    max_window: float
    drain_timeout: float
    wait: float


class Pause:
    """The write pause, from C1's `moving` commit to C2's `held` commit."""

    def __init__(self, limit: float) -> None:
        self.limit = limit
        self.started: float | None = None
        self.stopped: float | None = None

    def start(self) -> None:
        if self.started is None:
            self.started = time.monotonic()

    def stop(self) -> None:
        self.stopped = time.monotonic()

    def elapsed(self) -> float:
        if self.started is None:
            return 0.0
        return (self.stopped or time.monotonic()) - self.started

    def left(self) -> float:
        return float("inf") if self.started is None else self.limit - self.elapsed()

    def require(self, step: str) -> None:
        if self.left() <= 0:
            raise Lifted(f"the write pause reached --max-window ({self.limit:g} s) at {step}")


@dataclass
class Run:
    """One run of `apply`: both cells, the move it owns and what it copies."""

    cells: cell_move.Cells
    directory: cell_move.Directory
    ident: copy.Move
    limits: Limits
    pg_tables: list[copy.PgTable]
    pg_window: list[copy.PgTable]
    ch_tables: list[copy.ChTable]
    ch_window: list[copy.ChTable]
    fmt: str
    c1: fence.Side
    fenced: list[fence.Fenced]
    parts: copy.Parts
    pause: Pause
    passes: int = 0
    moving_at: float | None = None
    sealed_at: float | None = None

    @property
    def org(self) -> str:
        return self.ident.org

    @property
    def constraint(self) -> str:
        return fence.name(self.ident.move_id, self.ident.owner)

    def c1_databases(self) -> list[str]:
        return list(self.cells.databases()[0].values())

    def by_name(self) -> dict[str, copy.PgTable]:
        return {t.name: t for t in (*self.pg_tables, *self.pg_window)}


def note(line: str) -> None:
    print(f"loom cell move apply: {line}", file=sys.stderr, flush=True)


# --- Tenancy rows -------------------------------------------------------------------------


async def write_state(
    conn: Any,
    org: str,
    move_id: str,
    owner: str,
    frm: Iterable[str],
    to: str,
    sets: dict[str, Any] | None = None,
) -> int | None:
    """One compare-and-set of the org's row from a state of `frm` to `to` (and the columns
    of `sets`) under the move and its owner, by the writer contract of `loom.orgs`; the
    seq it took, None when the row read otherwise."""
    extra = "".join(f", {column} = ${n}" for n, column in enumerate(sets or {}, start=7))
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        seq = int(await conn.fetchval("SELECT nextval('loom.orgs_change_seq')"))
        status = await conn.execute(
            f"UPDATE loom.tenancy SET state = $3, change_seq = $1, state_at = now(){extra} "
            "WHERE org = $2 AND move_id = $4 AND owner = $5 AND state = ANY($6::text[])",
            seq,
            org,
            to,
            move_id,
            owner,
            list(frm),
            *(sets or {}).values(),
        )
    return seq if status == "UPDATE 1" else None


async def _row(conn: Any, org: str) -> Any:
    return await conn.fetchrow(
        "SELECT state, move_id, owner, peer_cell FROM loom.tenancy WHERE org = $1", org
    )


async def wait_out(run: Run, step: str) -> None:
    """Wait until no transaction of C1's database holds an xid or a snapshot from before
    now: each one that read the org's earlier state has ended. Lifts past `--wait`, and
    inside the window past `--max-window`, naming each backend waited on."""
    conn = run.cells.source_pg
    xmax = int(await conn.fetchval("SELECT pg_snapshot_xmax(pg_current_snapshot())::text"))
    seconds = min(run.limits.wait, run.pause.left())
    try:
        await cell_attach_pg.wait_transactions(conn, xmax, cell_attach_pg.Wait(seconds))
    except WaitRefused as e:
        named = ", ".join(r.subject for r in e.refusals)
        raise Lifted(f"{step}: C1's transactions did not end within --wait: {named}") from None


# --- Reads at C1 --------------------------------------------------------------------------


async def open_work(run: Run) -> tuple[list[str], list[str]]:
    """What the drain waits for at C1 (knowledge jobs, open erasures, unfinished mutations
    naming the org) and what blocks it (an abandoned or failed erasure)."""
    conn, org = run.cells.source_pg, run.org
    waits: list[str] = []
    blocks: list[str] = []
    jobs = int(
        await conn.fetchval(
            "SELECT count(*) FROM loom.knowledge_jobs WHERE org = $1 "
            "AND state IN ('pending', 'processing')",
            org,
        )
    )
    if jobs:
        waits.append(f"{jobs} knowledge jobs pending or processing")
    ledger = await conn.fetchrow(
        "SELECT count(*) FILTER (WHERE abandoned_at IS NULL) AS open, "
        "count(*) FILTER (WHERE abandoned_at IS NOT NULL) AS abandoned "
        "FROM loom.erasure_ledger WHERE org = $1 AND completed_at IS NULL",
        org,
    )
    if ledger["open"]:
        waits.append(f"{ledger['open']} erasures open in the Postgres ledger")
    if ledger["abandoned"]:
        blocks.append(
            f"{ledger['abandoned']} erasures abandoned: resume them with "
            "`loom erasure-re-verify --resume`"
        )
    rows = await run.cells.source_ch.query_all(
        "SELECT toString(status) AS status, count() AS n FROM "
        f"{run.cells.databases()[0]['loom']}.erasure_requests FINAL "
        "WHERE org = {org:String} AND status IN ('queued', 'in_progress', 'failed') "
        "GROUP BY status ORDER BY status",
        {"org": org},
    )
    for r in rows:
        if r["status"] == "failed":
            blocks.append(
                f"{r['n']} erasures failed: resume them with `loom erasure-re-verify --resume`"
            )
        else:
            waits.append(f"{r['n']} erasures {r['status']}")
    mutations = await fence.mutations(run.c1, run.c1_databases(), org)
    if mutations:
        waits.append(f"unfinished mutations naming the org: {', '.join(mutations[:5])}")
    return waits, blocks


# Each delivery table, the rows of the org it still owes, and how a parked one shows.
_OWED = (
    ("memory_deliveries", "NOT settled", "lease_until = 'infinity'"),
    ("knowledge_deliveries", "NOT settled", "lease_until = 'infinity'"),
    ("audit_outbox", "true", "due_at = 'infinity'"),
    ("task_outbox", "true", "lease_until = 'infinity'"),
    ("mirror_deliveries", "true", "lease_until = 'infinity'"),
    ("summary_deliveries", "lease_until + make_interval(secs => $2) > now()", "false"),
    ("content_deliveries", "lease_until + make_interval(secs => $2) > now()", "false"),
)


async def owed(run: Run) -> tuple[list[str], list[str]]:
    """The org's deliveries C1 still owes, and those parked, which an operator repairs."""
    conn = run.cells.source_pg
    waits: list[str] = []
    parked: list[str] = []
    for table, owes, is_parked in _OWED:
        args: list[Any] = [run.org]
        if "$2" in owes:
            args.append(pg.insert_bound_s())
        row = await conn.fetchrow(
            f"SELECT count(*) AS n, count(*) FILTER (WHERE {is_parked}) AS parked "
            f"FROM loom.{table} WHERE org = $1 AND {owes}",
            *args,
        )
        if row["parked"]:
            parked.append(f"{row['parked']} parked rows in loom.{table}")
        elif row["n"]:
            waits.append(f"{row['n']} rows owed in loom.{table}")
    return waits, parked


# --- Copies -------------------------------------------------------------------------------


async def _namespaces(conn: Any, table: copy.PgTable, org: str) -> set[str]:
    if not table.by_namespace:
        return {""}
    return set(await copy.pg_units(conn, table, org))


async def copy_pg(run: Run, table: copy.PgTable, namespaces: set[str] | None = None) -> int:
    """Copy the org's units of `table` (every unit either cell holds when `namespaces` is
    None), a unit C1 no longer holds emptied at C2."""
    cells = run.cells
    if namespaces is None:
        namespaces = await _namespaces(cells.source_pg, table, run.org) | await _namespaces(
            cells.target_pg, table, run.org
        )
    for namespace in sorted(namespaces):
        await copy.copy_pg_unit(
            cells.source_pg, cells.target_pg, run.ident, table, namespace, fmt=run.fmt
        )
    return len(namespaces)


async def _recorded(run: Run, table: str) -> dict[str, tuple[str, str]]:
    """The ClickHouse units of `table` recorded at C2: partition -> (fingerprint, parts)."""
    rows = await run.cells.target_pg.fetch(
        "SELECT partition_id, fingerprint, parts FROM loom.cell_move_units "
        "WHERE org = $1 AND move_id = $2 AND source_table = $3 AND namespace = '' "
        "AND unit = ''",
        run.org,
        run.ident.move_id,
        table,
    )
    return {str(r["partition_id"]): (str(r["fingerprint"]), str(r["parts"])) for r in rows}


async def _holding(client: Any, physical: str, org: str, partitions: set[str]) -> set[str]:
    """Which of `partitions` hold rows of the org."""
    if not partitions:
        return set()
    rows = await client.query_all(
        f"SELECT DISTINCT _partition_id AS p FROM {physical} WHERE org = {{org:String}} "
        "AND _partition_id IN {ps:Array(String)}",
        {"org": org, "ps": sorted(partitions)},
    )
    return {str(r["p"]) for r in rows}


async def ch_differs(run: Run, tables: list[copy.ChTable], *, target_too: bool) -> list[Unit]:
    """The ClickHouse units whose C1 fingerprint is not their record at C2 (with
    `target_too`, or whose C2 fingerprint is not), over every recorded unit and every other
    partition either cell holds the org in: (table, partition).

    A unit is read at a cell only when its partition's part set there is not the one
    recorded with it: an unchanged set holds the rows the record was read from. A unit read
    again and found equal to its record takes the part set read before it."""
    cells, org = run.cells, run.org
    out: list[Unit] = []
    for t in tables:
        recorded = await _recorded(run, t.name)
        c1_sets = await run.parts.at_source(t)
        c2_sets = await run.parts.at_target(t) if target_too else {}
        partitions = set(recorded)
        partitions |= await _holding(cells.source_ch, t.source, org, set(c1_sets) - partitions)
        if target_too:
            partitions |= await _holding(cells.target_ch, t.target, org, set(c2_sets) - partitions)
        for p in sorted(partitions):
            fingerprint, parts = recorded.get(p, ("", ""))
            c1, _, c2 = parts.partition("/")
            if c1 != c1_sets.get(p) or not fingerprint.startswith("f1:"):
                now = await copy.fingerprint(cells.source_ch, t, t.source, org, p)
                if fingerprint != f"f1:{now}":
                    out.append((t, p))
                    continue
                c1 = c1_sets.get(p, "")
            if target_too and c2 != c2_sets.get(p):
                now = await copy.fingerprint(cells.target_ch, t, t.target, org, p)
                if fingerprint != f"f1:{now}":
                    out.append((t, p))
                    continue
                c2 = c2_sets.get(p, "")
            if f"{c1}/{c2}" != parts:
                await copy.record_parts(
                    cells.target_pg, run.ident, t.name, p, fingerprint, f"{c1}/{c2}"
                )
    return out


async def copy_ch(run: Run, units: list[Unit]) -> int:
    cells = run.cells
    staged: dict[str, copy.ChTable] = {}
    for t, p in units:
        await copy.copy_ch_unit(
            cells.source_ch, cells.target_ch, cells.target_pg, run.ident, t, p, run.parts
        )
        staged[t.name] = t
    for t in staged.values():
        await copy.drop_staging(cells.target_ch, t)
    return len(units)


async def claim_marks(run: Run) -> list[tuple[str, dict[str, Any]]]:
    """Take every row C1's fence marked dirty for the move into this pass's claimed set,
    in one C1 transaction (a writer's mark of a key holds its row lock, so a claim waits
    for that writer's commit), and return every claimed key, earlier passes' included."""
    run.passes += 1
    conn = run.cells.source_pg
    async with conn.transaction():
        await conn.execute(
            "WITH c AS (DELETE FROM loom.cell_move_dirty WHERE move_id = $1 RETURNING tbl, pk) "
            "INSERT INTO loom.cell_move_claimed (move_id, pass, tbl, pk) "
            "SELECT $1, $2, tbl, pk FROM c ON CONFLICT (move_id, tbl, pk) "
            "DO UPDATE SET pass = EXCLUDED.pass",
            run.ident.move_id,
            run.passes,
        )
    rows = await conn.fetch(
        "SELECT tbl, pk FROM loom.cell_move_claimed WHERE move_id = $1", run.ident.move_id
    )
    return [
        (str(r["tbl"]), r["pk"] if isinstance(r["pk"], dict) else json.loads(r["pk"])) for r in rows
    ]


def units_of(
    run: Run, marks: Iterable[tuple[str, dict[str, Any]]], klasses: frozenset[str]
) -> dict[str, set[str] | None]:
    """The units of `klasses`' tables the marks fall in: table -> namespaces (None for
    every unit). A child's mark is its parent's unit; a mark of a table the move does not
    copy, or of another class, is dropped."""
    copied = run.by_name()
    out: dict[str, set[str] | None] = {}
    for tbl, pk in marks:
        entry = inventory.POSTGRES.get(tbl)
        if entry is None or entry.klass not in klasses:
            continue
        name = entry.parent or tbl
        table = copied.get(name)
        if table is None:
            continue
        if not table.by_namespace or "namespace" not in pk:
            out[name] = None
        elif name not in out:
            out[name] = {str(pk["namespace"])}
        elif (namespaces := out[name]) is not None:
            namespaces.add(str(pk["namespace"]))
    return out


async def dirty_pass(run: Run, klasses: frozenset[str]) -> int:
    """Copy the units of every claimed key of `klasses`' tables, then drop this pass's
    claimed rows: a key marked again since has a dirty row of its own."""
    marks = await claim_marks(run)
    copied = run.by_name()
    n = 0
    for name, namespaces in sorted(units_of(run, marks, klasses).items()):
        n += await copy_pg(run, copied[name], namespaces)
    await run.cells.source_pg.execute(
        "DELETE FROM loom.cell_move_claimed WHERE move_id = $1 AND pass <= $2",
        run.ident.move_id,
        run.passes,
    )
    return n


async def marks_left(run: Run, klasses: frozenset[str]) -> int:
    """How many of `klasses`' copied tables still hold a dirty or claimed key."""
    rows = await run.cells.source_pg.fetch(
        "SELECT tbl FROM loom.cell_move_dirty WHERE move_id = $1 "
        "UNION SELECT tbl FROM loom.cell_move_claimed WHERE move_id = $1",
        run.ident.move_id,
    )
    marks: list[tuple[str, dict[str, Any]]] = [(str(r["tbl"]), {}) for r in rows]
    return len(units_of(run, marks, klasses))


_FENCED = frozenset({"fenced", "window"})


async def unrecorded(run: Run) -> list[Unit]:
    """The ClickHouse units marked unrecorded at C2: a copy that did not finish."""
    rows = await run.cells.target_pg.fetch(
        "SELECT source_table, partition_id FROM loom.cell_move_units "
        "WHERE org = $1 AND move_id = $2 AND fingerprint = 'forgotten'",
        run.org,
        run.ident.move_id,
    )
    tables = {t.name: t for t in (*run.ch_tables, *run.ch_window)}
    return [
        (tables[r["source_table"]], str(r["partition_id"]))
        for r in rows
        if r["source_table"] in tables
    ]


# --- Lift ---------------------------------------------------------------------------------


async def lift(run: Run) -> None:
    """Give C1 the org back before the flip: its constraints dropped, its row `held`, the
    move's dirty and claimed rows deleted. C2's verified units and the move stay."""
    seconds = max(run.limits.wait, 60.0)
    await fence.drop(run.c1, run.c1_databases(), run.ident.move_id, seconds)
    conn = run.cells.source_pg
    await write_state(
        conn,
        run.org,
        run.ident.move_id,
        run.ident.owner,
        ("draining", "moving", "sealed"),
        org_move.HELD,
    )
    async with conn.transaction():
        for table in ("cell_move_dirty", "cell_move_claimed"):
            await conn.execute(f"DELETE FROM loom.{table} WHERE move_id = $1", run.ident.move_id)


# --- The steps ----------------------------------------------------------------------------


async def drain(run: Run) -> float:
    """Step 1: C1 `draining`, the wait, the baseline pass, then the loop until nothing is
    open at C1. Returns the last pass's seconds, the window's prediction."""
    conn = run.cells.source_pg
    seq = await write_state(
        conn, run.org, run.ident.move_id, run.ident.owner, (org_move.HELD,), "draining"
    )
    if seq is None:
        raise Refused(f"C1's row of {run.org!r} changed under the run; run `apply` again")
    await wait_out(run, "the drain's fence")
    for t in run.pg_tables:
        await copy_pg(run, t)
    await copy_ch(run, await ch_differs(run, run.ch_tables, target_too=False))
    return await drain_loop(run)


async def drain_loop(run: Run) -> float:
    """Copy the marked units and the changed ClickHouse units until nothing is open at C1,
    for at most `--drain-timeout`. Returns the last pass's seconds."""
    deadline = time.monotonic() + run.limits.drain_timeout
    while True:
        waits, blocks = await open_work(run)
        if blocks:
            raise Blocked("; ".join(blocks))
        started = time.monotonic()
        await dirty_pass(run, inventory.PRECOPIED | _FENCED)
        await copy_ch(run, await ch_differs(run, run.ch_tables, target_too=False))
        last = time.monotonic() - started
        if not waits:
            return last
        if time.monotonic() >= deadline:
            raise Blocked(f"past --drain-timeout, still open at C1: {'; '.join(waits)}")
        note(f"draining: {'; '.join(waits)}")
        await asyncio.sleep(POLL_S)


async def fence_postgres(run: Run) -> None:
    """Step 2: C1 `moving`, then the wait; the write pause starts."""
    conn = run.cells.source_pg
    seq = await write_state(
        conn, run.org, run.ident.move_id, run.ident.owner, ("draining",), "moving"
    )
    if seq is None:
        raise Lifted(f"C1's row of {run.org!r} is no longer draining under this run")
    run.pause.start()
    run.moving_at = time.monotonic()
    await wait_out(run, "the Postgres fence")


async def drain_deliveries(run: Run) -> None:
    """Step 3: every delivery and outbox row of the org at C1 has gone out."""
    while True:
        waits, parked = await owed(run)
        if parked:
            raise Blocked(f"C1 holds parked deliveries of the org: {'; '.join(parked)}")
        if not waits:
            return
        run.pause.require(f"the delivery drain ({'; '.join(waits)})")
        await asyncio.sleep(POLL_S)


async def fence_clickhouse(run: Run) -> bool:
    """Step 4: the constraints, proved on every server, then the inserts already running
    waited for and the replicas synced. False when a job, an erasure or a mutation started
    meanwhile: C1 goes back to `draining`."""
    await fence.add(run.c1, run.fenced, run.constraint, run.org)
    try:
        await fence.prove(run.c1, run.fenced, run.constraint, run.pause.left())
        await fence.settle(run.c1, run.pause.left())
        await fence.sync(run.c1, run.fenced, run.pause.left())
    except fence.FenceFailed as e:
        raise Lifted(f"the ClickHouse fence: {e}") from None
    waits, blocks = await open_work(run)
    if blocks:
        raise Blocked("; ".join(blocks))
    if not waits:
        return True
    note(f"back to draining: {'; '.join(waits)}")
    await fence.drop(run.c1, run.c1_databases(), run.ident.move_id, run.pause.left())
    seq = await write_state(
        run.cells.source_pg, run.org, run.ident.move_id, run.ident.owner, ("moving",), "draining"
    )
    if seq is None:
        raise Lifted(f"C1's row of {run.org!r} is no longer moving under this run")
    return False


async def delta(run: Run) -> None:
    """Step 5: the marked units, the changed ClickHouse units and the `window` tables."""
    await dirty_pass(run, inventory.PRECOPIED | _FENCED)
    for t in run.pg_window:
        await copy_pg(run, t)
    await copy_ch(run, await ch_differs(run, [*run.ch_tables, *run.ch_window], target_too=False))


async def final_check(run: Run) -> None:
    """Step 6, repeated after a copy of what differed, at most `CHECK_TRIES` times."""
    for _ in range(CHECK_TRIES):
        waits, blocks = await open_work(run)
        owes, parked = await owed(run)
        if blocks or parked:
            raise Blocked("; ".join([*blocks, *parked]))
        if waits or owes:
            raise Lifted(f"the final check found work at C1: {'; '.join([*waits, *owes])}")
        fenced = [t for t in run.ch_tables if inventory.CLICKHOUSE[t.name].klass == "fenced"]
        differ = await ch_differs(run, [*fenced, *run.ch_window], target_too=True)
        # An unrecorded unit of these tables also differs: each is copied once.
        units = list(dict.fromkeys([*differ, *await unrecorded(run)]))
        marked = await marks_left(run, _FENCED)
        if not units and not marked:
            return
        run.pause.require("the final check")
        note(f"the final check copies again {len(units)} units and {marked} marked tables")
        await dirty_pass(run, _FENCED)
        await copy_ch(run, units)
    raise Lifted(f"the final check still differed after {CHECK_TRIES} copies")


async def seal(run: Run) -> int:
    """Step 7: C1 `sealed`, the wait, then every C1 reader acknowledges the seal or ages
    past its window. Returns the seal's seq."""
    if run.moving_at is not None:
        margin = run.moving_at + LEDGER_CLOCK_MARGIN_S - time.monotonic()
        if margin > run.pause.left():
            raise Lifted("the seal's clock margin would pass --max-window")
        if margin > 0:
            await asyncio.sleep(margin)
    conn = run.cells.source_pg
    seq = await write_state(
        conn, run.org, run.ident.move_id, run.ident.owner, ("moving",), "sealed"
    )
    if seq is None:
        raise Lifted(f"C1's row of {run.org!r} is no longer moving under this run")
    run.sealed_at = time.monotonic()
    await wait_out(run, "the seal")
    while waiting := await org_registry.unacknowledged(conn, seq):
        earlier = [w.participant for w in waiting if w.window_s is None]
        if earlier:
            raise Lifted(
                f"C1 processes of a build before migration {org_move.READER_MIGRATION} "
                f"read its rows: {', '.join(earlier)}"
            )
        longest = max((w.window_s or 0.0) - w.age_s for w in waiting)
        if longest > run.pause.left():
            names = ", ".join(w.participant for w in waiting)
            raise Lifted(
                f"C1 processes have not acknowledged the seal and would hold it past "
                f"--max-window: {names}"
            )
        await asyncio.sleep(POLL_S)
    return seq


async def last_pass(run: Run) -> None:
    """Step 8: no C1 process writes the org now, so once its mutations have run and its
    async inserts have flushed, a copy of whatever changed is final."""
    while pending := await fence.mutations(run.c1, run.c1_databases(), run.org):
        run.pause.require(f"the last pass ({len(pending)} mutations naming the org at C1)")
        await asyncio.sleep(POLL_S)
    await run.cells.source_ch.execute(f"SYSTEM FLUSH ASYNC INSERT QUEUE{run.c1.on_cluster()}")
    try:
        await fence.sync(run.c1, run.fenced, run.pause.left())
    except Exception as e:  # noqa: BLE001 — a replica that cannot sync lifts the run
        raise Lifted(f"the last pass could not sync C1's replicas: {e}") from None
    await dirty_pass(run, inventory.PRECOPIED | _FENCED)
    for t in run.pg_tables:
        if inventory.POSTGRES[t.name].klass == "revocation":
            await copy_pg(run, t)
    tables = [*run.ch_tables, *run.ch_window]
    await copy_ch(run, await ch_differs(run, tables, target_too=True))
    while units := await unrecorded(run):
        run.pause.require("the last pass's unrecorded units")
        await copy_ch(run, units)


async def flip(run: Run, flipping: dict[str, Any]) -> dict[str, Any]:
    """Steps 9a (after the router's flip), 9b, 9c, the anchor, 9d and 10, each one a
    re-run finds done or does again, once C1 no longer serves the org."""
    await require_sealed(run)
    await write_registry(run, flipping["org_row"])
    await raise_task_seq(run)
    switched = await switch(run.cells, run.ident)
    run.pause.stop()
    await move_in(run.cells, run.ident)
    flipped = await run.directory.call(
        "POST", f"/{run.ident.move_id}/flipped", {"owner": run.ident.owner}
    )
    await moved(run.cells, run.ident, flipping["peer_host"])
    return {"switched": switched, "state": flipped["state"]}


async def require_sealed(run: Run) -> None:
    """C1's row is `sealed` or `moved` under the move: no C1 process serves the org. After
    the router's flip any other row is a fault the run must not build on, since C2 would
    then serve the org beside C1."""
    found = await _row(run.cells.source_pg, run.org)
    if (
        found is None
        or found["move_id"] != run.ident.move_id
        or found["state"] not in ("sealed", "moved")
    ):
        state = "no row" if found is None else f"{found['state']} under {found['move_id']}"
        raise Blocked(
            f"C1's row of {run.org!r} is {state}, not sealed by this move, while the router's "
            "move is flipping: C1 may serve the org, so C2 does not take it; "
            "`loom cell move abort` ends the move"
        )


async def write_registry(run: Run, org_row: dict[str, Any]) -> None:
    """9a at C2: the org's directory row, as the router answered the flip, written into
    C2's `loom.orgs` under C2's row lock, so an abort that took C2's row first leaves no
    registry row behind it. Nothing once 9c has committed. The seq lock comes first, as
    every writer of a tenancy row takes it before the row's lock."""
    from server.identity.store import org_replica

    conn, org = run.cells.target_pg, run.org
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
        found = await conn.fetchrow(
            "SELECT state, move_id, owner FROM loom.tenancy WHERE org = $1 FOR UPDATE", org
        )
        if found is not None and found["move_id"] == run.ident.move_id:
            if found["state"] == org_move.HELD:
                return
            if found["state"] == "incoming" and found["owner"] == run.ident.owner:
                await org_replica.write_rows(conn, [org_replica.stored(org_row)])
                return
        raise Blocked(
            f"C2's row of {org!r} is no longer `incoming` under this run: an abort or "
            "another run took it; read `loom cell move status`"
        )


async def raise_task_seq(run: Run) -> None:
    """9b: C2's task stamps above every copied version and event seq of the org."""
    from server.tasks.store import pg_tasks

    floor = int(
        await run.cells.target_pg.fetchval(
            "SELECT coalesce(max(version), 0) FROM loom.tasks WHERE org = $1", run.org
        )
    )
    events = await run.cells.target_ch.query_all(
        f"SELECT max(seq) AS s FROM {run.cells.databases()[1]['loom']}.task_events "
        "WHERE org = {org:String}",
        {"org": run.org},
    )
    if events and events[0]["s"] is not None:
        floor = max(floor, int(events[0]["s"]))
    await run.cells.target_pg.fetchval(pg_tasks.RAISE_SEQ, floor)


async def switch(
    cells: cell_move.Cells, ident: copy.Move, frm: tuple[str, ...] = ("incoming",)
) -> bool:
    """9c: one C2 transaction, once every C2 reader row acknowledges the org's registry
    row: C2's row `held` from a state of `frm`, the org's cache generations bumped. False
    when a re-run finds it done."""
    conn, org = cells.target_pg, ident.org
    found = await _row(conn, org)
    if found["state"] == org_move.HELD and found["move_id"] == ident.move_id:
        return False
    said = 0.0
    while True:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", org_registry.ORGS_SEQ_LOCK)
            seq_of_org = await conn.fetchval("SELECT change_seq FROM loom.orgs WHERE org = $1", org)
            if seq_of_org is None:
                raise Blocked(f"C2's loom.orgs holds no row of {org!r} after the flip's write")
            waiting = await org_registry.unacknowledged(conn, int(seq_of_org))
            if not waiting:
                seq = int(await conn.fetchval("SELECT nextval('loom.orgs_change_seq')"))
                status = await conn.execute(
                    "UPDATE loom.tenancy SET state = 'held', peer_cell = $3, peer_host = NULL, "
                    "source_residue = true, change_seq = $1, state_at = now() "
                    "WHERE org = $2 AND state = ANY($6::text[]) AND move_id = $4 AND owner = $5",
                    seq,
                    org,
                    str(cells.source.cell),
                    ident.move_id,
                    ident.owner,
                    list(frm),
                )
                if status != "UPDATE 1":
                    raise Blocked(
                        f"C2's row of {org!r} is no longer {' or '.join(frm)} under this run: an "
                        "abort or another run took it; read `loom cell move status`"
                    )
                notices = await pg_generations.bump(conn, org, FLIP_GENERATIONS)
                break
        if time.monotonic() - said >= WAITING_LINE_S:
            names = ", ".join(w.participant for w in waiting)
            note(f"the flip waits for C2 processes to read the org's registry row: {names}")
            said = time.monotonic()
        await asyncio.sleep(POLL_S)
    await pg_generations.notify(notices)
    return True


async def move_in(cells: cell_move.Cells, ident: copy.Move) -> None:
    """An `org.move_in` row in C2's audit trail of the org, naming the move and C1, written
    once."""
    from server.observability import audit

    loom_db = cells.databases()[1]["loom"]
    found = await cells.target_ch.query_all(
        f"SELECT count() AS n FROM {loom_db}.audit_log WHERE org = {{org:String}} "
        "AND event_type = {e:String} AND request_id = {m:String}",
        {"org": ident.org, "e": MOVE_IN, "m": ident.move_id},
    )
    if found and int(found[0]["n"]):
        return
    await audit.emit_strict(
        MOVE_IN,
        org=ident.org,
        namespace="-",
        actor=f"cli:cell move {ident.move_id}",
        subject={"move_id": ident.move_id, "from_cell": str(cells.source.cell)},
        request_id=ident.move_id,
        ch=cells.target_ch,
    )


async def moved(
    cells: cell_move.Cells, ident: copy.Move, peer_host: str, frm: tuple[str, ...] = ("sealed",)
) -> None:
    """10: C1's row from a state of `frm` to `moved`, naming C2 and the org's host there;
    Blocked when the row is neither of `frm` nor already `moved` under the move."""
    seq = await write_state(
        cells.source_pg,
        ident.org,
        ident.move_id,
        ident.owner,
        frm,
        "moved",
        {"peer_cell": settings.cell, "peer_host": peer_host},
    )
    if seq is None:
        found = await _row(cells.source_pg, ident.org)
        if found is None or found["move_id"] != ident.move_id or found["state"] != "moved":
            state = "no row" if found is None else f"{found['state']} under {found['move_id']}"
            raise Blocked(
                f"the org flipped to C2, but C1's row of {ident.org!r} is {state}, not sealed "
                "by this move: C1 may serve it beside C2 until an operator settles that row"
            )


# --- The command --------------------------------------------------------------------------


async def prepare(
    cells: cell_move.Cells, directory: cell_move.Directory, ident: copy.Move, limits: Limits
) -> Run:
    checked = await cell_move.check_versions(cells)
    pg_tables, ch_tables = await cell_move.tables(cells)
    pg_window, ch_window = await cell_move.tables(cells, frozenset({"window"}))
    c1 = await fence.side(cells.source_ch, str(cells.source.ch_cluster or ""))
    c2 = await fence.side(cells.target_ch, str(settings.ch_cluster or ""))
    fenced = [n for n, t in inventory.CLICKHOUSE.items() if t.klass == "fenced"]
    return Run(
        cells=cells,
        directory=directory,
        ident=ident,
        limits=limits,
        pg_tables=pg_tables,
        pg_window=pg_window,
        ch_tables=ch_tables,
        ch_window=ch_window,
        fmt=checked["pg_format"],
        c1=c1,
        fenced=await fence.tables(c1, fenced, cells.databases()[0]),
        parts=copy.Parts(c1, c2, cells.databases()),
        pause=Pause(limits.max_window),
    )


async def _readers_refusal(conn: Any, seq: int) -> str:
    """Why the seal would wait past a window: a C1 process that has not acknowledged the
    move's last change and is younger than its window."""
    waiting = await org_registry.unacknowledged(conn, seq)
    if not waiting:
        return ""
    named = ", ".join(
        f"{w.participant} (an earlier build)"
        if w.window_s is None
        else f"{w.participant} (ages out in {max(0.0, w.window_s - w.age_s):.0f} s)"
        for w in waiting
    )
    return f"C1 processes have not read the move's last change: {named}"


# Above any seq a reader row acknowledges.
_EVERY_SEQ = 2**63 - 1


async def _earlier_builds(conn: Any) -> str:
    """Why C2's switch (9c) would wait up to a day with the org served by neither cell: a C2
    process of a build that writes no window read the registry within `READER_ROW_DAYS`, and
    the switch counts its row until then."""
    waiting = await org_registry.unacknowledged(conn, _EVERY_SEQ)
    earlier = [w.participant for w in waiting if w.window_s is None]
    if not earlier:
        return ""
    return (
        f"processes of this cell of a build before migration {org_move.READER_MIGRATION} "
        f"read its registry within {org_registry.READER_ROW_DAYS} day, and the flip would "
        f"wait on them: {', '.join(earlier)}"
    )


async def to_the_flip(run: Run, seq_before: int) -> None:
    """Steps 1 to 8: everything before the router's flip, each failure lifted by `apply`."""
    cells, org = run.cells, run.org
    if (await _row(cells.source_pg, org))["state"] != org_move.HELD:
        note("lifting what an earlier run left at C1")
        await lift(run)
    found = await run.directory.call("GET", f"/{run.ident.move_id}/org")
    if found["org_row"]["state"] != "active":
        raise Refused(f"org {org!r} is {found['org_row']['state']}: only an active org moves")
    if reason := await _readers_refusal(cells.source_pg, seq_before):
        raise Refused(reason)
    if reason := await _earlier_builds(cells.target_pg):
        raise Refused(reason)
    last = await drain(run)
    predicted = last + LEDGER_CLOCK_MARGIN_S
    if predicted > run.limits.max_window:
        raise Lifted(
            f"the window's prediction ({predicted:.0f} s) is past --max-window "
            f"({run.limits.max_window:g} s): run `precopy` again, or raise --max-window"
        )
    for fences in range(1, FENCE_TRIES + 1):
        await fence_postgres(run)
        await drain_deliveries(run)
        if await fence_clickhouse(run):
            break
        if fences == FENCE_TRIES:
            raise Lifted(f"jobs or erasures kept starting at C1 through {FENCE_TRIES} fences")
        run.pause = Pause(run.limits.max_window)
        await drain_loop(run)
    await delta(run)
    if blockers := await cell_move.blockers(cells, org):
        raise Blocked("; ".join(blockers))
    await final_check(run)
    try:
        await cell_move.check_versions(cells)
    except Refused as e:
        raise Lifted(str(e)) from None
    await seal(run)
    await last_pass(run)
    run.pause.require("the flip")


async def start_flip(run: Run) -> dict[str, Any]:
    """9a at the router: the move `open -> flipping`. A refusal lifts the run. Any other
    failure lifts it only once the router answers that the move is still `open`: the call
    may have committed the flip, after which C1 stays sealed and a re-run finishes it."""
    move_id = run.ident.move_id
    try:
        return dict(
            await run.directory.call("POST", f"/{move_id}/flipping", {"owner": run.ident.owner})
        )
    except Refused as e:
        await _lift_after_failure(run)
        raise Lifted(f"the flip was refused: {e}") from None
    except Exception as e:
        try:
            state = (await run.directory.call("GET", f"/{move_id}"))["state"]
        except Exception as read:  # noqa: BLE001 — unread, the flip may have committed
            note(f"the move could not be read after the flip's call failed ({read})")
            state = "unknown"
        if state != "open":
            note(f"the router's move is {state}, so C1 is not lifted")
            raise
        await _lift_after_failure(run)
        raise Lifted(f"the flip's call failed ({e}) and the router holds the move open") from e


async def apply(
    cells: cell_move.Cells, directory: cell_move.Directory, org: str, limits: Limits
) -> dict[str, Any]:
    owner = cell_move.new_owner("run")
    found = await directory.unfinished(org)
    if found is None:
        raise Refused(f"org {org!r} has no unfinished move: run `precopy` first")
    if (found["from_cell"], found["to_cell"]) != (cells.source.cell, settings.cell):
        raise Refused(f"move {found['move_id']} of {org!r} is not from the source to here")
    before = await cells.source_pg.fetchval(
        "SELECT change_seq FROM loom.tenancy WHERE org = $1", org
    )
    taken = await cell_move.claim(cells, directory, found, owner)
    ident = copy.Move(taken["move_id"], owner["owner"], org)
    await cell_move.own_rows(cells, ident, taken)
    run = await prepare(cells, directory, ident, limits)
    result: dict[str, Any] = {"org": org, "move_id": ident.move_id, "owner": ident.owner}
    if taken["state"] == "flipped":
        info = await directory.call("GET", f"/{ident.move_id}/org")
        await moved(cells, ident, info["peer_host"])
        return {**result, "state": "flipped"}
    if taken["state"] == "open":
        try:
            await to_the_flip(run, int(before or 0))
        except Exception:
            await _lift_after_failure(run)
            raise
        flipping = await start_flip(run)
    else:
        flipping = await directory.call(
            "POST", f"/{ident.move_id}/flipping", {"owner": ident.owner}
        )
    done = await flip(run, flipping)
    if run.pause.started is not None and run.sealed_at is not None:
        result["write_pause_s"] = round(run.pause.elapsed(), 3)
        result["read_pause_s"] = round((run.pause.stopped or 0.0) - run.sealed_at, 3)
    return {**result, **done, "passes": run.passes}


async def _lift_after_failure(run: Run) -> None:
    """Any failure before 9a gives C1 the org back; the failure itself is what exits."""
    try:
        await lift(run)
    except Exception as e:  # noqa: BLE001 — the run's own failure is the one reported
        note(f"lifting failed too ({e}): run `apply` again, which lifts first, or `abort`")
