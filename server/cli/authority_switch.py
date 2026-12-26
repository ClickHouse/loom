"""`loom authority switch`: the offline switch of a stopped deployment from the ClickHouse
memory authority to Postgres (docs/architecture/authority-migration.md, "The offline
switch"), which `loom deployment move --to-postgres` runs.

No process of the deployment runs, so nothing writes while it copies and it needs none of
the online migration's fencing: no ClickHouse user of its own, no user swap. In order:

1. checks: the settings the mover checks, no live process, no erasure that will still run,
   no org of the deployment's own directory suspended or being deleted, and none deleted
   unless `--forget-deleted-orgs`, no unfinished ingestion job, no TTL on the memory
   tables; it waits out the copied tables' mutations;
2. binds the Postgres to the deployment and marks the copy in ClickHouse, as a first
   pre-copy pass does (`authority_mover.bind_postgres`, `authority_mover.mark`), under the
   mover's pass lock, which it holds through step 4 (`authority_mover.pass_lock`);
3. freezes: ClickHouse records `migrating` one epoch up, so a process that starts refuses;
4. copies each scope's memory heads and journal floor, document heads and dataset catalog
   rows, and each org's refusals, each unit verified (`authority_mover.precopy`), until a
   pass leaves none for the next;
5. in one Postgres transaction: the unexpired idempotency answers and the erasure ledger's
   ended requests; each namespace's generation at its journal floor, and the floor's time
   at the switch; the authority record `postgres` two epochs up; the mover's tables
   emptied;
6. ClickHouse records `postgres` at that epoch.

A run cut off anywhere is run again: before 5 it binds and copies again (each pass copies
only the scopes that changed), after 5 it writes 6 alone. The Postgres authority's first
boot steps (`boot.carry_moved_queues`) then run under `loom migrate`.

`--abort` undoes a switch Postgres has not taken: under the pass lock, it moves the epoch
Postgres records to the one above the freeze and commits, then records `clickhouse` at that
epoch in ClickHouse. Step 5 locks the same record and refuses unless it holds the epoch its
run bound, so of an abort and a step 5 beside it only the first to commit writes."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from server.cli._ch import connect_declared, disconnect, writes
from server.cli._proc import run_interruptible

if TYPE_CHECKING:
    from server.core.authority_copy import Marker

# Rows read from ClickHouse and written to Postgres at a time.
PAGE = 1000
# Pre-copy passes before the switch gives up on a scope left for the next pass.
_PASSES = 5
# The tables step 5 reads, whose mutations it waits out; each pre-copy pass waits out
# those of the tables it reads.
SWITCHED = ("idempotency", "erasure_requests")
# Step 5's Postgres tables, which nothing else writes before the switch: each must be
# empty when it starts.
_FILLED = ("idempotency", "erasure_ledger", "scope_generations")


def add_parser(asub: Any) -> None:
    p = asub.add_parser(
        "switch",
        help="Switch a stopped deployment's memory authority from ClickHouse to the "
        "Postgres LOOM_PG_DSN names, copying what Postgres holds; run with "
        "LOOM_STORAGE_AUTHORITY=clickhouse. `loom deployment move --to-postgres` runs it.",
    )
    p.add_argument("--threads", type=int, default=4, help="ClickHouse read threads (default 4)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="switch; without it the checks run and nothing is written",
    )
    mode.add_argument(
        "--abort",
        action="store_true",
        help="undo a switch Postgres has not taken: ClickHouse records its own authority "
        "again, one epoch up, and the deployment serves on it; the copy stays marked, so its "
        "erasures, redactions and purges need LOOM_PG_DSN until `loom authority migrate "
        "--abort` empties it",
    )
    p.add_argument(
        FORGET_DELETED,
        action="store_true",
        help="switch although this deployment deleted orgs, whose refusal the Postgres authority "
        "does not keep: an unexpired token of one serves again, so revoke those first "
        "(loom revoke-token)",
    )
    p.set_defaults(func=_cmd_switch)


class Refused(Exception):
    """A precondition of the switch does not hold: nothing more is written."""


def _cmd_switch(args: argparse.Namespace) -> int:
    """A maintenance step, as `loom migrate` is: no process of the deployment runs, and
    this one enrolls no provider participant, whose retirement checks the recorded
    authority against the configured one; the switch changes the first."""
    from server.cli import authority_mover as mover
    from server.core.ch import get_client
    from server.core.ch_writes import QuorumUnseen

    async def _go() -> int:
        ch = get_client()
        await connect_declared(ch, org_free=writes("copies every org's memory into Postgres"))
        try:
            if args.abort:
                return await abort(ch)
            return await switch(
                ch, args.threads, apply=args.apply, forget_deleted=args.forget_deleted_orgs
            )
        finally:
            await disconnect(ch)

    try:
        if args.abort and args.forget_deleted_orgs:
            raise Refused(
                f"{FORGET_DELETED} goes with a switch, not with --abort, which undoes one"
            )
        return run_interruptible(_go())
    except (Refused, mover.Refused, QuorumUnseen) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1


# ---- checks ------------------------------------------------------------------------------


async def check_stopped(ch: Any) -> None:
    from server.core import instances

    live = await instances.read_live(ch, all_deployments=True)
    if live:
        names = ", ".join(sorted(str(r["label"] or r["instance_id"]) for r in live))
        raise Refused(f"processes of this deployment still run: {names}; stop every one first")


async def check_erasures_ended(ch: Any) -> None:
    """No erasure will still run: the first boot steps leave out the scopes of the ones
    the Postgres ledger holds open, and only an ended one is copied."""
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
    from server.erasure.store.ledger import LIVE_LEDGER

    row = await ch.query_one(
        "SELECT count() AS n FROM loom.erasure_requests FINAL WHERE "
        + LIVE_LEDGER
        + " AND NOT (status = 'completed' OR (status = 'failed' "
        "AND startsWith(failure_reason, {abandoned:String})))",
        params={"abandoned": ABANDONED_REASON_PREFIX},
    )
    if row and int(row["n"]):
        raise Refused(
            f"erasures still to run: {row['n']}; start the deployment until they end "
            "(`loom erasure status`), then stop it and switch"
        )


# The orgs of the deployment's own directory that are not active. Nothing reads that
# directory under the Postgres authority with no router (`org_admins.local`), so each
# would serve again: one a platform admin suspended or deleted, or one an absorb gave to
# another deployment, beside the deployment that serves it now. Loom keeps no list of the
# tokens it minted, so a deleted org's tombstone, kept for good, is forgotten only when the
# operator says its tokens are revoked (`FORGET_DELETED`).
UNSETTLED_ORGS = (
    "SELECT org, state FROM {database}.org_directory FINAL WHERE state != 'active' ORDER BY org"
)
FORGET_DELETED = "--forget-deleted-orgs"


# The orgs a refusal names; it counts the rest.
_NAMED = 10


def _listed(rows: Sequence[tuple[Any, Any]]) -> str:
    listed = ", ".join(f"{org} ({state})" for org, state in rows[:_NAMED])
    if len(rows) > _NAMED:
        listed += f" and {len(rows) - _NAMED} more (org.list with a state)"
    return listed


def unsettled_refusal(
    rows: Sequence[tuple[Any, Any]], then: str, *, forget_deleted: bool
) -> str | None:
    """Why the switch waits for the orgs `rows` (`UNSETTLED_ORGS`), with `then` the step
    that follows once they are settled; None when there are none, or when the only ones
    are deleted and `forget_deleted`. The org ops that settle them run with auth on alone,
    and an org an absorb gave away is served elsewhere, so it is reactivated only once
    that deployment no longer serves it. A deleted org is settled for good, and only its
    tokens could serve again."""
    held = [(org, state) for org, state in rows if state != "deleted"]
    if held:
        return (
            f"this deployment's org directory holds {_listed(held)}, which the Postgres "
            "authority does not read, so each would serve again. With auth on, delete each "
            "suspended org with org.delete, or reactivate it with org.update only when no "
            "other deployment serves it (one an absorb gave away is served there), and serve "
            f"the deployment until each deleting one reads deleted (org.get); then {then}"
        )
    deleted = [(org, state) for org, state in rows if state == "deleted"]
    if not deleted or forget_deleted:
        return None
    return (
        f"this deployment's org directory holds {_listed(deleted)}, whose refusal the "
        "Postgres authority does not keep: a token of one that has not expired would serve "
        "again, and Loom keeps no list of the tokens it minted. Revoke them (loom "
        f"revoke-token), then {then} with {FORGET_DELETED}"
    )


async def check_directory_settled(ch: Any, *, forget_deleted: bool) -> None:
    """No org of the deployment's own directory is suspended or being deleted, nor deleted
    unless `forget_deleted` (`UNSETTLED_ORGS`); a router's cell keeps its directory in the
    router's Postgres."""
    from server.settings import settings

    if settings.cell:
        return
    rows = await ch.query_all(UNSETTLED_ORGS.format(database="loom"))
    named = [(r["org"], r["state"]) for r in rows]
    if refusal := unsettled_refusal(named, "switch", forget_deleted=forget_deleted):
        raise Refused(refusal)


