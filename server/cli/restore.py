"""`loom reconcile`: after a restore of ClickHouse or of the Postgres authority, run again
in the restored store what the other records past the restore point, so nothing erased
or redacted after it comes back (docs/operations/backup-and-recovery.md). It then asks
every document vector index to be built again, and searches scan until each is ready. An
applied run ends with a `restore.reconciled` record in the governance outbox.

Run it with every server and worker stopped: nothing it does waits for one, and a live
delivery worker would publish what it holds back before the erasures it predates. It
refuses while a worker reported a pass within two workers-lease terms
(`LOOM_SUPERVISOR_LEASE_TTL_S`, a minute by default), unless `--allow-live`, which it
refuses after a ClickHouse restore: the bulk republication holds no lease an erasure
waits on. After a Postgres restore it also refuses when Postgres holds a write committed
after an erasure it would run again completed, in that erasure's scope, or its journal
dropped a memory write of that scope committed then (`_later_writes`): the promoted node
of a failover holds what the deployment wrote on it before it stopped. After a Postgres
restore it empties `loom.leases`, the workers election's row included: under
`--allow-live` another process can then take the election while its holder still runs
the workers, until that holder's next renewal finds no row (a sixth of the TTL, then the
drain).

`loom restore-cleanup`: after a restore of a ClickHouse-only deployment or of a Loom Lite
directory, end the connected-account and crawl-source authority the restored copy
brought back. `loom reconcile` runs the same cleanup under the Postgres authority. Both
run the worker-source step first (`server.knowledge.app.worker_restore`), which removes
again what an owner's deletion removed and refuses a worker row it cannot verify."""

from __future__ import annotations

import argparse
import contextlib
import json
import shlex
import sys
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.cli._apply import add_apply_flags
from server.cli._ch import ClickHouseUnreachable, OrgFree, reads, run_connected, writes
from server.core.retirement import unfinished

if TYPE_CHECKING:
    from server.erasure.app.replay import Restored

# Under the Postgres authority, the steps `--allow-live` leaves out, each failing the run.
THREADS_NOT_REBUILT_LIVE = (
    "loom reconcile: the conversation thread projection was not rebuilt under "
    "--allow-live; run again with every server and worker stopped"
)
SHARED_NOT_FOLLOWED_LIVE = (
    "loom reconcile: the shared copies' projection was not made to follow their heads under "
    "--allow-live; run again with every server and worker stopped"
)
OFFLOADS_NOT_RECONCILED_LIVE = (
    "loom reconcile: the context offload heads were not reconciled under --allow-live; run "
    "again with every server and worker stopped"
)
TRANSFERS_NOT_ENDED_LIVE = (
    "loom reconcile: the instance transfers the org index does not name for each of their "
    "orgs were not ended under --allow-live; run again with every server and worker stopped"
)
# The conversation state step runs only after the thread projection's rebuild, which waits
# for the erasures, redactions and index reset.
STATES_SKIPPED = "  conversation states: not reconciled, since a step before them failed"


def _add_reconcile_parser(sub: Any) -> None:
    p = sub.add_parser(
        "reconcile",
        help="After a restore of ClickHouse or Postgres, run again in the restored store "
        "the erasures and redactions the other records past the restore point, and (after "
        "a ClickHouse restore) republish in bulk every memory revision ClickHouse may lack, "
        "or (after a Postgres restore) delete the head of each document whose privacy "
        "removal is purged. "
        "Every document vector index is then built again, and searches scan until each is "
        "ready. Stop every server and worker first. Dry run by default.",
    )
    p.add_argument(
        "--restored",
        choices=["clickhouse", "postgres", "both"],
        required=True,
        help="the store restored from a backup; the other store's records are run again in it. "
        "both is refused: later erasures and redactions are in neither backup",
    )
    p.add_argument(
        "--point",
        required=True,
        help="the restored backup's time (ISO 8601, UTC when no offset), from the backup's "
        "own metadata",
    )
    p.add_argument(
        "--allow-live",
        action="store_true",
        help="run although a worker reported a pass within two workers-lease terms "
        "(LOOM_SUPERVISOR_LEASE_TTL_S, a minute by default); refused with --restored "
        "clickhouse, whose bulk republication no erasure waits on, and on a cell "
        "(LOOM_CELL), where the org stop wait does not cover this command's publishes. With "
        "--restored postgres the emptied lease rows let a second process run the workers "
        "beside the holder until its next renewal",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="print each step's start, end, seconds and rows as one JSON object on stdout, "
        "and the report on stderr",
    )
    add_apply_flags(
        p,
        writes="run the erasures and redactions again, ask every document vector index to "
        "be built again and publish",
    )
    p.set_defaults(func=_cmd_reconcile)


def _add_restore_cleanup_parser(sub: Any) -> None:
    p = sub.add_parser(
        "restore-cleanup",
        help="After a restore of a ClickHouse-only deployment or a Loom Lite directory, end "
        "the connected-account and crawl-source authority the restored copy brought back. "
        "Stop every server and worker first. Dry run by default.",
    )
    add_apply_flags(
        p, writes="stop and purge this deployment's connected accounts and crawl sources"
    )
    p.set_defaults(func=_cmd_restore_cleanup)


def _cmd_restore_cleanup(args: argparse.Namespace) -> int:
    async def _go(ch: Any) -> int:
        await _restore_private_sources(ch, apply=not args.dry_run, restored=None)
        if not args.dry_run:
            print(
                "connected-account and crawl restore cleanup completed; connections and "
                "crawl sources must be registered again"
            )
        return 0

    step = "check" if args.dry_run else "cleanup"
    try:
        return run_connected(_go, org_free=_restore_cleanup_org_free(args))
    except ClickHouseUnreachable as e:  # a SystemExit, which `except Exception` misses
        reason = str(e).strip().removeprefix("✗ ")  # the address tried and the driver's reason
    except Exception as e:  # maintenance errors must not print credentials or stored metadata
        if unfinished(e):
            raise  # the command ran; `loom` prints the shutdown's line and its remedy
        from server.knowledge.app.connected_restore import failure_text

        reason = failure_text(e)
    print(
        f"connected-account or crawl restore {step} failed: {reason}; keep the deployment stopped",
        file=sys.stderr,
    )
    return 1


def _restore_cleanup_org_free(args: argparse.Namespace) -> OrgFree:
    if args.dry_run:
        return reads("plans this deployment's connection and crawl restore cleanup")
    return writes("purges this deployment's restored connection and crawl authority")


