"""Reclaiming a multi-branch repository's store: the hourly sweep, the erasure saga's
release, succession and forget steps, and the store's statistics.

A store row lives while a live member row names its chunk id or a young intent pins its
path (`server/code/store/index/store_reclaim.py`). Nothing else frees one: a member's
writer never deletes or tombstones a store row. Two paths reclaim the rest, both by
mark generation and version-bounded deletes:

1. The sweep, one pass per store under the store's lease — a repository row the same
   pass takes back is not one of them. It deletes what the previous pass marked
   (re-evaluated in each delete), then marks anew: it checks every member's eligibility,
   records the store's scan factor ρ against its admission and eviction marks with the
   member an eviction would move, and recomputes the store's statistics when the counted
   members changed, when it reclaimed rows, or when they are older than
   `code_store_stats_interval_seconds`.
2. The erasure of a member: after `code_index.purge` has dropped the member's rows,
   `code_store.release` drops its bindings, marks and reclaims at once, deletes the
   rows the insert-fed statistics views wrote under the store, refreshes the views and
   recounts the store's statistics without the member; when the member was the last,
   nothing names a row, so the store's content leaves with it (chunks, lexemes, vectors,
   member rows, state) and a re-add starts from an empty store under the same seed.
   `code_store.forget` then forgets the membership, last (tombstoning the repository
   row and clearing its trunk when no member is left). A trunk with members hands its
   role to the internal member naming the most store chunks first
   (`code_store.succession`).

With no store in the registry every pass does nothing. A pinned member the pass finds no longer
eligible leaves the store instead (`withdraw_member`: it keeps reading its own rows, its
member rows are released and the rows only it named reclaimed), and one found eligible
without member rows is published whole. A member the pass finds no longer
eligible, or the one its eviction mark picks, is moved out to content of its own
(`store_move`) once the pass has let go of the store's lease. A member with content of its own
that is eligible to share, whichever way it came to hold it (added while its repository
was not open, or moved out), joins the store again (`store_join`: pinned, published,
unpinned) while the store admits it. A member no registry entry
names is retired, not ineligible: its erasure stopped before `code_store.release`, and
moving it out would copy the store's rows into a namespace nothing indexes — the same
content twice — so it keeps the store's rows and its manifest rows alone.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any

from server.code.app.index.store_control import code_store_control
from server.code.app.index.store_control import rows as selectors
from server.code.domain.index import stores
from server.code.store.index.store_reclaim import Mark, mark_now
from server.core import org_registry
from server.observability import degradations

logger = logging.getLogger("loom.code_index.store_sweep")


def adoptable(row_version: int, mark: Mark, *, named_by_member: bool) -> bool:
    """Whether a writer may adopt an existing store row (write its member row only).
    While a generation is open, a row at or below its mark that the writer's member
    does not already name may be deleted by that generation's reclaim, so it is treated
    as absent and written fresh, above the mark. Fresh rows are never deleted and a
    marked row is never adopted."""
    if named_by_member:
        return True
    return not (mark.open and int(row_version) <= mark.mark_version)


def scan_factor(store_rows: int, held: dict[str, int]) -> float:
    """ρ: the store's chunk rows ÷ the largest member's. 0 for an empty store; a store
    with rows and no member is unbounded."""
    if store_rows <= 0:
        return 0.0
    largest = max(held.values(), default=0)
    return float("inf") if largest <= 0 else store_rows / largest


def eviction_choice(shared: dict[str, int]) -> str:
    """The member an eviction moves out: the one naming the fewest chunks another
    member also names (by name on a tie); '' with fewer than two members."""
    if len(shared) < 2:
        return ""
    return min(shared.items(), key=lambda kv: (kv[1], kv[0]))[0]


@dataclass
class StoreSweep:
    """One store's pass."""

    org: str
    store: str
    reclaimed: dict[str, int] = field(default_factory=dict)
    rho: float = 0.0
    evict: str = ""
    ineligible: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    withdraw: list[str] = field(default_factory=list)
    publish: list[str] = field(default_factory=list)
    join: list[str] = field(default_factory=list)
    stats_n: int | None = None
    skipped: str = ""


def _repo(repo: Any | None) -> Any:
    if repo is not None:
        return repo
    from server.code.store.index import CodeRepo

    return CodeRepo()