async def wait_for_mutations(ch: Any) -> None:
    from server.cli.authority_mover import MUTATION_WAIT_S

    deadline = time.monotonic() + MUTATION_WAIT_S
    while True:
        row = await ch.query_one(
            "SELECT count() AS n, any(table) AS t FROM system.mutations "
            "WHERE database = currentDatabase() AND table IN {t:Array(String)} AND NOT is_done",
            params={"t": list(SWITCHED)},
        )
        if not row or not int(row["n"]):
            return
        if time.monotonic() > deadline:
            raise Refused(
                f"after {MUTATION_WAIT_S:.0f} s, {row['n']} mutation(s) of loom.{row['t']} "
                "are not done; run the switch again once they are"
            )
        await asyncio.sleep(2.0)


# ---- the records -------------------------------------------------------------------------


async def _pg_record() -> dict[str, Any] | None:
    from server.core import pg

    if not await pg.fetchval("SELECT to_regclass('loom.authority') IS NOT NULL"):
        return None
    row = await pg.fetchrow("SELECT authority, epoch, deployment_id FROM loom.authority")
    return dict(row) if row else None


async def abort(ch: Any) -> int:
    """ClickHouse's authority back, above the frozen record, while Postgres has not taken
    it. Under the pass lock, which a switch holds through its passes, and with Postgres's
    record locked: it moves that record's epoch to the thaw's and commits before ClickHouse
    records `clickhouse` there, so a step 5 that waited on the record refuses, and one that
    committed first leaves `postgres` here, which this refuses. The copy stays bound and
    marked: the deployment's erasures reach it, and a later switch copies only what
    changed; `loom authority migrate --abort` empties it."""
    from server.cli import authority_mover as mover
    from server.core import pg, pg_profile

    async with mover.pass_lock():
        recorded = await pg_profile.ch_record_if_migrated(ch, warn=False)
        if recorded is None or recorded["authority"] != "migrating":
            print("✓ no switch to undo")
            return 0
        deployment = str(recorded["deployment_id"])
        epoch = int(recorded["epoch"]) + 1
        # Before Postgres's epoch moves: a thaw a sequentially consistent read would not see
        # refuses here, with nothing changed.
        await mover.check_quorum(ch, "loom.storage_authority")
        async with pg.dedicated() as conn, conn.transaction():
            held = None
            if await conn.fetchval("SELECT to_regclass('loom.authority') IS NOT NULL"):
                held = await conn.fetchrow(
                    "SELECT authority, epoch, deployment_id FROM loom.authority FOR UPDATE"
                )
            if held is None or held["deployment_id"] != deployment:
                raise Refused(
                    f"this Postgres holds no switch of deployment {deployment}: point "
                    "LOOM_PG_DSN at the Postgres the switch copies into; when that Postgres "
                    "is gone, delete the marker's row and record `clickhouse` one epoch above "
                    "the freeze by hand, as docs/architecture/authority-migration.md says for "
                    "a copy whose Postgres is gone"
                )
            if held["authority"] == "postgres":
                raise Refused(
                    "Postgres already took the authority; finish with "
                    "`loom authority switch --apply`"
                )
            await conn.execute("UPDATE loom.authority SET epoch = $1, recorded_at = now()", epoch)
        await pg_profile.write_ch_record(ch, "clickhouse", epoch, deployment, quorum=True)
    print(f"✓ undone: ClickHouse records its own authority (epoch {epoch})")
    return 0


