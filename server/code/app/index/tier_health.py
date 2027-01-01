"""Writes an entry's tier-health record (`server.code.domain.index.tier_health`).

A failure appends to the run of failures; a success after a failure clears it. Every
tier's first success writes an ok record, whether or not the entry ever failed: the
ingest pass's fetch and ingest records as much as a compiler tier's. An entry a
compiler tier owns and found not due gets one too (`owned`), so the records of a tier
are the entries it runs. A success over a record that is already ok writes nothing, so
a healthy entry costs one state read per tier per pass (two for a current Go entry,
which reads its record first). A tier the entry no longer runs drops its record
(`forget`), so a failure it left does not read as failing for ever; the failing
record of a tier no longer run anywhere is dropped by an operator with `loom code
forget-tier`. Recording never fails the pass it describes.

It also keeps this process's snapshot of the failing tiers and of how many entries and
orgs run each tier (`refresh_failing`, on the code_repos refresh timer), which the
`code_tier_failing` health problem (`problem_rows`) and the fleet tier gauges
(`fleet_counts`) read without a ClickHouse read. The gauges count the entries of the
tiers whose worker is enabled (`enabled_tiers`); a failing record is a problem whoever
wrote it, since a tier run from cron or by `code.refresh` records the same way, except
the record of a tier switched off on Lite (`switched_off_tiers`).

It keeps the lags of the tiers with no failing record on their watermark the same way
(`passing_lags`), which the `code_tier_far_behind` problem reads.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.code.app.index.gitrepo import GitError
from server.code.app.index.untrusted_files import FileRefused
from server.code.domain.index import tier_health
from server.core.datetimes import utc_now
from server.core.errors import caller_text

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.state import IndexState
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.code_index.tier_health")


class ToolOutputError(RuntimeError):
    """A tier failure whose message is the tier's own tool output about the entry (a
    harness exit and its tail), or the tier's own words about that tool (it is missing,
    it timed out): kept in the record for its fix. `kind`, when given, is the record's
    kind, which the tier knows from what it ran or reads from the tool's output as
    printed (`output_mask.Unmasked.kind`): the message can read as another kind."""

    def __init__(self, *args: object, kind: str = "") -> None:
        super().__init__(*args)
        self.kind = kind


def error_text(error: BaseException | str) -> str:
    """The record's error, which `code.index_status` shows a viewer: a tool's or git's
    output whole (redacted later), a refused file's own words (its sizes and cap), a
    file error with the file it names, any other exception's kind, since its text can
    carry a statement or the server's address. A file's path is absolute: it shows the
    entry's reader where under the code repos root or the work directory the tier read,
    as git's own errors do."""
    if isinstance(error, ToolOutputError | GitError | FileRefused) or (
        isinstance(error, OSError) and error.filename is not None
    ):
        return f"{type(error).__name__}: {error}"
    if isinstance(error, BaseException):
        return caller_text(error)
    return str(error)


async def record(
    repo: CodeRepo, org: str, ns: str, tier: str, error: BaseException | str | None = None
) -> tier_health.TierHealth | None:
    """Record one pass of `tier` on the entry: ok when `error` is None, else failed.
    Returns the record written, or None when nothing was written."""
    key = tier_health.state_key(tier)
    try:
        prev = tier_health.parse(tier, await repo.get_state(org, ns, key))
        if error is None:
            if prev is not None and prev.state == "ok":
                return None
            new = tier_health.recovered(tier, utc_now())
        else:
            kind = error.kind if isinstance(error, ToolOutputError) else ""
            new = tier_health.failed(prev, tier, error_text(error), utc_now(), kind=kind)
        await repo.set_state(org, ns, key, new.to_json(), detail=new.kind)
    except Exception as e:  # noqa: BLE001 — a health record never fails the pass it describes
        logger.warning("tier health %s/%s %s not recorded: %s", org, ns, tier, e)
        return None
    if new.failing:
        logger.warning(
            "tier %s of %s/%s failing (%s, %d passes since %s): %s",
            tier,
            org,
            ns,
            new.kind,
            new.failed_passes,
            new.failing_since,
            new.fix,
        )
    return new


async def failing_kind(repo: CodeRepo, org: str, ns: str, tier: str) -> str:
    """The kind of the entry's failing `tier` record; '' when it is not failing or cannot
    be read."""
    try:
        health = tier_health.parse(tier, await repo.get_state(org, ns, tier_health.state_key(tier)))
    except Exception as e:  # noqa: BLE001 — a health read never fails the pass it serves
        logger.warning("tier health %s/%s %s not read: %s", org, ns, tier, e)
        return ""
    return health.kind if health is not None and health.failing else ""