def _parse_point(raw: str) -> datetime:
    point = datetime.fromisoformat(raw)
    return point if point.tzinfo else point.replace(tzinfo=UTC)


def _cmd_reconcile(args: argparse.Namespace) -> int:
    from server.core import pg

    if not pg.enabled():
        print("loom reconcile: needs LOOM_STORAGE_AUTHORITY=postgres", file=sys.stderr)
        return 2
    try:
        point = _parse_point(args.point)
    except ValueError:
        print(f"loom reconcile: --point {args.point!r} is not an ISO 8601 time", file=sys.stderr)
        return 2

    from server.cli.hygiene import _bucket_client_installed

    if not args.dry_run and not _bucket_client_installed():
        return 2  # an erasure run again lists the document bucket

    steps: list[StepTime] = []

    async def _go(ch: Any) -> int:
        refused = await verify_journal(point)
        if refused is not None:
            return refused
        return await reconcile(
            args.restored, point, apply=not args.dry_run, live=args.allow_live, ch=ch, steps=steps
        )

    with _bulk_deadline(args):
        if not args.json:
            return run_connected(_go, org_free=_reconcile_org_free(args))
        # The step times are then the only thing on stdout, and they print when a step
        # raises too: a failed drill still reads the steps before it.
        try:
            with contextlib.redirect_stdout(sys.stderr):
                return run_connected(_go, org_free=_reconcile_org_free(args))
        finally:
            print(json.dumps({"steps": [asdict(step) for step in steps]}))


def _bulk_deadline(args: argparse.Namespace) -> contextlib.AbstractContextManager[None]:
    """A reconcile that republishes after a ClickHouse restore connects inside the bulk
    statements' deadline, so the driver's read timeout covers them too."""
    if args.dry_run or args.restored != "clickhouse":
        return contextlib.nullcontext()
    from server.core.ch import statement_timeout
    from server.memory.store.restore_backlog import STATEMENT_TIMEOUT_S

    return statement_timeout(STATEMENT_TIMEOUT_S)


async def verify_journal(point: datetime) -> int | None:
    """Verify the governance journal before any step, when the deployment has one: its key
    history whole, then its records from the last one appended an hour before the point
    less `pg.write_margin()` through the head, so every record a reconcile may apply lies in the
    verified range. The exit code when it does not verify (4) or cannot be read (2), else
    None."""
    from server.core import governance_journal_store as journal_store
    from server.core import pg
    from server.core.errors import BackendUnavailableError

    st = journal_store.open_store(read_only=True)
    if st is None:
        return None
    try:
        first = await journal_store.anchor_seq(st, point - pg.write_margin())
        result = await journal_store.verify_range(st, first=first)
    except BackendUnavailableError as e:
        print(
            f"loom reconcile: the governance journal ({st.shown}) could not be read: "
            f"{journal_store.reason(e)}; nothing was applied",
            file=sys.stderr,
        )
        return 2
    if not result.ok:
        print(f"governance journal {result.at}: {result.reason}", file=sys.stderr)
        print(
            "loom reconcile: the governance journal does not verify; nothing was applied",
            file=sys.stderr,
        )
        return 4
    print(f"governance journal verified from record {result.first} to {result.last}")
    return None


async def _refusal(restored: str, point: datetime, *, live: bool, ch: Any) -> str:
    """Why the reconcile may not run, or ''."""
    from server.settings import settings

    now = datetime.now(UTC)
    if point > now:
        return f"the restore point {point.isoformat()} is later than now ({now.isoformat()})"
    if restored == "both":
        return (
            f"both stores restored: erasures and redactions made after {point.isoformat()} "
            "are in neither; issue them again from the audit export, then reconcile each "
            "store from the older of its restore points"
        )
    oldest = now - timedelta(days=settings.erasure_ledger_days)
    if point < oldest:
        return (
            f"the restore point {point.isoformat()} is older than the erasure ledger keeps "
            f"(LOOM_ERASURE_LEDGER_DAYS, back to {oldest.isoformat()}): erasures before then "
            "cannot be run again"
        )
    if live and restored == "clickhouse":
        return (
            "--allow-live with --restored clickhouse: the bulk republication holds no lease "
            "an erasure waits on, so stop every worker and wait two workers-lease terms "
            "(LOOM_SUPERVISOR_LEASE_TTL_S) instead"
        )
    if live and settings.cell:
        return (
            "--allow-live on a cell: the org stop wait does not cover this command's "
            "publishes, so stop every worker and wait two workers-lease terms "
            "(LOOM_SUPERVISOR_LEASE_TTL_S) instead"
        )
    if not live:
        from server.knowledge.app.connected_restore import offline_refusal

        if why := await offline_refusal(ch):
            return why
    from server.knowledge.app import worker_restore
    from server.knowledge.domain.restore import RestoreRefused

    # Checked before anything is held.
    try:
        await worker_restore.check("clickhouse" if restored == "clickhouse" else "postgres", ch)
    except RestoreRefused as e:
        return str(e)
    except Exception:  # noqa: BLE001 — unverified worker history refuses reconcile
        return "source worker history could not be verified"
    if restored == "postgres":
        return await _later_writes(point)
    return ""


async def _later_writes(point: datetime) -> str:
    """Why running again the erasures Postgres lost by a restore to `point` would delete a
    write committed after them, or ''. A restore holds none; the promoted node of a failover
    holds what the deployment committed on it before it stopped."""
    from server.erasure.app import replay as erasure_replay

    found = []
    for entry, count in await erasure_replay.later_writes(point):
        what = "writes the journal dropped" if count is None else f"{count} rows"
        found.append(f"{entry['id']} ({entry['scope_type']}, {what})")
    if not found:
        return ""
    return (
        "Postgres holds writes committed after an erasure it would run again completed, in "
        f"that erasure's scope: {', '.join(found)}. Running it again would delete them, "
        "which no writer asked for. A failover's promoted node took them before the "
        "deployment stopped: restore Postgres to the point from a backup instead. Where the "
        "journal dropped a memory row of the scope (for a user, of any namespace of the org) "
        "dated after the erasure, past its horizon, the writes cannot be counted. A memory "
        "revision committed before the erasure that the journal copied after it (a drop's "
        "carry-forward, a late delivery's among them) counts too once the partition of its "
        "commit hour has dropped; its audit ts shows when it was written "
        "(docs/operations/backup-and-recovery.md, after a Postgres failover)"
    )