# ---- the switch --------------------------------------------------------------------------


async def switch(ch: Any, threads: int, *, apply: bool, forget_deleted: bool) -> int:
    from server.cli import authority_mover as mover
    from server.core import pg_profile

    mover.check_settings()
    recorded = await pg_profile.ch_record_if_migrated(ch, warn=False)
    if recorded is None:
        raise Refused(
            "this ClickHouse records no authority: boot the deployment once with "
            "LOOM_BOOT_MIGRATE on before switching it"
        )
    deployment = str(recorded["deployment_id"])
    held = await _pg_record()
    if recorded["authority"] == "postgres":
        if held and held["authority"] == "postgres" and held["deployment_id"] == deployment:
            print("✓ the memory authority is already Postgres")
            return 0
        raise Refused("ClickHouse records the Postgres authority, and this Postgres does not")
    if recorded["authority"] == "migrating" and held and held["authority"] == "postgres":
        # Cut off after step 5: ClickHouse's record alone is left.
        return await _finish_cut_off(ch, held, deployment, apply=apply)
    if recorded["authority"] not in ("clickhouse", "migrating"):
        raise Refused(f"this ClickHouse records the authority {recorded['authority']}")
    await check_stopped(ch)
    await check_erasures_ended(ch)
    await check_directory_settled(ch, forget_deleted=forget_deleted)
    await mover.check_ingestions_drained(ch)
    await mover.check_no_ttl(ch)
    # The freeze's and the switch's record writes: one a sequentially consistent read would
    # not see refuses here, with nothing changed, the dry run's included.
    await mover.check_quorum(ch, "loom.storage_authority")
    if not apply:
        print("✓ the checks pass; run again with --apply to switch")
        return 0
    await wait_for_mutations(ch)
    # The epoch the deployment had under ClickHouse: a frozen record is one above it.
    epoch = int(recorded["epoch"]) - (1 if recorded["authority"] == "migrating" else 0)
    # From the first look at the copy to the last pass's write to it, as `--precopy` holds
    # it: another `loom authority` command that takes it refuses meanwhile, `--abort`
    # among them. Step 5 runs after it, on the long session place the lock holds.
    async with mover.pass_lock():
        # The record read above, before the lock: an `--abort` or another switch that ran
        # since moved it, and this switch would copy on a record it did not check.
        current = await pg_profile.ch_record_if_migrated(ch, warn=False)
        if _record_key(current) != _record_key(recorded):
            raise Refused(
                "ClickHouse's authority record changed since this switch read it: run the "
                "switch again"
            )
        copy, bound = await _bind_copy(ch, deployment, epoch)
        if recorded["authority"] == "clickhouse":
            await pg_profile.write_ch_record(ch, "migrating", epoch + 1, deployment, quorum=True)
            print(f"→ frozen: ClickHouse records `migrating` (epoch {epoch + 1})", flush=True)
        await _precopy_passes(ch, copy, threads)
    counts = await _switch_postgres(ch, deployment, epoch + 2, int(bound["epoch"]))
    await pg_profile.write_ch_record(ch, "postgres", epoch + 2, deployment, quorum=True)
    for table, n in counts.items():
        print(f"  ✓ loom.{table}: {n} rows")
    print(f"✓ the memory authority is Postgres (epoch {epoch + 2})")
    return 0