async def note_unavailable(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    error: str,
    *,
    kind: str = "dependency_unavailable",
) -> None:
    """Note that the tier's run left out what it could not build (`error` names it): a
    note of `kind` (`tier_health.unavailable`). Written, and logged, only when the note
    is new or says something else; never fails the pass it describes. The next run that
    builds without such a failure clears it (`record` with no error)."""
    key = tier_health.state_key(tier)
    try:
        prev = tier_health.parse(tier, await repo.get_state(org, ns, key))
        new = tier_health.unavailable(prev, tier, error, utc_now(), kind=kind)
        if prev is not None and (prev.state, prev.kind, prev.error) == (
            new.state,
            new.kind,
            new.error,
        ):
            return
        await repo.set_state(org, ns, key, new.to_json(), detail=new.kind)
    except Exception as e:  # noqa: BLE001 — a health record never fails the pass it describes
        logger.warning("tier health %s/%s %s not recorded: %s", org, ns, tier, e)
        return
    logger.warning("tier %s of %s/%s: %s. %s", tier, org, ns, new.error, new.fix)


# (org, namespace, tier) of the entries this process saw holding a record (`owned`).
_HELD: set[tuple[str, str, str]] = set()


async def owned(repo: CodeRepo, org: str, ns: str, tier: str) -> None:
    """Give an entry the tier owns, and found not due, an ok record when it holds none,
    so the tier's records count every entry it runs. One state read per entry and tier
    in a process's lifetime; a write only for an entry with no record."""
    if (org, ns, tier) in _HELD:
        return
    key = tier_health.state_key(tier)
    try:
        if not await repo.get_state(org, ns, key):
            new = tier_health.recovered(tier, utc_now())
            await repo.set_state(org, ns, key, new.to_json(), detail=new.kind)
    except Exception as e:  # noqa: BLE001 — a health record never fails the pass it describes
        logger.warning("tier health %s/%s %s not recorded: %s", org, ns, tier, e)
        return
    _HELD.add((org, ns, tier))


async def forget(repo: CodeRepo, org: str, ns: str, tiers: tuple[str, ...]) -> tuple[str, ...]:
    """Drop the records of `tiers` on an entry that no longer runs them. One state read
    per tier; a write only where a record is left. Returns the tiers whose read or write
    failed (logged, never raised)."""
    failed: list[str] = []
    for tier in tiers:
        _HELD.discard((org, ns, tier))
        key = tier_health.state_key(tier)
        try:
            if await repo.get_state(org, ns, key):
                await repo.set_state(org, ns, key, "", detail="not run")
        except Exception as e:  # noqa: BLE001 — a health record never fails the pass it describes
            logger.warning("tier health %s/%s %s not dropped: %s", org, ns, tier, e)
            failed.append(tier)
    return tuple(failed)


@dataclass(frozen=True)
class FailingTier:
    """One failing tier of one entry, as the health problem reads it."""

    org: str
    namespace: str
    health: tier_health.TierHealth
    lag_commits: int
    repo: str  # owner/name
    branch: str
    # restricted by its repository entry or directory row, or unreadable: no admin
    # role reads which entry it is
    restricted: bool


# The worker whose passes write each tier's records; `loom code entry-lock --tier` writes
# them too, around an operator's harness run.
RECORDED_BY: dict[str, str] = {
    "fetch": "code_ingest",
    "ingest": "code_ingest",
    "clang": "code_scip_delta",
    "clang_full": "code_scip_full",
    "typescript": "code_scip_ts_delta",
    "go": "code_scip_go_delta",
    "python": "code_scip_py_delta",
    "jvm": "code_scip_jvm_delta",
}


def enabled_tiers() -> frozenset[str]:
    """The tiers whose worker is enabled. An ok record stays until the worker drops it
    (`forget`), so a tier's records count the entries it runs only while its worker
    does."""
    from server.workers.registry import enabled_worker_names

    enabled = set(enabled_worker_names())
    return frozenset(tier for tier, worker in RECORDED_BY.items() if worker in enabled)


def switched_off_tiers() -> frozenset[str]:
    """The compiler tiers whose worker runs nowhere (`registry.runs_nowhere_else`): the
    record such a worker left is not a live failure. Empty on a server."""
    from server.workers.registry import runs_nowhere_else

    if not runs_nowhere_else():
        return frozenset()
    return frozenset({*tier_health.COMPILER_TIERS, "clang_full"} - enabled_tiers())