async def _private_sources(ch: Any, *, apply: bool, restored: Restored) -> int:
    """The worker-source step and the connected-account and crawl cleanup, or their dry
    run: 0, or 1 with its failure on one line."""
    try:
        await _restore_private_sources(ch, apply=apply, restored=restored)
    except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
        from server.knowledge.app.connected_restore import failure_text

        step, after = ("cleanup", "; publication remains held") if apply else ("check", "")
        print(
            f"loom reconcile: connected-account or crawl {step} failed: {failure_text(e)}{after}",
            file=sys.stderr,
        )
        return 1
    return 0


async def _restore_private_sources(ch: Any, *, apply: bool, restored: Restored | None) -> None:
    """The worker-source step, then the connected-account cleanup, then the crawl
    cleanup. `restored` is the store a reconcile restored; None for a cleanup with no
    second store."""
    from server.knowledge.app import worker_restore
    from server.knowledge.app.connected_restore import restore_all
    from server.knowledge.app.crawl_restore import restore_all as restore_crawls

    await worker_restore.restore_all(
        restored, apply=apply, ch=ch, say=lambda line: print(f"  {line}")
    )
    await restore_all(apply=apply, ch=ch)
    await restore_crawls(apply=apply, ch=ch)


async def reconcile(
    restored: str,
    point: datetime,
    *,
    apply: bool,
    live: bool = False,
    ch: Any,
    steps: list[StepTime],
) -> int:
    """The command's body; returns its exit code. Each step it runs is added to `steps`, and
    their times print at its end."""
    why = await _refusal(restored, point, live=live, ch=ch)
    if why:
        print(f"loom reconcile: refused: {why}", file=sys.stderr)
        return 2
    store: Restored = "clickhouse" if restored == "clickhouse" else "postgres"
    try:
        if store == "postgres" and not await _originals_kept(ch, apply=apply, steps=steps):
            return 2
        if apply:
            return await _applied(store, point, live=live, ch=ch, steps=steps)
        if store == "postgres":
            await _relink_originals(ch, apply=False, steps=steps)
        return await _reconcile(store, point, live=live, ch=ch, steps=steps)
    finally:
        _print_times(steps)


async def _applied(
    store: Restored, point: datetime, *, live: bool, ch: Any, steps: list[StepTime]
) -> int:
    """The applied run past its refusals, then its `restore.reconciled` record, written
    however the run ended: after a step that failed, stopped the run or raised too, with
    `completed` false, since the steps before it may have changed a store."""
    tally = _Tally()
    code = 1
    try:
        if store == "postgres":
            await _relink_originals(ch, apply=True, steps=steps)
            await _forget_leases(steps)
            await _copy_source_states(ch, steps)
            await _copy_source_registry(ch, steps)
            await _reassert_latch(ch, steps)
            await _rewind_link_cursors(steps)
        code = await _reconcile(store, point, live=live, ch=ch, steps=steps, tally=tally)
    finally:
        mark = await _restore_mark(store, point, tally, completed=code == 0)
    return max(code, mark)


async def _originals_kept(ch: Any, *, apply: bool, steps: list[StepTime]) -> bool:
    """Whether the bucket walk would keep every document original, checked before the run
    changes anything: False, the reconcile refused, while the catalog's first-boot copy
    has not passed and the bucket holds an original no ClickHouse row holds; a dry run
    counts those. With no bucket, True."""
    from server.knowledge.app import originals_restore
    from server.settings import settings

    if not settings.document_s3_bucket:
        return True
    with timed(steps, "originals_check") as step:
        step.rows = unnamed = await originals_restore.unnamed_in_bucket(ch)
    if unnamed and apply:
        print(
            f"loom reconcile: refused: the bucket holds {unnamed} object(s) of originals "
            "no ClickHouse loom.document_blobs row holds, and this Postgres has not passed "
            f"the first boot's {originals_restore.CATALOG_STEP} step: a boot would copy "
            "no catalog row for them and the sweep would delete them. Restore Postgres "
            "from a backup taken after the first boot under this release",
            file=sys.stderr,
        )
        return False
    if not apply:
        print(f"  objects in the bucket of originals no ClickHouse row holds: {unnamed}")
    return True


async def _relink_originals(ch: Any, *, apply: bool, steps: list[StepTime]) -> None:
    """The catalog rows relinked to their moved originals, or with no `apply` counted
    (`originals_restore.relink`). With no bucket, nothing."""
    from server.knowledge.app import originals_restore
    from server.settings import settings

    if not settings.document_s3_bucket:
        return
    with timed(steps, "originals") as step:
        step.rows = await originals_restore.relink(apply=apply, ch=ch)
    verb = "relinked" if apply else "to relink"
    print(f"  catalog rows {verb} to their moved originals: {step.rows}")


async def _forget_leases(steps: list[StepTime]) -> None:
    """No process holds a lease across a Postgres restore (`leases.RowLease`)."""
    from server.core import leases

    with timed(steps, "leases"):
        await leases.forget_rows_after_restore()
    print("lease rows: emptied; tokens continue above any drawn before the restore")


async def _copy_source_states(ch: Any, steps: list[StepTime]) -> None:
    """The copy of the document sources' sync rows into Postgres, before anything reads or
    erases them: after a restore to before the copy ended, it runs again."""
    from server.knowledge.app import source_states_boot

    with timed(steps, "source_states") as step:
        step.rows = await source_states_boot.copy_at_boot(ch)
    print(f"source sync states: {step.rows} copied from ClickHouse")


async def _copy_source_registry(ch: Any, steps: list[StepTime]) -> None:
    """The first boot's copies of the document-source registry, its push setups and the
    mirrors, before anything reads them: after a restore to before one passed, it runs
    again."""
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    with timed(steps, "source_registry") as step:
        step.rows = await sources_boot.copy_after_restore(ch, org_deletions.past_batches)
    print(f"source registry: {step.rows} rows copied from ClickHouse")