async def _finish_cut_off(ch: Any, held: Mapping[str, Any], deployment: str, *, apply: bool) -> int:
    """Finish a switch cut off after step 5, where Postgres holds the authority record
    `held` and ClickHouse still records `migrating`: with `apply`, ClickHouse records
    Postgres's authority at Postgres's epoch."""
    from server.core import pg_profile

    if held["deployment_id"] != deployment:
        raise Refused(f"this Postgres records deployment {held['deployment_id']}")
    if not apply:
        print(
            f"✓ Postgres holds the authority (epoch {held['epoch']}) and ClickHouse still "
            "records `migrating`; run again with --apply to finish the switch"
        )
        return 0
    await pg_profile.write_ch_record(ch, "postgres", int(held["epoch"]), deployment, quorum=True)
    print(f"✓ the memory authority is Postgres (epoch {held['epoch']})")
    return 0


async def _bind_copy(ch: Any, deployment: str, epoch: int) -> tuple[Marker, dict[str, Any]]:
    """Bind this Postgres to the copy ClickHouse marks, or to a new one that this marks,
    under the pass lock: the copy, and the authority record Postgres holds after the bind."""
    from server.cli import authority_mover as mover
    from server.core import authority_copy

    marked = await mover.one_marker(ch)
    if marked is None:
        await mover.check_quorum(ch, authority_copy.MARKER)
    copy = await mover.bind_postgres({"deployment_id": deployment, "epoch": epoch}, marked)
    # The epoch Postgres records for this run: an `--abort` moves it, and step 5 refuses.
    bound = await _pg_record()
    if bound is None:
        raise Refused("this Postgres records no authority after the bind")
    if marked is None:
        await mover.mark(ch, copy)
        # Read again: another first pass, on another Postgres, may have marked too.
        again = await mover.one_marker(ch)
        if again != copy:
            raise Refused(
                f"ClickHouse marks {again.copy_id if again else 'no pre-copy'}, not the "
                f"copy {copy.copy_id} this switch bound"
            )
    return copy, bound