# Record tiers whose worker only moves a watermark another worker set: the clang delta
# skips an entry until code_scip_full seeds `scip_commit` (`scip_delta._run_repo`)
_ADVANCES_ONLY = frozenset({"clang"})


def unfed_producers(cfg: RepoConfig | None = None) -> frozenset[str]:
    """The compiler tiers nothing here can give `cfg` a first run while code_scip_apply,
    which applies an uploaded index for any tier, is off: every worker of the tier that can
    run it first is switched off on Loom Lite (`switched_off_tiers`; the clang delta only
    moves a watermark code_scip_full set), cannot run on this platform where no other host
    runs it (`compiler_tier.platform_skip`) or skips this entry, without the sandbox or by the
    rule of an entry added by path (`compiler_tier.unsandboxed_reason`, as this process's
    probe answered; web and workers pods share one image and security context, and before a
    probe no worker is taken to skip). A readiness check waits on such a tier only once it has
    a watermark. The status names the switch of a tier switched off; one whose only worker on
    is the clang delta gets the generic warning that it has not run, which lists its
    workers."""
    from server.code.app.index.compiler_tier import (
        BUILDS_REPO_CODE,
        platform_skip,
        unsandboxed_reason,
    )
    from server.code.app.index.sandbox import sandbox_state
    from server.code.domain.index.compiler_tiers import TIERS
    from server.workers.registry import enabled_worker_names, runs_nowhere_else

    if "code_scip_apply" in enabled_worker_names():
        return frozenset()
    off = switched_off_tiers()
    sandbox = sandbox_state() is not False

    def skips(worker: str) -> bool:
        if runs_nowhere_else() and platform_skip(worker):
            return True
        return cfg is not None and bool(
            unsandboxed_reason(cfg, runs_repo_code=worker in BUILDS_REPO_CODE, sandbox=sandbox)
        )

    out = set()
    for spec in TIERS:
        seeds = {
            tier: worker
            for tier, worker in RECORDED_BY.items()
            if worker in spec.workers and tier not in _ADVANCES_ONLY
        }
        if seeds and all(tier in off or skips(worker) for tier, worker in seeds.items()):
            out.add(spec.producer)
    return frozenset(out)


# The failing tiers of every entry, as this process last read them: the health probe
# reads this snapshot and never ClickHouse. None until the first read.
_FAILING: tuple[FailingTier, ...] | None = None
# tier -> (entries running it, their distinct orgs), read with `_FAILING`.
_RUNNING: dict[str, tuple[int, int]] = {}
# tier -> the known lag above 0 of each entry that runs the tier with no failing record on
# its watermark (`_refresh_behind`), read after `_FAILING`; None until the first read.
_BEHIND: dict[str, tuple[int, ...]] | None = None