async def _source_requests(after: datetime, *, apply: bool, ch: Any, steps: list[StepTime]) -> None:
    """After a Postgres restore, a full listing for each source ClickHouse shows changed
    since `after`, whose full request the restore lost; the dry run counts them."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    with timed(steps, "source_requests") as step:
        step.rows = await knowledge_reconcile.request_full_listings(after, apply=apply, ch=ch)
    verb = "full listings requested" if apply else "full listings to request"
    print(f"  sources changed since {after.isoformat()}, {verb}: {step.rows}")


async def _purged_heads(ch: Any, *, apply: bool, steps: list[StepTime]) -> bool:
    """After a Postgres restore, the head of each document whose privacy removal record
    reads `purged` deleted with its deliveries and its source's content key, and taken
    from its org's document count (`restore_reconcile.delete_purged_heads`): the record is
    in ClickHouse, which the restore left as it was. The applied run then rewrites every
    key partition that owes a rewrite; the dry run counts the heads. Either names, after
    the count, each head its commit time alone matched (`_time_matched_lines`). False,
    with the failure printed, when the heads were not all deleted or counted, or when a
    key partition was not rewritten, which fails a run that found no such head too; then
    nothing else runs."""
    from server.core import governance_journal
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    with (
        timed(steps, "purged_heads") as step,
        governance_journal.not_journalled("knowledge.document_purge"),
    ):
        found = await _run_entry(knowledge_reconcile.delete_purged_heads(ch, apply=apply))
        if found == "failed":
            # The applied run ends with the rewrite of every key partition that owes one.
            left = "all deleted, or a key partition was not rewritten" if apply else "counted"
            print(
                f"loom reconcile: the heads of purged documents were not {left}; run again",
                file=sys.stderr,
            )
            return False
        step.rows = found.heads
    verb = "deleted" if apply else "to delete"
    print(f"  heads of documents whose privacy removal is purged, {verb}: {found.heads}")
    for line in _time_matched_lines(found.by_time, found.more_by_time):
        print(line)
    return True


def _time_matched_lines(heads: Sequence[tuple[str, str, str]], more: int) -> list[str]:
    """One line for each of `heads` (org, namespace, source address), the heads of the
    count above them that no purged record names by the document id they carry: each was
    committed before the record at its address entered `purged`, and ClickHouse holds no
    row of the address at or above its version. A document written at such an address
    between the removal and the purge, whose delivery ClickHouse has not taken, is among
    them. Then how many `more` there are."""
    lines = [
        f"    matched by its commit time alone: org {org}, namespace {ns}, source_uri {uri}"
        for org, ns, uri in heads
    ]
    if more:
        lines.append(f"    and {more} more matched by their commit time alone")
    return lines


async def _records(after: datetime, *, apply: bool, ch: Any, steps: list[StepTime]) -> None:
    """After the erasures, the record projection's active keyed records made the heads
    over the keys written since `after`; the dry run counts them."""
    from server.memory.app import records_boot

    with timed(steps, "records") as step:
        sent, closed = await records_boot.reconcile_after_restore(after, apply=apply, ch=ch)
        step.rows = sent + closed
    verbs = ("sent again", "closed") if apply else ("to send again", "to close")
    print(f"  record heads {verbs[0]}: {sent}; projection records {verbs[1]}: {closed}")


async def _reassert_latch(ch: Any, steps: list[StepTime]) -> None:
    """A Postgres restore takes back a knowledge mirror latch set after its point
    (`server.knowledge.app.latch_boot`)."""
    from server.knowledge.app import latch_boot

    with timed(steps, "mirror_latch"):
        if await latch_boot.reassert_after_restore(ch):
            print("knowledge mirror latch: set, since a mirror's documents may remain")
        else:
            print("knowledge mirror latch: as restored; no mirror is live or left documents")


async def _rewind_link_cursors(steps: list[StepTime]) -> None:
    """The code-link cursors above their namespace's restored generation are deleted, each
    namespace's rescan written first (`code_link_cursors.rewind_after_restore`)."""
    from server.memory.app import code_link_cursors

    with timed(steps, "link_cursors") as step:
        step.rows = await code_link_cursors.rewind_after_restore()
    print(f"code-link cursors above their restored generation: {step.rows} deleted, rescanned")


async def _reconcile(
    store: Restored,
    point: datetime,
    *,
    live: bool,
    ch: Any,
    steps: list[StepTime],
    tally: _Tally | None = None,
) -> int:
    """The run past the steps of one store: a dry run with no `tally`, else the applied
    run, which counts into `tally` for its record (`_applied`)."""
    from server.core import pg
    from server.knowledge.app import restore_reconcile as knowledge_reconcile
    from server.memory.app import restore_reconcile

    # Revisions and redactions from `pg.write_margin()` before the point: one could draw its time
    # before the point and commit after it, and running either again changes nothing
    # else. Erasures from the point alone: every step of one ran before its completion,
    # so one completed before the point is in the restored store, and running it again
    # would delete what the user wrote after it.
    after = point - pg.write_margin()
    erasures, still_open, redactions = await _listed(store, point, after, steps)
    if store == "clickhouse":
        await _print_republication(after)
    if tally is None:
        return await _dry_run(ch, store, after, live=live, steps=steps)
    tally.listed = {
        "erasures": len(erasures),
        "open_erasures": len(still_open),
        "redactions": len(redactions),
    }
    from server.code.app.index import repo_registry

    await _code_repos_mirror(ch, steps)
    # A redaction checks the code registry (`require_registry_read`), which only a
    # server's boot reads otherwise.
    if not await repo_registry.read_registry(ch):
        print(f"loom reconcile: refused: {repo_registry.REGISTRY_UNREAD_MESSAGE}", file=sys.stderr)
        return 2
    await _access_heads(ch, steps)
    if store == "clickhouse":
        # No rows: a head held both from `after` and as a head behind counts twice.
        with timed(steps, "hold"):
            # Held first: nothing republished lands before the erasures it predates run.
            knowledge = await knowledge_reconcile.hold(after, ch)
            behind = await knowledge_reconcile.hold_documents_behind(ch)
            print(
                f"  knowledge heads held for publication: {knowledge} committed since, "
                f"{behind} ClickHouse holds at an older version"
            )
            # A document's chunks live in ClickHouse alone: the restore lost those of every
            # live head held here, which `loom rechunk` cuts again from the stored text, and
            # for an uploaded file a new ingest of its original.
            for line in _held_source_lines(await knowledge_reconcile.held_sources()):
                print(line)
    # Connection cleanup is fail-fast: no restored document may publish with
    # retained provider authority, even when an unrelated erasure replay can retry.
    with timed(steps, "source_cleanup"):
        if await _private_sources(ch, apply=True, restored=store):
            return 1
    if store == "postgres":
        await _source_requests(after, apply=True, ch=ch, steps=steps)
        if not await _purged_heads(ch, apply=True, steps=steps):
            return 1
    if store == "postgres" and not await _copy_refusals_back(
        [*erasures, *still_open], point, steps
    ):
        return 1
    # Before the erasures: a replay runs beside the legal holds the restored store holds.
    if not await _legal_holds(ch, store, apply=True, steps=steps):
        return 1
    # Counted as they go, so the restore's record has them however the run ends.
    unfinished = await _erasures(ch, store, point, erasures, still_open, steps, tally)
    tally.failed += await _index_reset(steps)
    if store == "clickhouse":
        # After the erasures: a row republished before one ran would be deleted with it.
        await _republish(after, ch, steps, held=not unfinished)
    await _records(after, apply=True, ch=ch, steps=steps)
    with timed(steps, "redactions") as step:
        step.rows = len(redactions)
        for entry in redactions:
            state = await _run_entry(restore_reconcile.replay_redaction(entry, store))
            print(f"  redaction {entry['memory_id']} v{entry['version']}: {state}")
            tally.failed += state == "failed"
    if store == "clickhouse":
        await _reopen_org_deletions(point, steps)
    failed = tally.failed
    if failed:
        print(
            f"loom reconcile: {failed} of the erasures, redactions and the index reset did "
            "not complete; run again",
            file=sys.stderr,
        )
    # A head queued after a failed erasure or redaction would publish what it left.
    shared = 0 if failed else await _shared_heads(ch, store, live=live, steps=steps)
    offloads = 0 if failed else await _context_offloads(ch, store, live=live, steps=steps)
    conversations = await _conversations(ch, store, after, failed=failed, live=live, steps=steps)
    # Last, whether or not an erasure failed: the org index alone decides which jobs stay.
    return max(
        shared,
        offloads,
        conversations,
        await _transfers(ch, store, apply=True, live=live, steps=steps),
    )