async def _precopy_passes(ch: Any, copy: Marker, threads: int) -> None:
    """Pre-copy into `copy` until a pass leaves nothing for the next, at most `_PASSES`
    passes, under the pass lock; refused when the last still leaves some."""
    from server.cli import authority_mover as mover

    for n in range(1, _PASSES + 1):
        report = await mover.precopy(ch, copy, threads)
        print(
            f"→ pass {n}: {report.scopes} scopes and {report.orgs} orgs' refusals, "
            f"{report.rows} rows copied and verified in {report.seconds:.1f} s",
            flush=True,
        )
        if not report.deferred:
            print(f"  {report.not_copied()}", flush=True)
            break
    else:
        raise Refused(
            f"{report.deferred} scopes or orgs' refusals were left for another pass "
            f"{_PASSES} times: their server may hold rows an erasure removed; run the "
            "switch again"
        )


def _record_key(record: Mapping[str, Any] | None) -> tuple[str, int, str] | None:
    """What of an authority record a switch's run reads twice compares."""
    if record is None:
        return None
    return str(record["authority"]), int(record["epoch"]), str(record["deployment_id"])


async def _switch_postgres(ch: Any, deployment: str, epoch: int, bound: int) -> dict[str, int]:
    """Step 5, in one transaction on a session of its own (no statement timeout), while
    Postgres records the epoch `bound` this run read after its bind."""
    from server.core import pg

    counts: dict[str, int] = {}
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        held = await conn.fetchrow(
            "SELECT authority, epoch, deployment_id FROM loom.authority FOR UPDATE"
        )
        if held is None or held["authority"] != "migrating" or held["deployment_id"] != deployment:
            raise Refused("this Postgres is not this deployment's copy in `migrating`")
        if int(held["epoch"]) != bound:
            raise Refused(
                "`loom authority switch --abort` undid this switch while it copied: run it again"
            )
        for table in _FILLED:
            if await conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM loom.{table})"):
                raise Refused(f"loom.{table} already holds rows: switch into an empty Postgres")
        counts["idempotency"] = await _copy_idempotency(ch, conn)
        counts["erasure_ledger"] = await _copy_ledger(ch, conn)
        # The journal holds no migrated revision up to the switch: a reconcile after a
        # ClickHouse restore to a point before it republishes every head.
        await conn.execute("UPDATE loom.memory_journal_floor SET through_at = now()")
        # The copy numbered each scope's heads from 1 and wrote its floor at the last: the
        # namespace's next commit takes the seq above it.
        counts["scope_generations"] = _rows(
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) "
                "SELECT org, namespace, through_seq FROM loom.memory_journal_floor"
            )
        )
        await conn.execute("DELETE FROM loom.authority_mover_scopes")
        await conn.execute("DELETE FROM loom.authority_mover_copy")
        await conn.execute(
            "UPDATE loom.authority SET authority = 'postgres', epoch = $1, recorded_at = now()",
            epoch,
        )
    return counts


def _rows(status: str) -> int:
    return int(str(status).rsplit(" ", 1)[-1] or 0)