async def _pinned_eligibility(
    rows: list[dict[str, Any]], org: str, store: str, held: dict[str, int]
) -> tuple[list[str], list[str]]:
    """The store's pinned members the pass must act on: `(withdraw, publish)`. A pinned
    member that is no longer eligible to share but still has member rows names chunks of
    its own through the store, so its siblings' readers could read them: it is withdrawn.
    One that is eligible and has no member rows (withdrawn, or never published) is
    published. A member no entry names is retired, and its erasure releases it."""
    pinned = sorted(selectors.pinned_members(rows, org, store))
    ready = await selectors.eligible(org, pinned)
    gone = await _retired(org, set(pinned) - set(ready))
    withdraw = [m for m in pinned if m not in ready and m not in gone and held.get(m, 0) > 0]
    publish = [m for m in ready if held.get(m, 0) == 0]
    return withdraw, publish


async def _joiners(
    rows: list[dict[str, Any]], org: str, store: str, admits: bool, repo: Any
) -> list[str]:
    """The members the pass turns into store readers (`store_join`): those it began and has
    not finished, and, while the store admits a member (its scan factor is at or below the
    admission mark) and every live process reads stores, the members with content of their
    own that are eligible to share now. Not one a move out is under way for."""
    control = code_store_control(repo)
    candidates = await control.join_candidates(rows, org, store, admits=admits)
    moving = {ns for o, ns in await control.pending_moves() if o == org}
    return sorted(set(await selectors.eligible(org, candidates)) - moving)


async def _retired(org: str, ineligible: set[str]) -> set[str]:
    """Those of `ineligible` no entry names any more: an index retired, its erasure
    stopped before `code_store.release` (`code.repo.remove` deactivates the entry
    before the erasure gate can refuse the call). Such a member keeps its content in
    the store: a move out copies the store's rows into a namespace nothing indexes,
    the same content twice, while the member rows still name the store and pin it.
    Only a member a live entry still names is moved out — its readers changed."""
    from server.code.domain.index.repos import repo_for_namespace

    return {m for m in ineligible if repo_for_namespace(org, m) is None}


def _marks(row: dict[str, Any]) -> tuple[float, float]:
    """The store's admission and eviction marks: as recorded at creation, else the
    deployment's settings."""
    from server.settings import settings

    admit = float(row.get("rho_admit") or 0) or float(settings.code_store_rho_admit)
    evict = float(row.get("rho_evict") or 0) or float(settings.code_store_rho_evict)
    return admit, evict


def _grace_s() -> float:
    from server.settings import settings

    return float(settings.code_store_intent_grace_seconds)


def _stats_due(record: tuple[list[str], int] | None, eligible: list[str], changed: bool) -> bool:
    from server.settings import settings

    if record is None or changed or record[0] != sorted(eligible):
        return True
    age_s = time.time() - record[1] / 1_000_000_000
    return age_s >= float(settings.code_store_stats_interval_seconds)


async def sweep_store(
    org: str, row: dict[str, Any], rows: list[dict[str, Any]], *, repo: Any | None = None
) -> StoreSweep:
    """One pass over store `row`: reclaim what the previous pass marked, then check
    the members, record ρ and mark anew. Skipped while another holder has the lease."""
    repo = _repo(repo)
    store = str(row["namespace"])
    out = StoreSweep(org=org, store=store)
    control = code_store_control(repo)
    lease = await control.try_store_lock(org, store)
    if lease is None:
        out.skipped = "busy"
        return out
    try:
        # The pass's snapshot may predate a removal: a store taken back since has no state
        # for the pass to write (nothing would ever read or clear it).
        rows = await control.read_rows()
        current = selectors.repository_row(rows, org, store)
        if current is None or not current.get("active"):
            out.skipped = "retired"
            return out
        mark = await repo.store_mark(org, store)
        if mark.open:
            out.reclaimed = await repo.reclaim_store_rows(org, store, mark.mark_version, _grace_s())
            mark = replace(mark, open=False)
            await repo.set_store_mark(org, store, mark)
        members = selectors.members(rows, org, store)
        eligible = await selectors.eligible(org, members)
        # A member no entry names is retired, not ineligible: its content stays in the
        # store (a move out would copy it into what the erasure is about to purge).
        retired = await _retired(org, set(members) - set(eligible))
        out.retired = sorted(retired)
        out.ineligible = sorted(set(members) - set(eligible) - retired)
        total, held, shared = await repo.store_shape(org, store)
        out.rho = scan_factor(total, held)
        out.withdraw, out.publish = await _pinned_eligibility(rows, org, store, held)
        admit, evict = _marks(row)
        out.join = await _joiners(rows, org, store, 0 <= out.rho <= admit, repo)
        if out.rho > evict:
            skip = retired | selectors.pinned_members(rows, org, store)
            out.evict = eviction_choice({m: n for m, n in shared.items() if m not in skip})
        await repo.record_store_rho(
            org,
            store,
            {
                "rho": out.rho if out.rho != float("inf") else -1.0,
                "store_rows": total,
                "members": held,
                "admit": admit,
                "evict": evict,
                "evict_member": out.evict,
                "ineligible": out.ineligible,
                "retired": out.retired,
            },
        )
        record = await repo.store_stats_record(org, store)
        if _stats_due(record, eligible, any(out.reclaimed.values())):
            out.stats_n = await repo.recompute_store_stats(org, store, eligible)
        await repo.set_store_mark(org, store, mark_now(mark))
    finally:
        await control.release_store_lock(lease)
    return out