@dataclass(slots=True)
class _Tally:
    """What an applied run's `restore.reconciled` record counts, filled in as its steps
    run: the erasures it listed to run again, the open ones it left to the recovery worker
    and the redactions (None until it lists them), and how many of those and the index
    reset did not complete."""

    listed: dict[str, int] | None = None
    failed: int = 0


async def _restore_mark(store: Restored, point: datetime, tally: _Tally, *, completed: bool) -> int:
    """The applied run's `restore.reconciled` governance record, ids and counts only: the
    store restored and its point, the run's `tally`, and whether every step completed.
    The journal then shows the restore before the checkpoints the audit verifier seals
    again after the point. 0, or 1 with the refusal printed."""
    from server.core import governance_journal
    from server.core.datetimes import iso_utc_ms
    from server.core.errors import GovernanceOutboxUnavailable
    from server.erasure.app.replay import REPLAY_ACTOR

    run_id = str(uuid.uuid4())
    change = governance_journal.evidence_change(
        "restore.reconciled",
        run_id,
        filed_on="deployment",
        body={
            "run_id": run_id,
            "points": [[store, iso_utc_ms(point)]],
            "listed": tally.listed,
            "failed": tally.failed,
            "completed": completed,
        },
        actor=REPLAY_ACTOR,
    )
    try:
        await governance_journal.record(change)
    except GovernanceOutboxUnavailable:
        print(
            "loom reconcile: the governance outbox refused the restore's record; run again",
            file=sys.stderr,
        )
        return 1
    return 0


async def _transfers(
    ch: Any, store: Restored, *, apply: bool, live: bool, steps: list[StepTime]
) -> int:
    """After a Postgres restore, each instance transfer job that names an org the org index
    holds no row of that transfer for is ended (`transfers_restore`), or counted by the dry
    run: 0, or 1 with its failure printed or when `--allow-live` skips the ending."""
    from server.core import pg

    if store != "postgres" or not pg.enabled():
        return 0
    if apply and live:
        # A transfer queued under the comparison has its job before its index rows.
        print(TRANSFERS_NOT_ENDED_LIVE, file=sys.stderr)
        return 1
    with timed(steps, "transfers") as step:
        found = await _run_entry(_unindexed_transfers(ch, apply=apply))
        if found == "failed":
            state = "ended" if apply else "counted"
            print(f"loom reconcile: instance transfers not {state}; run again", file=sys.stderr)
            return 1
        step.rows = len(found.ids)
        verb = "ended" if apply else "to end"
        print(
            "  instance transfers the org index does not name for each of their orgs, "
            f"{verb}: {step.rows}"
        )
        for transfer_id in found.unparsed:  # the id alone: a map names subjects
            print(f"    among them, with a map that does not parse: {transfer_id}")
    return 0


async def _unindexed_transfers(ch: Any, *, apply: bool) -> Any:
    """The transfers `transfers_restore.unindexed` finds, each ended when `apply` as an
    erasure's step ends one, under the path that records an erasure's removals."""
    from server.core import governance_journal
    from server.core.ch import sequential_reads
    from server.core.ch_params import chunks
    from server.erasure.store import steps_ledgers
    from server.identity.app import transfers_restore

    found = await transfers_restore.unindexed(ch)
    if apply:
        with sequential_reads(), governance_journal.journalled_by("erasure.request"):
            for ids in chunks(found.ids):
                await steps_ledgers.end_instance_transfers(ids, ch=ch)
    return found


async def _dry_run(
    ch: Any, store: Restored, after: datetime, *, live: bool, steps: list[StepTime]
) -> int:
    """What a dry run lists past the erasures and redactions: the source cleanup, after a
    Postgres restore the sources to list in full again and the heads of purged documents
    to delete, the legal holds the restored store is behind on, the record heads and
    projection records to send again or close, and after a Postgres restore the instance
    transfers to end. Its exit code."""
    with timed(steps, "source_cleanup"):
        failed = await _private_sources(ch, apply=False, restored=store)
    if store == "postgres" and not failed:
        await _source_requests(after, apply=False, ch=ch, steps=steps)
        if not await _purged_heads(ch, apply=False, steps=steps):
            return 1
    if not await _legal_holds(ch, store, apply=False, steps=steps):
        return 1
    await _records(after, apply=False, ch=ch, steps=steps)
    return max(failed, await _transfers(ch, store, apply=False, live=live, steps=steps))