async def _pages(
    ch: Any, select: str, keys: Sequence[tuple[str, str]], params: Mapping[str, Any]
) -> AsyncIterator[list[dict[str, Any]]]:
    """`select`'s rows in the order of `keys` ((column, ClickHouse type)), PAGE at a time:
    each page reads on from the last row's key. `select` ends in its WHERE condition."""
    cols = ", ".join(c for c, _ in keys)
    after: tuple[Any, ...] | None = None
    while True:
        where = ""
        args = dict(params)
        if after is not None:
            where = (
                f" AND ({cols}) > ({', '.join(f'{{k{i}:{t}}}' for i, (_, t) in enumerate(keys))})"
            )
            args.update({f"k{i}": v for i, v in enumerate(after)})
        rows = await ch.query_all(f"{select}{where} ORDER BY {cols} LIMIT {PAGE}", params=args)
        if not rows:
            return
        yield rows
        if len(rows) < PAGE:
            return
        # A FixedString key reads as bytes; the digests it holds are hex text.
        after = tuple(
            v.decode() if isinstance(v, bytes) else v for v in (rows[-1][c] for c, _ in keys)
        )


# Every column of a stored answer (`tests/unit/test_authority_switch.py` reads both lists).
_IDEMPOTENCY = (
    "SELECT idempotency_key, org, subject, body_hash, toString(operation) AS operation, "
    "status_code, response_body, response_headers, created_at, expires_at, row_namespace, "
    "handler_checks, served_namespaces, served_items FROM loom.idempotency FINAL "
    "WHERE expires_at > now()"
)
# A done answer as `idempotency._pg_store` leaves it: a claim's lease and a committed
# answer's revisions keep their defaults. Each answer's served namespaces travel as one
# JSON array, since `unnest` takes no array of lists of different lengths, and its served
# items as the JSON array of [mirror, source URI] pairs the column holds.
_IDEMPOTENCY_INSERT = (
    "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, state, "
    "status_code, response_body, response_headers, created_at, expires_at, row_namespace, "
    "handler_checks, served_namespaces, served_items) SELECT o, k, s, op, d, 'done', c, "
    "b::jsonb, h::jsonb, ca, ea, rn, hc::jsonb, (SELECT array_agg(n ORDER BY i) FROM "
    "jsonb_array_elements_text(sn::jsonb) WITH ORDINALITY AS e(n, i)), si::jsonb "
    "FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], "
    "$6::integer[], $7::text[], $8::text[], $9::timestamptz[], $10::timestamptz[], "
    "$11::text[], $12::text[], $13::text[], $14::text[]) "
    "AS t(o, k, s, op, d, c, b, h, ca, ea, rn, hc, sn, si) "
    "ON CONFLICT DO NOTHING"
)


def _json_or_none(text: str) -> str | None:
    """`text` as JSON jsonb can store, else None. `json.loads` reads what jsonb refuses: a
    NUL or a lone surrogate escape, and `NaN` or `Infinity`, which `json.dumps` writes for
    a float that is not a number."""
    from server.core import pg

    if not text:
        return None
    try:
        value = json.loads(text)
        out = json.dumps(value, allow_nan=False)
    except ValueError:
        return None
    return None if pg.unstorable(value) else out


async def _copy_idempotency(ch: Any, conn: Any) -> int:
    """The stored answers unexpired at the read, in the columns `idempotency._pg_store`
    writes but plain: the first boot seals them. One whose body, checks, served namespaces
    or served items Postgres cannot store is left out, and a retry of its key runs the op
    again, as after an answer never stored. A decision read: the copy is what a retry
    replays, behind the roles its handler checked, and records the namespaces and the
    mirrored documents it served."""
    from server.core import pg
    from server.core.ch import decision_reads
    from server.core.datetimes import as_aware_utc

    n = 0
    with decision_reads():
        async for page in _pages(ch, _IDEMPOTENCY, (("idempotency_key", "String"),), {}):
            out: list[list[Any]] = [[] for _ in range(14)]
            for r in page:
                body = _json_or_none(str(r["response_body"] or ""))
                headers = _json_or_none(str(r["response_headers"] or "{}")) or "{}"
                checks = {_text(k): _text(v) for k, v in (r["handler_checks"] or {}).items()}
                served = [_text(name) for name in r["served_namespaces"] or ()]
                items = [[_text(m), _text(u)] for m, u in r["served_items"] or ()]
                kept = [r["org"], r["idempotency_key"], r["subject"], r["row_namespace"] or ""]
                if (r["response_body"] and body is None) or pg.unstorable(
                    [*kept, *checks, *checks.values(), *served, *items]
                ):
                    continue
                values = (
                    r["org"],
                    r["idempotency_key"],
                    r["subject"],
                    r["operation"],
                    r["body_hash"],
                    int(r["status_code"]),
                    body,
                    headers,
                    as_aware_utc(r["created_at"]),
                    as_aware_utc(r["expires_at"]),
                    r["row_namespace"] or None,
                    # Null records none, as `_pg_store` writes the empty map and list.
                    json.dumps(checks) if checks else None,
                    json.dumps(served) if served else None,
                    json.dumps(items) if items else None,
                )
                for col, v in zip(out, values, strict=True):
                    col.append(v)
            if out[0]:
                await conn.execute(_IDEMPOTENCY_INSERT, *out)
                n += len(out[0])
    return n