async def backfill_repositories(
    *, repo: Any | None = None, refused: list[str] | None = None
) -> list[str]:
    """The upgrade backfill: every repository that holds two or more self-service indexes
    and has indexes no store holds gets them into its store while they serve. A repository
    with no store is given one (`convert_to_store`: its trunk, the first indexed branch in
    the repository's branch order (`trunk_order`: `main` or `master`, then the newest
    release), becomes a pinned member and the store takes the seed its chunk ids were
    computed with, and records it as the repository's trunk); a repository whose store
    already names some of its indexes brings the others in (`backfill_members`). Every one
    joins pinned: it keeps its own rows as its read path, nothing in its namespace moves,
    and its own ingest pass publishes it into the store.
    Idempotent: a repository whose indexes all have a member row is left alone.

    A store is created only while every live process reads stores (`store_fleet`): until
    then the repository waits for a later pass. One repository's failure never stops the
    others. A repository of an org in `refused` (suspended on this cell) is left for
    a later pass. Returns the namespaces that joined in this pass."""
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.remote import repo_key
    from server.code.domain.index.repos import RegistryUnread, configured_repos, trunk_order
    from server.core.errors import OverloadedError

    repo = _repo(repo)
    control = code_store_control(repo)
    await reg.read_stores()
    try:
        configured = configured_repos()
    except RegistryUnread:
        # A process that has not read the registry (a worker that started late) reads it
        # now; one that cannot waits for the next pass.
        await reg.read_registry()
        try:
            configured = configured_repos()
        except RegistryUnread:
            return []
    groups: dict[tuple[str, str], list[Any]] = {}
    for c in configured:
        if c.source == "registry":
            groups.setdefault((c.org, repo_key(c.repo, c.git_remote)), []).append(c)
    joined: list[str] = []
    for (org, key), entries in sorted(groups.items()):
        if not org_registry.takes_work(org, refused):
            continue
        entries.sort(key=trunk_order)
        outside = [c for c in entries if stores.member(org, c.namespace) is None]
        if len(entries) < 2 or not outside:
            continue
        try:
            held = [c for c in entries if stores.member(org, c.namespace) is not None]
            if held:
                member = stores.member(org, held[0].namespace)
                if member is not None:
                    joined += await control.backfill_members(org, held[0], member.repository)
                continue
            indexed = [
                c for c in entries if str(await repo.get_state(org, c.namespace, "git_head") or "")
            ]
            if not indexed:
                continue
            await control.convert_to_store(org, indexed[0])
            joined += [c.namespace for c in entries]
        except OverloadedError:
            logger.info("store backfill: %s waits for every process to read stores", key)
        except Exception as e:  # noqa: BLE001 — one repository's failure never stops the others
            logger.warning("store backfill: %s failed: %s: %s", key, type(e).__name__, e)
    if joined:
        logger.info("store backfill: %d indexes joined their repository's store", len(joined))
    return joined