async def _republish(after: datetime, ch: Any, steps: list[StepTime], *, held: bool) -> None:
    """After a ClickHouse restore: the memory rows committed since `after` published
    again, then, with `held`, the knowledge documents held for publication. Without it,
    when an erasure did not complete, they stay held: the erasure runs again at the next
    run, and its record of held documents reads which addresses ClickHouse lists, so it
    must list then what the restore brought back and no head committed since."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile
    from server.memory.app import restore_reconcile

    with timed(steps, "republish") as step:
        sent = await restore_reconcile.republish(after, ch)
        step.rows = sent.rows
        print(
            f"  republished: {sent.rows} memory rows; older vectors retired under "
            f"{sent.retired} heads that serve no search document"
        )
    if not held:
        print("  published: no knowledge document, since an erasure did not complete")
        return
    with timed(steps, "publish") as step:
        step.rows = await knowledge_reconcile.publish_held()
        print(f"  published: {step.rows} knowledge documents")


async def _reopen_org_deletions(point: datetime, steps: list[StepTime]) -> None:
    """A deleted org's rows the restore brought back: in a cell, its deletion runs its
    ClickHouse delete again at the next org_delete pass."""
    from server.settings import settings

    if not settings.cell:
        return
    from server.erasure.store import org_deletions

    with timed(steps, "org_deletions") as step:
        reopened = await org_deletions.reopen_completed_since(point)
        step.rows = len(reopened)
        for org in reopened:
            print(f"  org deletion reopened: {org}")


async def _access_heads(ch: Any, steps: list[StepTime]) -> None:
    """The namespace registry's mirror rebuilt from its head, then the grants', groups' and
    collection tree's heads copied again where the restore undid their copies. After a
    Postgres restore the mirror is rebuilt again once the erasures ran, when it is owed a
    delivery (`_land_namespaces_mirror`)."""
    await _rebuild_namespaces_mirror(ch, steps)
    await _copy_access_heads(ch, steps)


async def _rebuild_namespaces_mirror(ch: Any, steps: list[StepTime]) -> None:
    """The registry's head is the authority whichever store went back: its mirror is
    rebuilt from it, and the deliveries it owed are met. A Postgres restored to before the
    head's copy copies it first."""
    from server.boot import COPY_NAMESPACES
    from server.core import mode_steps, pg_registry

    with timed(steps, "namespaces_mirror") as step:
        await mode_steps.run_once(COPY_NAMESPACES, pg_registry.copy_step(ch))
        step.rows = await pg_registry.rebuild_mirror(ch)
    print(f"  namespaces mirror: rebuilt from the Postgres head ({step.rows} rows)")


async def _land_namespaces_mirror(ch: Any, steps: list[StepTime]) -> None:
    """After a Postgres restore, once the erasures ran: the registry's mirror rebuilt from
    its head again when it is owed a delivery, parked or not. A replayed user erasure
    rewrites registry rows (the user's personal collection, the collections they made, a
    namespace whose attribution opt-out list they added an entry to) and only a sender
    lands their mirror rows. A reconcile of a stopped deployment runs beside no sender, so
    that run ends with the mirror equal to the head. It runs whatever an
    erasure did; with `--allow-live`, beside live processes, it runs as the first rebuild
    does, with that rebuild's exposure to a registry write committed while it runs."""
    from server.core import pg_mirrors, pg_registry

    backlog = await pg_mirrors.backlog(pg_registry.TABLE)
    if backlog.owed or backlog.parked:
        await _rebuild_namespaces_mirror(ch, steps)


async def _code_repos_mirror(ch: Any, steps: list[StepTime]) -> None:
    """The repository registry's head is the authority whichever store went back, and the
    registry read that follows reads it. A Postgres restored to before the head's copy runs
    the copy again, which rebuilds the mirror before it records its pass; otherwise the
    mirror is rebuilt from the head. Either way the mirror ends without the sealed tokens
    (a ClickHouse restored from before the upgrade holds them), and the deliveries it owed
    are met."""
    from server.core import mode_steps, pg_code_repos
    from server.erasure.store import org_deletions

    with timed(steps, "code_repos_mirror") as step:
        if await mode_steps.open_steps([pg_code_repos.STEP]):
            copy = pg_code_repos.copy_step(ch, org_deletions.past_batches)
            step.rows = await mode_steps.run_once(pg_code_repos.STEP, copy)
            print(f"  code_repos head: {step.rows} rows copied from ClickHouse, mirror rebuilt")
        else:
            step.rows = await pg_code_repos.rebuild_mirror(ch)
            print(f"  code_repos mirror: rebuilt from the Postgres head ({step.rows} rows)")


async def _shared_heads(ch: Any, store: Restored, *, live: bool, steps: list[StepTime]) -> int:
    """The shared copies' projection made to follow their heads, once the first boot under
    the Postgres authority has copied them there: 0, or 1 when `--allow-live` skips it."""
    from server.core import governance_journal
    from server.memory.app import restore_reconcile

    if not await restore_reconcile.shared_heads_follow():
        return 0
    if live:
        # A serving deployment changes the heads and loom.shared under the comparison.
        print(SHARED_NOT_FOLLOWED_LIVE, file=sys.stderr)
        return 1
    with (
        timed(steps, "shared_heads") as step,
        governance_journal.not_journalled("shared.reconcile"),
    ):
        enqueued, deleted = await restore_reconcile.shared_follow_heads(ch, store)
        step.rows = enqueued + deleted
        print(
            f"  shared copies: {enqueued} heads to publish again, {deleted} projection rows deleted"
        )
    return 0


async def _copy_access_heads(ch: Any, steps: list[StepTime]) -> None:
    """The grants', groups' and collection tree's heads are the authority whichever store
    went back. A Postgres restored to before a head's copy ended copies again the
    ClickHouse rows that copy left, frozen; nothing reads those rows but the copy, so a
    ClickHouse restore leaves them as it finds them."""
    from server.boot import COPY_COLLECTIONS, COPY_GROUPS
    from server.core import mode_steps, pg_grants, pg_groups

    copies = {
        pg_grants.STEP: pg_grants.copy_step(ch),
        COPY_GROUPS: pg_groups.groups_copy_step(ch),
        COPY_COLLECTIONS: pg_groups.collections_copy_step(ch),
    }
    with timed(steps, "access_heads"):
        for name, step in copies.items():
            await mode_steps.run_once(name, step)