async def refresh_failing(ch: Any | None = None) -> None:
    """Re-read the tier-health records in one statement and keep the configured
    entries': per tier, how many entries and orgs hold one, and the failing records;
    then, for the failing ones, how far behind each is (`_published_lag`) and whether
    the entry is restricted. Only a tier whose worker is enabled counts entries: fetch
    and ingest on every configured entry this deployment indexes itself, counted from
    the configuration; a compiler tier on the entries holding its record; clang_full on
    clang's, or on its own while the clang delta worker is off. A failing record counts
    whoever wrote it: it stays until a pass of its tier succeeds or drops it (`forget`).
    Called on the code_repos refresh timer. A record of an entry no longer configured
    (removed from the config, or retired), of a tier switched off on Lite
    (`switched_off_tiers`), or kept while code intelligence is off, is not a problem:
    nothing runs it. Until the registry is first read, which entries are configured is
    unknown, and the snapshot stays as it was. The lags of the tiers with no failing record
    on their watermark are read after it (`_refresh_behind`). Never raises: a failed read
    keeps the last snapshot."""
    global _FAILING, _RUNNING, _BEHIND
    from server.code.domain.index.repos import configured_repos, derived_once, externally_indexed
    from server.code.store.index import CodeRepo
    from server.settings import settings

    if not settings.code_intel_enabled:
        # nothing runs a tier: no record is a live failure and no tier trails
        _FAILING, _RUNNING, _BEHIND = (), {}, {}
        return
    from server.code.app.index import repo_registry

    if not repo_registry.registry_read():
        return  # which entries are configured is unknown: the snapshot stays as it was
    try:
        store = CodeRepo(ch)
        enabled = enabled_tiers()
        # the entries are listed, then each failing tier's entry is asked whether it is restricted
        with derived_once():
            configured = {(c.org, c.namespace): c for c in configured_repos()}
            local = [c for c in configured.values() if not externally_indexed(c)]
            running: dict[str, tuple[int, int]] = {
                tier: (len(local), len({c.org for c in local}))
                for tier in ("fetch", "ingest")
                if tier in enabled
            }
            off = switched_off_tiers()
            failing: list[tuple[str, str, tier_health.TierHealth]] = []
            held: dict[str, set[tuple[str, str]]] = {}
            for row in await store.tier_records(tier_health.STATE_PREFIX):
                org, ns, tier = str(row["org"]), str(row["namespace"]), str(row["tier"])
                if (org, ns) not in configured or tier in off:
                    continue
                if tier in enabled:
                    held.setdefault(tier, set()).add((org, ns))
                health = tier_health.parse(tier, str(row["failing"] or ""))
                if health is not None and health.failing:
                    failing.append((org, ns, health))
            for tier, entries in held.items():
                if tier not in ("fetch", "ingest"):
                    running[tier] = (len(entries), len({org for org, _ in entries}))
            if "clang_full" in enabled:
                running["clang_full"] = running.get("clang") or running.get("clang_full", (0, 0))
            states = await store.all_state_many(sorted({(o, n) for o, n, _ in failing}))
            out = []
            for org, ns, health in failing:
                cfg = configured[(org, ns)]
                out.append(
                    FailingTier(
                        org,
                        ns,
                        health,
                        _published_lag(states.get((org, ns)) or {}, health.tier),
                        cfg.repo,
                        cfg.git_branch,
                        await _restricted(org, ns),
                    )
                )
        _FAILING = tuple(sorted(out, key=lambda f: (f.org, f.namespace, f.health.tier)))
        _RUNNING = {tier: n for tier, n in running.items() if n[0] > 0}
        failing_marks = {
            (o, n, tier_health.WATERMARK_FOR_TIER[h.tier])
            for o, n, h in failing
            if h.tier in tier_health.WATERMARK_FOR_TIER
        }
        await _refresh_behind(store, local, failing_marks)
    except Exception as e:  # noqa: BLE001 — the health signal keeps its last reading
        logger.warning("tier health: failing tiers not re-read: %s", e)


async def _refresh_behind(
    store: CodeRepo, entries: list[RepoConfig], failing_marks: set[tuple[str, str, str]]
) -> None:
    """Per tier, the known lags above 0 of `entries` whose tier has no failing record on its
    watermark (`failing_marks`), from one read of every entry's lag rows. Never raises: a
    failed read keeps the last lags."""
    global _BEHIND
    from server.code.app.index.tier_lags import lag_tiers, max_age_s
    from server.code.domain.index import tier_lags

    states: dict[tuple[str, str], IndexState] = {(c.org, c.namespace): {} for c in entries}
    tiers = lag_tiers()
    if not states or not tiers:
        _BEHIND = {}
        return
    keys = [*tier_lags.LAG_STATE_KEYS, *(tier_health.state_key(t) for t in tier_lags.LAG_TIERS)]
    try:
        rows, _ = await store.state_rows_for_keys(keys)
    except Exception as e:  # noqa: BLE001 — the health signal keeps its last reading
        logger.warning("tier health: tier lags not re-read: %s", e)
        return
    for key, by_entry in rows.items():
        for pair, row in by_entry.items():
            if pair in states:
                states[pair][key] = row
    now, age = utc_now(), max_age_s()
    behind: dict[str, list[int]] = {}
    for (org, ns), state in states.items():
        for tier, lag in tier_lags.entry_lags(state, tiers=tiers, now=now, max_age_s=age):
            if lag > 0 and (org, ns, tier_health.WATERMARK_FOR_TIER[tier]) not in failing_marks:
                behind.setdefault(tier, []).append(lag)
    _BEHIND = {tier: tuple(lags) for tier, lags in behind.items()}


def passing_lags() -> dict[str, tuple[int, ...]] | None:
    """Per tier, the lags the last read found where the tier has no failing record on its
    watermark (`_refresh_behind`); None until the first read."""
    return None if _BEHIND is None else dict(_BEHIND)


async def _restricted(org: str, ns: str) -> bool:
    """Whether the entry is restricted; True when its classification cannot be read."""
    from server.auth.directory import ClassificationUnavailable
    from server.identity.app.namespace_classification import is_restricted

    try:
        return await is_restricted(org, ns)
    except ClassificationUnavailable:
        return True