def _text(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


# The ended requests in the Postgres ledger's shape. A pin travels as JSON text, as its
# lists differ in length: NULL for none, which a replay reads as no pin, and `{}` for an
# empty one, which it reads as a user with no verified email.
_LEDGER_INSERT = (
    "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, purge, requester, "
    "urgency, requested_at, completed_at, abandoned_at, mirror_marked, detail, person_hashes) "
    "SELECT o, i, st, sv, pu, rq, u, ra, ca, aa, mm, d, CASE WHEN ph IS NOT NULL THEN "
    "ARRAY(SELECT h FROM jsonb_array_elements_text(ph::jsonb) WITH ORDINALITY AS e(h, n) "
    "ORDER BY n) END "
    "FROM unnest($1::text[], $2::uuid[], $3::text[], $4::text[], $5::bool[], $6::text[], "
    "$7::text[], $8::timestamptz[], $9::timestamptz[], $10::timestamptz[], $11::bool[], "
    "$12::text[], $13::text[]) AS t(o, i, st, sv, pu, rq, u, ra, ca, aa, mm, d, ph)"
)


def _json_list(items: Sequence[str] | None) -> str | None:
    return None if items is None else json.dumps(list(items))


async def _copy_ledger(ch: Any, conn: Any) -> int:
    """The erasure ledger's ended requests (completed or abandoned) the Postgres ledger
    keeps, in its shape (`pg_ledger._CH_ROWS`), with what a replay after a ClickHouse
    restore erases by: a namespace erasure's reach plan (`detail`), and the person hashes
    a user erasure pinned (`person_hashes`), since the directory no longer ties the
    user's emails once it ran. The checks refused a request that will still run."""
    from uuid import UUID

    from server.core.datetimes import as_aware_utc
    from server.erasure.app.saga_steps import pinned_person_hashes
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
    from server.erasure.store.ledger import LIVE_LEDGER
    from server.erasure.store.pg_ledger import _CH_ROWS, _kept_detail
    from server.settings import settings

    select = (
        _CH_ROWS + "WHERE requested_at > now() - toIntervalDay({days:UInt32}) AND " + LIVE_LEDGER
    )
    params = {"abandoned": ABANDONED_REASON_PREFIX, "days": settings.erasure_ledger_days}
    n = 0
    async for page in _pages(ch, select, (("requested_at", "DateTime"), ("id", "UUID")), params):
        rows = [r for r in page if r["completed_at"] is not None or r["abandoned_at"] is not None]
        if not rows:
            continue
        await conn.execute(
            _LEDGER_INSERT,
            [r["org"] for r in rows],
            [UUID(str(r["id"])) for r in rows],
            [r["scope_type"] for r in rows],
            [r["scope_value"] for r in rows],
            [bool(r["purge"]) for r in rows],
            [str(r["requester"] or "") for r in rows],
            [str(r["urgency"] or "normal") for r in rows],
            [as_aware_utc(r["requested_at"]) for r in rows],
            [as_aware_utc(r["completed_at"]) for r in rows],
            [as_aware_utc(r["abandoned_at"]) for r in rows],
            [bool(r["mirror_marked"]) for r in rows],
            [_kept_detail(r) for r in rows],
            [_json_list(pinned_person_hashes(r)) for r in rows],
        )
        n += len(rows)
    return n