async def _erasures(
    ch: Any,
    store: Restored,
    point: datetime,
    erasures: list[dict[str, Any]],
    still_open: list[dict[str, Any]],
    steps: list[StepTime],
    tally: _Tally,
) -> int:
    """The completed erasures run again, then the open ones left to the recovery worker:
    how many did not complete, each added to `tally` as it ends. An entry whose run raises
    is counted and the rest run: the republication of memory rows runs whatever an
    erasure did, and the knowledge documents held for publication are published only when
    every entry completed (`_republish`). After a Postgres restore the registry's mirror
    then takes the deliveries the replays owe it (`_land_namespaces_mirror`)."""
    from server.erasure.app import replay as erasure_replay
    from server.erasure.store.steps_pg import threads_copy_unchecked

    failed = 0
    # Every process is stopped, so no copy of the thread rows runs beside a replay.
    with timed(steps, "erasures") as step, threads_copy_unchecked():
        step.rows = len(erasures)
        for entry in erasures:
            status = await _run_entry(erasure_replay.replay(entry, store, point))
            print(f"  erasure {entry['id']} ({entry['scope_type']}): {status}")
            if status != "completed":
                failed += 1
                tally.failed += 1
    with timed(steps, "open_erasures") as step:
        step.rows = len(still_open)
        for entry in still_open:
            if await _run_entry(erasure_replay.requeue(entry, store, point)) == "failed":
                failed += 1
                tally.failed += 1
    if store == "postgres":
        await _land_namespaces_mirror(ch, steps)
    return failed


async def _index_reset(steps: list[StepTime]) -> int:
    """Every document vector index asked to be built again, after the erasures: 1 when that
    did not complete."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    with timed(steps, "index_reset"):
        if await _run_entry(knowledge_reconcile.reset_document_indexes()) == "failed":
            print("  document vector indexes: failed")
            return 1
        print("  document vector indexes: reset")
    return 0


async def _thread_projection(ch: Any, *, live: bool, steps: list[StepTime]) -> int:
    """Under the Postgres authority, ClickHouse's conversation thread projection rebuilt
    from the heads once the erasures ran again (`thread_rebuild`): 0, or 1 with its failure
    on one line."""
    from server.core import pg
    from server.knowledge.app import thread_rebuild

    if not pg.enabled():
        return 0
    if live:
        # An erasure while the twin fills could bring an erased thread back into it.
        print(THREADS_NOT_REBUILT_LIVE, file=sys.stderr)
        return 1
    with timed(steps, "thread_projection") as step:
        try:
            rebuilt = await thread_rebuild.rebuild(ch)
        except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
            print(f"loom reconcile: thread projection rebuild failed: {e}", file=sys.stderr)
            return 1
        step.rows = rebuilt.rows or 0
        print(f"  {rebuilt.line}")
    return 0


async def _conversations(
    ch: Any, store: Restored, since: datetime, *, failed: int, live: bool, steps: list[StepTime]
) -> int:
    """Once the erasures, redactions and index reset completed: the conversation thread
    projection rebuilt, then the message states brought together. 1 when one of those
    failed, or a step here."""
    from server.core import pg

    # The rebuild would copy a head a failed erasure left.
    if failed or await _thread_projection(ch, live=live, steps=steps):
        if pg.enabled():
            print(STATES_SKIPPED)
        return 1
    return await _conversation_states(ch, store, since, steps=steps)


async def _conversation_states(
    ch: Any, store: Restored, since: datetime, *, steps: list[StepTime]
) -> int:
    """Under the Postgres authority, the conversation message heads and their projection
    brought together once the erasures ran again (`state_restore`): 0, or 1 with its
    failure on one line."""
    from server.core import governance_journal, pg
    from server.knowledge.app import state_restore

    if not pg.enabled():
        return 0
    with timed(steps, "conversation_states") as step:
        try:
            with governance_journal.not_journalled("conversation.state_reconcile"):
                done = await state_restore.reconcile(ch, store, since)
        except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
            print(f"loom reconcile: conversation state reconcile failed: {e}", file=sys.stderr)
            return 1
        step.rows = done.rows
        print(f"  {done.line()}")
    return 0


async def _context_offloads(ch: Any, store: Restored, *, live: bool, steps: list[StepTime]) -> int:
    """Under the Postgres authority, the context offload heads whose bytes the restore left
    in no store deleted once the erasures ran again (`offload_restore`): 0, or 1 with its
    failure on one line or when `--allow-live` skips it."""
    from server.core import governance_journal, pg
    from server.memory.app import offload_restore

    if not pg.enabled():
        return 0
    if live:
        # An offload written between the bucket listing and the read of the heads would lose
        # its head.
        print(OFFLOADS_NOT_RECONCILED_LIVE, file=sys.stderr)
        return 1
    with timed(steps, "context_offloads") as step:
        try:
            with governance_journal.not_journalled("context_offload.reconcile"):
                done = await offload_restore.reconcile(store, ch=ch)
        except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
            print(f"loom reconcile: context offload reconcile failed: {e}", file=sys.stderr)
            return 1
        step.rows = done.deleted
        print(f"  {done.line()}")
    return 0


async def _copy_refusals_back(
    entries: list[dict[str, Any]], point: datetime, steps: list[StepTime]
) -> bool:
    """After a Postgres restore to `point`, before any erasure runs again: the refusals
    the restore undid, copied back from ClickHouse's twin for the erasures listed and
    those abandoned since the point or left pending by a replay. False, with the failure
    printed, when they are not all back; then nothing else runs."""
    from server.erasure.app import replay as erasure_replay

    with timed(steps, "refusals") as step:
        copied = await _run_entry(erasure_replay.copy_refusals(entries, point))
        if copied == "failed":
            print("loom reconcile: refusals not copied back; run again", file=sys.stderr)
            return False
        step.rows = copied
        print(f"  refusal rows in ClickHouse's twin: {copied}, each copied where missing")
    return True


async def _legal_holds(ch: Any, store: Restored, *, apply: bool, steps: list[StepTime]) -> bool:
    """The restored store brought up to the other's newer row of each legal hold, before
    any erasure runs again: after a ClickHouse restore the recorded rows ClickHouse lacks
    or holds at an older version are inserted there, after a Postgres restore the
    ClickHouse rows the record lacks or holds at an older version are recorded
    (`server.knowledge.app.legal_holds_boot`). The dry run lists them. False, with the
    failure printed, when they were not all brought forward; then nothing else runs."""
    from server.erasure.store import org_deletions
    from server.knowledge.app import legal_holds_boot

    with timed(steps, "legal_holds") as step:
        if store == "clickhouse":
            found = await _run_entry(legal_holds_boot.write_back(ch, apply=apply))
        else:
            found = await _run_entry(
                legal_holds_boot.record_behind(ch, org_deletions.past_batches, apply=apply)
            )
        if found == "failed":
            print(
                "loom reconcile: the legal holds were not brought forward, and no erasure "
                "was run again; run again",
                file=sys.stderr,
            )
            return False
        step.rows = len(found.behind)
        for line in legal_holds_boot.lines(found, store, apply=apply):
            print(line)
    return True


async def _listed(
    store: Restored, point: datetime, after: datetime, steps: list[StepTime]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The erasures to run again, each named with its scope, those still open and the
    redactions to run again, printed with the document vector indexes to build again and
    the sources to ingest again."""
    from server.erasure.app import replay as erasure_replay
    from server.erasure.domain.scopes import shown_scope
    from server.knowledge.app import restore_reconcile as knowledge_reconcile
    from server.memory.app import restore_reconcile

    with timed(steps, "list") as step:
        erasures = await erasure_replay.completed_since(store, point)
        still_open = await erasure_replay.still_open(store)
        redactions = await restore_reconcile.redactions_lost_by(store, after)
        indexes = await knowledge_reconcile.count_document_indexes()
        # A dataset's rows live in ClickHouse alone too, and only an ingest builds them.
        lost: list[dict[str, Any]] = []
        if store == "clickhouse":
            lost = await knowledge_reconcile.dataset_sources_lost(after)
        step.rows = len(erasures) + len(still_open) + len(redactions) + len(lost)
    print(f"restored: {store}, point {point.isoformat()}, counting from {after.isoformat()}")
    print(f"  erasures completed since, to run again: {len(erasures)}")
    for e in erasures:
        scope = shown_scope(e["scope_type"], e["scope_value"])
        print(f"    erasure {e['id']}: org {e['org']}, {e['scope_type']} {scope}")
    print(
        f"  erasures still open: {len(still_open)}, left to the recovery worker unless "
        "the restored ledger shows them ended"
    )
    print(f"  redactions to run again: {len(redactions)}")
    print(
        f"  document vector indexes to build again: {indexes}, searches scanning until each "
        "is ready"
    )
    for s in lost:
        print(
            f"  to ingest again (its datasets may miss rows): org {s['org']}, "
            f"namespace {s['namespace']}, source_uri {s['source_uri']}"
        )
    return erasures, still_open, redactions