def _published_lag(state: IndexState, tier: str) -> int:
    """How far the watermark `tier` advances trails the tip the ingest pass last fetched,
    as that pass counted it (`tier_lags.known_lag`). -1 for the fetch tier or when
    unknown."""
    from server.code.app.index.tier_lags import max_age_s
    from server.code.domain.index import tier_lags

    key = tier_health.WATERMARK_FOR_TIER.get(tier, "")
    if not key:
        return -1
    return tier_lags.known_lag(state, key, utc_now(), max_age_s())


def reset_for_tests() -> None:
    global _FAILING, _RUNNING, _BEHIND
    _FAILING, _RUNNING, _BEHIND = None, {}, None
    _HELD.clear()


def fleet_counts(now: datetime | None = None) -> dict[str, dict[str, Any]] | None:
    """Per tier this deployment runs: the entries and orgs running it, the entries the
    `code_tier_failing` problem reports per (kind, owner, severity), every kind and both
    severities listed with their zeros, and the distinct orgs with an operator or shared
    failing entry. Entry counts only, never which entry. None until the first read."""
    from server.settings import settings

    snap = _FAILING
    if snap is None:
        return None
    at = now or utc_now()
    out: dict[str, dict[str, Any]] = {}
    failing_orgs: dict[str, set[str]] = {}
    for tier, (entries, orgs) in _RUNNING.items():
        failing = {
            (kind, owner, level): 0
            for kind, owner in tier_health.OWNER_BY_KIND.items()
            for level in ("warn", "error")
        }
        out[tier] = {"entries": entries, "orgs": orgs, "failing": failing}
        failing_orgs[tier] = set()
    for f in snap:
        counts = out.get(f.health.tier)
        level = tier_health.severity(
            f.health,
            f.lag_commits,
            at,
            warn_passes=settings.code_tier_failing_warn_passes,
            warn_hours=settings.code_tier_failing_warn_hours,
            error_lag_commits=settings.code_tier_failing_error_lag_commits,
        )
        if counts is None or not level:
            continue
        kind = tier_health.fleet_kind(f.health.kind)
        owner = tier_health.owner(kind)
        counts["failing"][(kind, owner, level)] += 1
        if owner != "tenant":
            failing_orgs[f.health.tier].add(f.org)
    for tier, counts in out.items():
        counts["failing_orgs"] = len(failing_orgs[tier])
    return out


def problem_rows(now: datetime | None = None) -> tuple[dict[str, Any], ...] | None:
    """The failing tiers past the warn threshold, as the `code_tier_failing` health
    problem reads them (plain rows: the problem collector imports no code plane), errors
    first, then by what each line says. None until this process first read the records."""
    from server.code.domain.index.repos import derived_once
    from server.identity.app.namespace_classification import is_restricted_cached
    from server.settings import settings

    snap = _FAILING
    if snap is None:
        return None
    at = now or utc_now()
    rows = []
    with derived_once():  # each tier the snapshot holds as standard is asked again
        for f in snap:
            level = tier_health.severity(
                f.health,
                f.lag_commits,
                at,
                warn_passes=settings.code_tier_failing_warn_passes,
                warn_hours=settings.code_tier_failing_warn_hours,
                error_lag_commits=settings.code_tier_failing_error_lag_commits,
            )
            if level:
                rows.append(
                    {
                        "org": f.org,
                        "namespace": f.namespace,
                        "tier": f.health.tier,
                        "kind": f.health.kind,
                        "since": f.health.failing_since,
                        "failed_passes": f.health.failed_passes,
                        "lag_commits": f.lag_commits,
                        "reason": tier_health.reason(f.health.kind),
                        # read again here: a restriction made since the snapshot holds now,
                        # and a snapshot kept through failed refreshes cannot hold it open
                        "restricted": f.restricted or is_restricted_cached(f.org, f.namespace),
                        # only a reader who may see the entry reads repo, branch and error
                        "repo": f.repo,
                        "branch": f.branch,
                        "error": tier_health.error_line(f.health.kind, f.health.error),
                        # the kind's fix without the repository it names: the problem is public
                        "fix": tier_health.fix_for(f.health.kind, f.health.error, name_where=False),
                        "severity": level,
                    }
                )
    # errors first, then by what the line itself says, never by which entry it is: the
    # anonymous answer lists the rows in this order, and an order by entry would place
    # a restricted entry among the ones a platform admin sees named
    return tuple(
        sorted(
            rows,
            # every field the line and its fix show: only lines that read the same tie
            key=lambda r: (
                r["severity"] != "error",
                r["tier"],
                r["since"],
                -r["failed_passes"],
                r["reason"],
                r["lag_commits"],
                r["fix"],
            ),
        )
    )