async def sweep_all(*, repo: Any | None = None) -> list[StoreSweep]:
    """Every active store's pass, then the moves: each member a pass found no longer
    eligible or picked for eviction, and every move under way, steps out of its store
    (`store_move`). The pass starts with the upgrade backfill (`backfill_repositories`), so
    a repository that held several indexes before it had a store forms one here. Nothing
    when the registry holds no store and no repository holds two indexes."""
    repo = _repo(repo)
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        return []
    await backfill_repositories(repo=repo, refused=refused)
    rows = list(
        org_registry.taken(
            await code_store_control(repo).read_rows(), refused, lambda r: str(r.get("org", ""))
        )
    )
    # A row this pass takes back is finished here: the snapshot still calls it active, so
    # sweeping it would write the state rows (`rho`, the statistics, the mark) the reap
    # just deleted, and no member is left to read them.
    reaped = set(await code_store_control(repo).reap_memberless(rows))
    done: list[StoreSweep] = []
    for row in rows:
        if not row.get("active") or row.get("row_kind") != stores.REPOSITORY_ROW:
            continue
        if (str(row["org"]), str(row["namespace"])) in reaped:
            continue
        org = str(row["org"])
        try:
            done.append(await sweep_store(org, row, rows, repo=repo))
        except Exception as e:  # noqa: BLE001 — one store's failure never stops the others
            logger.warning("store sweep: %s failed: %s: %s", row["namespace"], type(e).__name__, e)
            done.append(StoreSweep(org=org, store=str(row["namespace"]), skipped="failed"))
    await _moves(done, repo)
    return done


async def _moves(done: list[StoreSweep], repo: Any) -> None:
    control = code_store_control(repo)
    wanted = {(s.org, ns): s.store for s in done for ns in [*s.ineligible, s.evict] if ns}
    # A move queued before its org was suspended copies content in and changes membership:
    # it resumes when the org takes work again, as the passes above do.
    refused = await org_registry.work_refused()
    for org_ns in await control.pending_moves() if refused is not None else []:
        if org_registry.takes_work(org_ns[0], refused):
            wanted.setdefault(org_ns, "")
    for (org, ns), store in sorted(wanted.items()):
        try:
            await control.move_out(org, ns, store=store)
        except Exception as e:  # noqa: BLE001 — a move resumes from its state row next pass
            logger.warning("store move: %s failed: %s: %s", ns, type(e).__name__, e)
    for s in done:
        await _pinned_moves(s, repo)
    for s in done:
        await _joins(s, repo)
    await control.resume_unpins()


async def _pinned_moves(done: StoreSweep, repo: Any) -> None:
    """The pinned members a pass found no longer eligible leave the store, and the ones it
    found eligible without member rows are published (`store_publish`, whole: the leave
    resets the member's mark). Each is retried by the next pass."""
    from server.code.app.index import store_publish
    from server.code.app.index.entry_lock import EntryLockHeld, EntryLockUnavailable

    for ns in done.withdraw:
        try:
            await code_store_control(repo).withdraw_member(done.org, ns)
        except Exception as e:  # noqa: BLE001 — the next pass finds the member rows again
            logger.warning("store withdraw: %s failed: %s: %s", ns, type(e).__name__, e)
    for ns in done.publish:
        try:
            # Under the member's entry lease, as an ingest pass publishes: a pin, an unpin
            # or a withdrawal neither runs meanwhile nor straddles the publish.
            async with code_store_control(repo).member_write(done.org, ns):
                await store_publish.publish(done.org, ns, repo=repo)
        except (EntryLockHeld, EntryLockUnavailable):
            continue  # a pass or a toggle holds the entry: the next pass publishes
        except Exception as e:  # noqa: BLE001 — the next pass publishes again
            logger.warning("store publish: %s failed: %s: %s", ns, type(e).__name__, e)


async def _joins(done: StoreSweep, repo: Any) -> None:
    """The members with content of their own that are eligible to share become readers of
    the store (`store_join`): pinned, published, unpinned. Each is retried by the next pass."""
    control = code_store_control(repo)
    for ns in done.join:
        try:
            await control.advance_join(done.org, ns)
        except Exception as e:  # noqa: BLE001 — the next pass repeats the step
            logger.warning("store join: %s failed: %s: %s", ns, type(e).__name__, e)
            degradations.partial("code_index", "store_join_failed", e)