async def _print_republication(after: datetime) -> None:
    """What the republication reads: the journal's window, and every head when the
    journal may lack part of it."""
    from server.memory.app import restore_reconcile
    from server.memory.store import restore_backlog

    start = restore_backlog.window_start(after)
    print(
        f"  memory republication: the journal's rows committed after {start.isoformat()} "
        f"and those delivered late after {after.isoformat()}"
    )
    if not await restore_reconcile.covers(after):
        print(
            "  the journal may lack rows committed after that (older than its horizon): "
            "every head is republished too, and its search document re-embedded where "
            "ClickHouse holds another text"
        )


@dataclass(slots=True)
class StepTime:
    """One step of a reconcile, as `--json` prints it: its start and end in UTC, its
    seconds, and the rows it handled where it counts them."""

    step: str
    started: str
    ended: str = ""
    seconds: float = 0.0
    rows: int | None = None


@contextlib.contextmanager
def timed(steps: list[StepTime], name: str) -> Iterator[StepTime]:
    """Adds step `name` to `steps` once the block ends; the block sets its `rows` where it
    counts them. A block that raises is not added."""
    step = StepTime(step=name, started=_utc_now())
    start = time.monotonic()
    yield step
    step.ended = _utc_now()
    step.seconds = round(time.monotonic() - start, 3)
    steps.append(step)


def _utc_now() -> str:
    # One width for every time: isoformat() drops the fraction when it is zero.
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _print_times(steps: list[StepTime]) -> None:
    if not steps:
        return
    print("step times:")
    for step in steps:
        rows = "" if step.rows is None else f", rows: {step.rows}"
        print(f"  {step.step}: {step.seconds:.3f} s{rows}")


# Up to this many sources of one namespace are named one by one; past it, the namespace.
_RECHUNK_SOURCES = 20


def _held_source_lines(held: list[dict[str, Any]]) -> list[str]:
    """What to run, once the deployment is up, for each held source: for an uploaded file,
    which `loom rechunk` skips, a new ingest of its original; for any other, `loom rechunk`
    by `--source-uri`, or for a namespace with many, the namespace (which rewrites only the
    documents whose live chunks differ from a cut of their text)."""
    by_ns: dict[tuple[str, str], list[str]] = {}
    lines = []
    for h in held:
        if not h["uploaded"]:
            by_ns.setdefault((h["org"], h["namespace"]), []).append(h["source_uri"])
            continue
        file = f", file {h['original_filename']}" if h["original_filename"] else ""
        lines.append(
            f"  to ingest again (an uploaded file, its chunks lost): org {h['org']}, "
            f"namespace {h['namespace']}, source_uri {h['source_uri']}{file}"
        )
    for (org, ns), uris in by_ns.items():
        base = f"loom rechunk --org {shlex.quote(org)} --namespace {shlex.quote(ns)}"
        if len(uris) <= _RECHUNK_SOURCES:
            lines += [f"  to re-chunk: {base} --source-uri {shlex.quote(u)} --apply" for u in uris]
        else:
            lines.append(
                f"  to re-chunk: {base} --apply  ({len(uris)} sources; reads every live "
                "document of the namespace and rewrites the ones without their chunks)"
            )
    return lines


async def _run_entry(run: Any) -> Any:
    """`run`'s result, or "failed" with the error printed."""
    try:
        out = await run
    except Exception as e:  # noqa: BLE001 — one entry's failure must not strand the held rest
        from server.core.error_summary import error_with_code

        print(f"  failed: {error_with_code(e)}", file=sys.stderr)
        return "failed"
    return out


def _reconcile_org_free(args: argparse.Namespace) -> OrgFree:
    """What this run does to the cell's stores: its read-only mode reads."""
    if args.dry_run:
        return reads("lists what a reconcile would write")
    return writes("reconciles a restore of the cell's own stores")
