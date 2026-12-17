"""A new branch built from its base, instead of from every file.

`code.repo.add_branch` records the indexed branches a new branch may be built from (the
namespace's control-state document at `choose`, the candidates in it; `branch_base.seed_bases`;
`seed_state` holds the document's layout). The first-index leg of the ingest pass then builds
the branch here, one step per call, resumed from the document's phase. Each step is one
compare-and-set on the document: the intent first, the content work, which a repeat redoes,
then the completion:

1. choose: of the candidates `base_refusal` lets through (a settled base: indexed,
   no first index under way; what it still owes is carried), the one whose
   manifest differs from the branch head in the fewest files, when those files are at
   most `code_seed_max_differing_share` of the files the two hold between them. None
   qualifies, or the nearest is farther: the branch takes the full build
   (`bootstrap.index_slice`) and the reason is recorded in the cursor's detail
   (`_give_up`).
2. copy: under the branch's and the base's entry locks, the base's live rows are copied
   server-side (`SeedCopyMixin`): the manifest, then the chunk rows, then the fast-tier
   graph. The branch keeps the base's chunk-id seed, so the copied rows keep their ids.
   What the base owes is copied with them (`CARRIED`): the dependents queue, the record
   of dependents steps still owed, the second edge pass, the extractor stamps with the
   stamp migration's cursor. The base's `git_head`, write mark and those rows are read
   before and after the copy; when any moved, the copy is tombstoned and taken again.
3. heal: the copied manifest is reconciled at the branch head
   (`reconcile.find_stale_paths`): files whose blob differs are re-indexed, files only
   the branch has are indexed, files only the base has are retired, and each batch's
   name changes re-resolve the files that depend on them, with the per-call cap raised
   to the queue's size. As in the reconcile, each batch's symbols are recorded before
   its writes (`reconcile.owe_dependents`) and the step takes its delta from the rows
   against that record (`resolve_owed_dependents`), so a build that dies between the
   writes and the step, or whose step fails, runs it on its next call.
4. edges: the second edge pass, edges-only in path order from the document's `through`:
   over the whole manifest when the base owed it, otherwise over the files the heal
   indexed (the full build binds every file again once the name table is whole, and a
   file indexed in one pass has not been).
5. dependents: the queue the base held and the overflow of the batches
   (`dependents_pending`) is drained.
6. finish: `git_head` and the stage, as a full build's last slice. The branch keeps the
   stamps it carried, so its own migration pass, which runs once it is published,
   re-extracts what the base had not yet reached, and the first reconcile after it
   measures what the heal left, so the reconcile record is not carried.

The branch stays `indexing` with no `git_head` until the last step, and no reader sees its
rows until the document says `done` (`common.seeding`). Compiler tiers are
not copied: a branch built from a base runs them in full.
"""

from __future__ import annotations

import bisect
import logging
import time
from typing import Any

from server.code.app.index import id_seed, seed_state, store_publish
from server.code.app.index.seed_access import access_refusal
from server.code.app.index.seed_state import (
    CHOOSE,
    COPY,
    DEPENDENTS,
    EDGES,
    FINISH,
    GIVING_UP,
    HEAL,
)
from server.code.app.index.store_control import code_store_control
from server.code.domain.index import stores
from server.core import leases
from server.settings import settings

logger = logging.getLogger("loom.code_index.seed")

# Why a base that publishes into the store is not yet one to build from: the branch waits
# for it (its first index starts when the base's published marker names its head).
PUBLISHING = "its rows are not yet published into the store"
# The detail of the `git_head` row the seed's own finish writes (`bootstrap.finish_first_index`):
# any other build that finishes the branch leaves its own, so a `finish` phase over a head
# written by one of those is not the seed publishing (`publishing`).
SEEDED_HEAD = "seeded"
# Tries of the copy in one call while the base keeps moving under it; the next pass
# tries again.
_COPY_TRIES = 3
# Heals of one path before the build stops asking for it (the reconcile retries it once
# the branch is published).
_HEAL_TRIES = 2
_EDGES_OWED_KEY = "backfill_edges_owed:index"
_STAMP_PREFIX = "extractor_stamp"
# The reconcile detail's (path -> blob) map of files ingest refused.
_UNINDEXABLE = "unindexable"
# The reconcile detail's paths whose copied payload a spent try already retired: a retired
# path reads as missing on every pass, and the tombstone runs once.
_RETIRED = "retired"
# path -> whether the ingest that wrote its error row left no usable payload: the heal's
# per-file verdict, persisted when it decides, so a restart with mixed chunk versions
# retires by that verdict and not by re-deriving from chunk versions.
_PAYLOAD_EMPTY = "payload_empty"
# The base is between a commit's slices and its `git_head` write (`pass_stream.SLICE_KEY`):
# a copy taken now would take one commit's rows under another's head.
MID_COMMIT = "it is mid-commit"


def _value(state: Any, key: str) -> str:
    return str((state.get(key) or {}).get("value") or "")


def same_repository(base: Any, cfg: Any) -> bool:
    """Same org, same repository and the same remote."""
    from server.code.domain.index.remote import repo_key

    return (
        base.org == cfg.org
        and base.git_remote == cfg.git_remote
        and repo_key(base.repo, base.git_remote) == repo_key(cfg.repo, cfg.git_remote)
    )


def _prefix_set(cfg: Any) -> list[str]:
    """The path prefixes an entry indexes, the whole tree as none."""
    return sorted(p for p in cfg.path_prefixes if p)


def _same_profile(base: Any, cfg: Any) -> bool:
    """The path prefixes and the entry's exclusion rules a reconcile cannot see through:
    a copied path the branch's own rules leave out would never be retired. No prefix and
    the empty prefix are the same rule, the whole tree (`denylist.under_prefixes`): an
    operator entry names it `("",)`, a registry row holds none."""
    return (
        _prefix_set(base) == _prefix_set(cfg)
        and sorted(base.exclude) == sorted(cfg.exclude)
        and bool(getattr(base, "exclude_generated", True))
        == bool(getattr(cfg, "exclude_generated", True))
        and sorted(getattr(base, "embed_exclude", ()) or ())
        == sorted(getattr(cfg, "embed_exclude", ()) or ())
    )


def _content_matches(base: Any, cfg: Any) -> bool:
    """Whether the base's rows can be copied into `cfg`. A branch the registry does not
    hold yet (the add's check) joins the store its repository has or is about to get. A
    member that reads through its store is built from a base that holds member rows: a
    member of that store that reads through it, or a pinned one (it publishes its own rows
    as member rows first). Not from a member that keeps content of its own and is not
    pinned (an index the sweep moved out of the store): it holds no member rows, so the
    copy would take its manifest and none of its chunks. A member with content of its own,
    a pinned one included, is built from a base whose chunk rows are its own (a pinned
    member's are). A pinned branch is not built from a member that reads through the store:
    its chunk rows would have to be materialised from the store's, which a full build does
    at the same result."""
    from server.code.domain.index.repos import repo_for_namespace

    target = stores.member(cfg.org, cfg.namespace)
    source = stores.member(base.org, base.namespace)
    if target is None:
        # An index of its own that no store holds is built from one that none holds either.
        return source is None or repo_for_namespace(cfg.org, cfg.namespace) is None
    if source is None or source.repository != target.repository:
        return False
    if target.store and not target.pinned:
        return bool(source.store or source.pinned)
    return not (source.store and not source.pinned)


def carries(key: str) -> bool:
    """Whether the copy hands the `key` state row of the base to the branch: what the
    base owes and the extractor stamps its rows are at."""
    from server.code.app.index.dependents import OWED_KEY, PENDING_KEY

    return key in (PENDING_KEY, OWED_KEY, _EDGES_OWED_KEY) or key.startswith(_STAMP_PREFIX)


async def settled_index_refusal(repo: Any, org: str, ns: str) -> str:
    """Why the index of (org, ns) is not a settled one to take rows from or to stamp as
    published; '' when it is: it has a `git_head`, no commit is mid-slices
    (`pass_stream.SLICE_KEY`), and no first index or build is under way (a bootstrap
    cursor, or a stage of `queued`, `cloning` or `indexing`). A base to build from
    (`base_refusal`) and a member to publish into its store (`store_publish.publish`,
    `store_publish.published_at_head`) are held to this one rule."""
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY
    from server.code.app.index.pass_stream import SLICE_KEY as COMMIT_SLICE
    from server.code.domain.index.state import STAGE_KEY
    from server.core.ch import sequential_reads

    # A decision read: a replica behind the ingest's last write would call an index that
    # is mid-commit settled (the publication stamps over it).
    with sequential_reads():
        state = await repo.all_state(org, ns)
    if not _value(state, "git_head"):
        return "it has no index yet"
    if _value(state, COMMIT_SLICE):
        # Its commit's slices are written and its `git_head` is not: the rows it holds
        # are one commit's and the head it reports another's.
        return MID_COMMIT
    if _value(state, SLICE_KEY) or _value(state, STAGE_KEY) in ("queued", "cloning", "indexing"):
        return "its first index is not finished"
    return ""


async def base_refusal(repo: Any, base: Any, cfg: Any, *, publication: bool = False) -> str:
    """Why `base` cannot seed `cfg` now; '' when it can. With `publication`, a base that
    publishes into the store the branch reads through is also refused until its published
    marker names its head (`PUBLISHING`: a wait, not a refusal to seed). The base must be
    another branch of the same repository with the same extraction profile, indexed, with
    no first index or build under way (`settled_index_refusal`). A base that is behind
    (dependents queued or owed, a second edge pass owed, files to heal, an extractor stamp
    migration in progress) is no reason to refuse: a live repository is always in some of
    those states, and the copy carries them (`carries`), so the branch converges at its
    own head as the base does at its."""
    if not same_repository(base, cfg) or base.namespace == cfg.namespace:
        return "it is not another branch of this repository"
    from server.code.store.index.content_store import member_eligible

    if not _same_profile(base, cfg):
        return "its path prefixes or exclusion rules differ"
    if not _content_matches(base, cfg):
        return "its chunk content is not where this branch's is"
    if why := await settled_index_refusal(repo, base.org, base.namespace):
        return why
    if why := await access_refusal(base, cfg):
        return why
    if _reads_base_through_store(base, cfg):
        if not await member_eligible(base.org, base.namespace):
            # A pinned base that shares nothing (an outside grant reaches it) publishes no
            # member rows, and never stands published: the branch is built another way.
            return "it shares no content with the store"
        if publication and await store_publish.awaiting_publication(
            base.org, base.namespace, repo=repo
        ):
            return PUBLISHING
    return ""


def _reads_base_through_store(base: Any, cfg: Any) -> bool:
    """Whether the branch is built from the base's member rows in the store: a pinned base
    and a branch that reads through its store."""
    target = stores.member(cfg.org, cfg.namespace)
    return bool(
        target and target.store and not target.pinned and stores.is_pinned(base.org, base.namespace)
    )


async def offer(org: str, ns: str, candidates: list[str]) -> None:
    """Record the bases a new branch may be built from (`branch_base.seed_bases`), over what
    an earlier namespace of the name left. No candidates deletes the document: a namespace
    name registered afresh starts its index in full."""
    await seed_state.offer(org, ns, candidates)
    id_seed.remember(org, ns, "")


async def clear(org: str, ns: str) -> None:
    """Nothing of a build from a base outlives a build that is not the seed's: the phase,
    the carried-from marker, the inherited chunk-id seed and the copy's row mark. A build
    that finds a seeded namespace and builds it in full computes its rows under the
    namespace's own name; a seed left armed over those rows sends the next ingest of every
    file it touches into the base's namespace, and each of them is re-chunked
    (rolling-upgrades rule 4). The base stays in the document: it records where the branch
    came from. One write."""
    await seed_state.settle(org, ns)
    id_seed.remember(org, ns, "")


async def build_step(
    cfg: Any,
    repo: Any,
    head: str,
    *,
    result: Any,
    stop_after: float | None = None,
) -> dict[str, Any] | None:
    """One call of the build from a base: its progress, or None when the branch takes
    the full build (no base recorded, none qualifies, or a full build is under way). A step
    that finds the document moved since it read it (`SeedMoved`) stops with no progress; the
    next call reads what is there."""
    try:
        return await _build_step(cfg, repo, head, result=result, stop_after=stop_after)
    except seed_state.SeedMoved as e:
        logger.info("seed: %s", e)
        return {"done": 0, "total": 0, "stage": "indexing", "partial": True}


async def _repair_stale_head(repo: Any, org: str, ns: str, observed_epoch: str) -> None:
    """A rewind that died between its advance to `heal` and its clear left the branch
    readable at the old head while the heal rewrites its rows: the next pass sees
    `heal` at the new head, skips the rewind, and would index under a live watermark.
    Repair what the crash left: the stale head goes before any heal write, under the
    same ownership discipline the rewind's clear holds."""
    if not await repo.get_state(org, ns, "git_head"):
        return

    async def _hold_heal() -> None:
        now = await seed_state.read(org, ns)
        if (
            now is None
            or str(now.body.get("phase") or "") != HEAL
            or seed_state.generation(now)[0] != observed_epoch
        ):
            raise seed_state.SeedMoved(f"{ns}: the heal was ended while it was clearing")

    await _clear_watermark(repo, org, ns, hold_ownership=_hold_heal)


async def _build_step(
    cfg: Any,
    repo: Any,
    head: str,
    *,
    result: Any,
    stop_after: float | None,
) -> dict[str, Any] | None:
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY

    org, ns = cfg.org, cfg.namespace
    detail = await seed_state.body(org, ns)
    phase = str(detail.get("phase") or "")
    if phase in ("", seed_state.DONE):
        return None
    observed_epoch = str(detail.get("epoch") or "")
    # A process that read the document at `choose` and resumes at `heal` (another
    # process chose, copied and stopped) never saw the chooser's `remember`: bind the
    # seed from the current document before any step can ingest, so unchanged chunks
    # keep the identifiers the copy gave them across processes.
    if bound := str(detail.get("chunk_id_seed") or ""):
        id_seed.remember(org, ns, bound)
    if _value(await repo.all_state(org, ns), SLICE_KEY):
        # A build that cannot read this row (or one that gave up) took the entry.
        await _give_up(
            repo, cfg, "a full build is under way", expect=(phase,), epoch=observed_epoch
        )
        return None
    if phase == GIVING_UP:
        # A give-up that stopped before it ended: the discard may not have run.
        await _give_up(
            repo,
            cfg,
            str(detail.get("full") or "an earlier give-up"),
            expect=(GIVING_UP,),
            epoch=observed_epoch,
        )
        return None
    if phase == CHOOSE:
        base = await _choose(repo, cfg, head, detail)
        if base is None:
            return None
        if base == PUBLISHING:
            # The base is still being published into the store: the branch waits (the
            # next pass asks again), it is not built in full.
            return await _progress(repo, cfg, CHOOSE, "", partial=False, waiting=PUBLISHING)
        phase, detail = COPY, {"base": base}
    base_ns = str(detail.get("base") or "")
    # Before the copy and before every step a resume can start at, finish included: the
    # base may have stopped qualifying to seed the branch since the choice or the copy.
    if why := await _barred(cfg, base_ns):
        await _give_up(repo, cfg, why, expect=(phase,), epoch=observed_epoch)
        return None
    if phase in (EDGES, DEPENDENTS, FINISH) and str(detail.get("head") or "") != head:
        # The branch moved after its heal: it is healed again at the head it is published at.
        # A resume at `finish` is covered too: its detail names the head the heal reconciled.
        # The rewind is persisted from the phase observed before the heal writes from it.
        rewound = await seed_state.advance(org, ns, HEAL, expect=(phase,), head=head, base=base_ns)
        # A refresh that settled this rewind and a full build that finished while the
        # rewind's own clear was paused would have their new head cleared by the resume:
        # the clear rechecks the rewind this call wrote, the same ownership discipline
        # the give-up holds across its discard.

        async def _hold_rewind() -> None:
            now = await seed_state.read(org, ns)
            if (
                now is None
                or seed_state.generation(now) != (observed_epoch, rewound)
                or str(now.body.get("phase") or "") != HEAL
            ):
                raise seed_state.SeedMoved(f"{ns}: the rewind was ended while it was clearing")

        await _clear_watermark(repo, org, ns, hold_ownership=_hold_rewind)
        phase, detail = HEAL, {"base": base_ns, "head": head}
    elif phase == HEAL:
        await _repair_stale_head(repo, org, ns, observed_epoch)
    if phase == COPY:
        copied = await _copy_phase(repo, cfg, base_ns, epoch=observed_epoch)
        if copied is not None:
            return None if copied is _GAVE_UP else copied
        phase, detail = HEAL, {"base": base_ns}
    if phase == HEAL:
        owed = await _heal_phase(repo, cfg, head, detail, result, stop_after)
        if owed is None:
            return None
        if owed:
            return await _progress(repo, cfg, HEAL, base_ns, partial=True, owed=owed)
        phase, detail = EDGES, {"base": base_ns}
    if phase == EDGES:
        left = await _edges_phase(repo, cfg, head, detail, stop_after)
        if left is None:
            return None
        if left:
            return await _progress(repo, cfg, EDGES, base_ns, partial=True, owed=left)
        phase = DEPENDENTS
    if phase == DEPENDENTS:
        queued = await _drain_phase(repo, cfg, head, base_ns, stop_after)
        if queued:
            return await _progress(repo, cfg, DEPENDENTS, base_ns, partial=True, owed=queued)
    return await _finish(repo, cfg, head, base_ns)


async def _barred(cfg: Any, base_ns: str) -> str:
    """Why the build may not hold copied rows now; '' when it may: the base no longer may
    seed the branch (`_access_refusal`)."""
    return await _access_refusal(cfg, base_ns)


async def _access_refusal(cfg: Any, base_ns: str) -> str:
    """Why the base named in the document no longer may seed the branch; '' when it may."""
    from server.code.domain.index.repos import repo_for_namespace

    base = repo_for_namespace(cfg.org, base_ns)
    if base is None:
        return f"{base_ns} is no longer an index here"
    return await access_refusal(base, cfg)


_RESERVABLE = (CHOOSE, COPY, HEAL, EDGES, DEPENDENTS, FINISH, GIVING_UP)


async def _still_reserved(cfg: Any, epoch: str) -> Any:
    """`_give_up`'s ownership recheck, returning the document it read (its generation
    pins the writes the caller makes next): the document must still be the `giving_up`
    reservation this call wrote — the same incarnation, still in the phase this call
    reserved (its own `_drop_carried` notes the document on a resume, so the revision
    moves legitimately; a second pass that resumed the reservation ends it, and no
    later phase is `giving_up` for the same incarnation). A second pass may have
    discarded, settled and finished a full build while this call was paused at a
    write; resuming this one would then clear that build's head and tombstone its
    rows (the entry lease fences another process once its lease moves; this fences
    the sequence while one process re-enters the entry)."""
    now = await seed_state.read(cfg.org, cfg.namespace)
    if (
        now is None
        or str(now.body.get("phase") or "") != GIVING_UP
        or str(now.body.get("epoch") or "") != epoch
    ):
        raise seed_state.SeedMoved(
            f"{cfg.namespace}: another pass ended the give-up while this one was paused"
        )
    return now


async def _give_up(
    repo: Any,
    cfg: Any,
    why: str,
    *,
    leftover: bool = False,
    expect: tuple[str, ...] | None = None,
    epoch: str = "",
) -> None:
    """The branch takes the full build: its seed goes back to its own name. The give-up
    first reserves the phase `giving_up` with one compare-and-set from the phase (and
    incarnation) it observed whenever that phase is reservable; when the document has moved
    past it (`SeedMoved`: another seeder advanced or published, or was cleared or given up
    meanwhile) the call stops with nothing discarded. A build past `choose`, or a choice that
    found live rows under the branch (`leftover`), also writes the cursor back and discards
    the copy; a plain `choose` give-up has nothing to discard. The reservation records
    whether it must discard (`discard`): a resumed `giving_up` honours the recorded value,
    so a plain `choose` give-up resumed after a crash discards nothing. The document ends
    (`done`, with why) only after the reservation landed: a call that dies in between
    leaves `giving_up`, and the next call runs the give-up again. Every caller returns None
    to the ingest pass in the same call, so the full build starts at once."""
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY

    logger.info("seed: %s is built in full: %s", cfg.label, why)
    doc = await seed_state.read(cfg.org, cfg.namespace)
    have = doc.body if doc else {}
    phase = str(have.get("phase") or "")
    observed_epoch = epoch or str(have.get("epoch") or "")
    reservable = tuple(p for p in (expect if expect is not None else (phase,)) if p in _RESERVABLE)
    # Rows a choice found stay readable past the give-up, and the paths the new tree does not
    # cover with them until a later reconcile: they go behind the phase like a copy's. A
    # plain `choose` give-up reserves `giving_up` too, so a stale call whose document another
    # pass advanced or published stops on `SeedMoved` instead of settling it.
    # What the give-up discards is decided at the reservation and recorded there: a resumed
    # `giving_up` honours what its reservation recorded instead of inferring it from the
    # `giving_up` phase it now observes.
    recorded = have.get("discard")
    if phase == GIVING_UP and recorded is not None:
        discard = bool(recorded)
    else:
        discard = leftover or any(p != CHOOSE for p in reservable)
    if leftover or reservable:
        if not reservable:
            logger.info("seed: %s: give-up stopped: the document is not a build to end", cfg.label)
            raise seed_state.SeedMoved(f"{cfg.namespace}: the document is not a build to end")
        try:
            await seed_state.advance(
                cfg.org,
                cfg.namespace,
                GIVING_UP,
                expect=reservable,
                expect_epoch=observed_epoch,
                full=why,
                discard=discard,
            )
        except seed_state.SeedMoved as e:
            # Another pass advanced or published the document since this give-up
            # read it: this pass must not start a full build over that state. The
            # caller's partial-progress handler stops the pass; the next pass reads
            # what is there.
            logger.info("seed: %s: give-up stopped: %s", cfg.label, e)
            raise
        # Target ownership is held across the reservation, the discard and the
        # settlement: a second pass that resumed this `giving_up` may have discarded
        # and settled (even finished a full build) while this call was paused after
        # reserving. Re-checking the reserved generation before the destructive part
        # stops a resumed first pass from clearing the new head and tombstoning a
        # completed build; a lease lost since the reservation fences the writes below.
        from server.code.app.index import entry_lock

        entry_lock.check_held()

        async def _hold() -> tuple[str, int]:
            """The give-up's ownership recheck, run at every await past the reservation:
            the document must still be the `giving_up` this call reserved. A second pass
            that resumed this reservation may have discarded, settled and finished a full
            build while this call was paused at one of the discard's own writes; resuming
            it must clear no new head and discard no new rows. The generation it read
            pins the writes the caller makes next."""
            try:
                now = await _still_reserved(cfg, observed_epoch)
            except seed_state.SeedMoved as e:
                logger.info("seed: %s: give-up stopped: %s", cfg.label, e)
                raise
            return seed_state.generation(now)

        await _hold()
        # The build left the choice, so what it copied is live under the branch and the
        # full build's manifest must not carry it. That holds when a slice cursor is
        # already written too: it is either a writer that took the entry after the copy or
        # this build's own resumed pass, and in both cases the rows about to go are the
        # copy's. The full build resumes from the file cursor, so that goes back before
        # the rows do: a discard that leaves it at its mark tombstones files the build
        # would not index again.
        if discard:
            # The cursor blank is the first write past the reservation recheck, so it
            # is owned too: the blank is a compare-and-set on the cursor this call
            # read, and a cursor a resumed build wrote after that read is not its to
            # blank. The recheck runs between the read and the write; the write's own
            # filter closes what is left between them.
            observed_cursor, cursor_version = await repo.get_state_row(
                cfg.org, cfg.namespace, SLICE_KEY
            )
            await _hold()
            if not await repo.set_state_if(
                cfg.org,
                cfg.namespace,
                SLICE_KEY,
                observed_cursor,
                "",
                expect_version=cursor_version,
            ):
                raise seed_state.SeedMoved(f"{cfg.namespace}: the give-up lost the cursor it read")
            await _clear_watermark(repo, cfg.org, cfg.namespace, hold_ownership=_hold)
            # The watermark read and its clear were two awaits: a second pass that
            # published a full build between them must not have its rows discarded
            # either — the whole discard is serialized with publication.
            # The discard is bounded, always: the copy's rows are the version the copy
            # landed at, a constant of the document the ownership recheck confirms; a
            # leftover give-up has no copy mark, so the ceiling is the newest row that
            # existed when ownership was last checked, read BEFORE the recheck — rows a
            # second pass published after that read land above the ceiling (and a
            # published build moves the document, so the recheck itself stops the
            # discard). Either way the ceiling is an integer: `0` selects nothing,
            # `None` would select every live row of the next table, new build included.
            # The ceiling is the newest row that existed BEFORE the ownership recheck,
            # and the copy mark alone is not it: this build's own heal writes land above
            # the mark and are this give-up's to discard — a row above the ceiling stays
            # live under the full build, whose manifest visits only paths in the new
            # tree, so an abandoned file would keep a ready index. Rows a second pass
            # published after that read land above the ceiling (and a published build
            # moves the document, so the recheck itself stops the discard). Either way
            # the ceiling is an integer: `0` selects nothing, `None` would select every
            # live row of the next table, new build included.
            copy_mark = int(have.get("copy_mark") or 0)
            mark = max(
                copy_mark,
                max([0, *await repo.seed_write_mark(cfg.org, cfg.namespace)]),
            )
            await _hold()
            await repo.seed_discard(cfg.org, cfg.namespace, max_version=mark)
    await _drop_carried(repo, cfg, hold_ownership=_hold)
    # The document ends with the seed, the copy's mark and the carried marker gone: the
    # rows they named are, and the next copy writes its own mark before the edge pass reads
    # one. The drop was an await past the last recheck: a second pass may have settled this
    # reservation and started a full build during it, and this settlement is not its to
    # write — the ownership recheck runs again, and the settlement keeps the generation the
    # recheck read, so a build that published between the two loses the write.
    await _hold()
    id_seed.remember(cfg.org, cfg.namespace, "")
    ending = await seed_state.read(cfg.org, cfg.namespace)
    # The read itself is an await: the document it returns must still be the
    # `giving_up` this call reserved. A second pass that settled this reservation
    # during the read has moved the document on, and that document is not this
    # settlement's to end. The settlement then pins the generation this very read
    # observed, so a pass that publishes between the read and the settle loses the
    # compare-and-set.
    if (
        ending is None
        or str(ending.body.get("phase") or "") != GIVING_UP
        or str(ending.body.get("epoch") or "") != observed_epoch
    ):
        raise seed_state.SeedMoved(
            f"{cfg.namespace}: another pass ended the give-up while this one was settling"
        )
    if not await seed_state.settle(
        cfg.org, cfg.namespace, expect_generation=seed_state.generation(ending), full=why
    ):
        raise seed_state.SeedMoved(
            f"{cfg.namespace}: the give-up's settlement lost the document it reserved"
        )


async def _clear_watermark(repo: Any, org: str, ns: str, *, hold_ownership: Any = None) -> None:
    """Clear the branch's `git_head` when the build returns to unpublished work or
    discards its copied rows: the watermark a seeded finish wrote before the document
    said `done` must not keep the branch readable while rows are healed or discarded.

    `hold_ownership` is the give-up's ownership recheck, awaited between the watermark
    read and its clear: a discard that paused at the read may return to a head a second
    pass published for a full build that finished meanwhile, and that head is not its to
    clear. The clear itself is a compare-and-delete on the ROW this call read — value
    AND version: a newer full build that re-publishes the same sha (a bootstrap finish
    over a head a seeded build already published) rewrote that row at a newer version,
    and its row no longer matches the delete's version — the check and the write are
    one statement, not a read then a write. A value-only clear would return that newer
    build's watermark empty."""
    head, head_version = await repo.get_state_row(org, ns, "git_head")
    if not head:
        return
    if hold_ownership is not None:
        await hold_ownership()
    await repo.clear_state_if(org, ns, "git_head", head, expect_version=head_version)


async def _choose(repo: Any, cfg: Any, head: str, detail: dict[str, Any]) -> str | None:
    """Pick the base and record it with the inherited seed; None (after recording why)
    when no candidate qualifies or the nearest is too far to pay: the copy is cheap, but
    the re-extract of the files that depend on the differing ones grows with their number
    until it costs what the full build does (`code_seed_max_differing_share`)."""
    share = float(settings.code_seed_max_differing_share)
    epoch = str(detail.get("epoch") or "")
    if await repo.seed_target_rows(cfg.org, cfg.namespace):
        await _give_up(
            repo, cfg, "the branch already holds rows", leftover=True, expect=(CHOOSE,), epoch=epoch
        )
        return None
    if share <= 0:
        await _give_up(
            repo,
            cfg,
            "seeding is off (code_seed_max_differing_share is 0)",
            expect=(CHOOSE,),
            epoch=epoch,
        )
        return None
    best, best_diff, best_total, why = await _nearest(repo, cfg, head, detail)
    if why == PUBLISHING:
        return PUBLISHING
    if not best:
        await _give_up(repo, cfg, why, expect=(CHOOSE,), epoch=epoch)
        return None
    if best_diff > share * best_total:
        await _give_up(
            repo,
            cfg,
            f"{best} is the nearest base and {best_diff} of {best_total} files differ, over "
            f"the {share:.0%} a seed pays for (code_seed_max_differing_share)",
            expect=(CHOOSE,),
            epoch=epoch,
        )
        return None
    seed = (await seed_state.body(cfg.org, best)).get("chunk_id_seed") or best
    # The base, the seed and the phase in one write: no window holds one without the others.
    await seed_state.advance(
        cfg.org,
        cfg.namespace,
        COPY,
        expect=(CHOOSE,),
        base=best,
        differing=best_diff,
        chunk_id_seed=seed,
    )
    id_seed.remember(cfg.org, cfg.namespace, seed)
    logger.info("seed: %s is built from %s (%d files differ)", cfg.label, best, best_diff)
    return best


async def _nearest(
    repo: Any, cfg: Any, head: str, detail: dict[str, Any]
) -> tuple[str, int, int, str]:
    """Of the candidates whose preconditions hold, the one whose tree differs from the
    branch head's in the fewest files: (namespace, files that differ, files the two
    hold between them, ''); ('', 0, 0, why none qualifies) otherwise. A file counts as
    differing when its blob at the base's `git_head` is not its blob at `head`, so the
    files ingest refuses (binary, translations, images) weigh nothing unless they changed."""
    from server.code.app.index import gitrepo
    from server.code.app.index.denylist import load_denylist, takes_path
    from server.code.domain.index.repos import repo_for_namespace

    tree = await gitrepo.ls_tree_blobs(cfg.git_dir, head)
    rules = await load_denylist(cfg, head, gitrepo.show_file)
    wanted = {
        p: b for p, b in tree.items() if takes_path(cfg.path_prefixes, rules, p, declared=True)
    }
    best, best_diff, best_total, why = "", -1, 0, "no candidate"
    waiting = False
    for ns in [str(c) for c in detail.get("candidates") or []]:
        base = repo_for_namespace(cfg.org, ns)
        if base is None:
            why = f"{ns}: it is not indexed here"
            continue
        refusal = await base_refusal(repo, base, cfg, publication=True)
        waiting = waiting or refusal == PUBLISHING
        if not refusal:
            base_head = await repo.get_state(cfg.org, ns, "git_head")
            if await load_denylist(base, base_head, gitrepo.show_file) != rules:
                refusal = "its ignore rules differ at its head"
        if refusal:
            why = f"{ns}: {refusal}"
            continue
        held = {
            p: b
            for p, b in (await gitrepo.ls_tree_blobs(base.git_dir, base_head)).items()
            if takes_path(base.path_prefixes, rules, p, declared=True)
        }
        paths = wanted.keys() | held.keys()
        diff = sum(1 for p in paths if wanted.get(p) != held.get(p))
        if best_diff < 0 or diff < best_diff:
            best, best_diff, best_total = ns, diff, len(paths)
    if best:
        return best, best_diff, best_total, ""
    return "", 0, 0, PUBLISHING if waiting else why


# What `_copy_phase` returns once the base no longer qualifies and the give-up has run:
# the branch takes the full build in the same call.
_GAVE_UP: dict[str, Any] = {}


async def _copy_phase(
    repo: Any, cfg: Any, base_ns: str, *, epoch: str = ""
) -> dict[str, Any] | None:
    """The copy; None once it holds, else the progress to return (waiting on a lock or
    on a base that kept moving), or `_GAVE_UP` when the base no longer qualifies."""
    from server.code.domain.index.repos import repo_for_namespace

    base = repo_for_namespace(cfg.org, base_ns)
    outcome = (
        "the base is no longer indexed here"
        if base is None
        else await copy(repo, cfg, base, epoch=epoch, advance=True)
    )
    if outcome in ("busy", "moved"):
        return await _progress(repo, cfg, COPY, base_ns, partial=False, waiting=outcome)
    if outcome:
        await _give_up(repo, cfg, outcome, expect=(COPY,), epoch=epoch)
        return _GAVE_UP
    if str((await seed_state.body(cfg.org, cfg.namespace)).get("phase") or "") == COPY:
        # A copy callable that did not take the transition (a caller's own copy):
        # advance here so the phase that follows the copy still lands.
        from server.code.store.index.rows import version_now

        mark = version_now()
        written = await repo.seed_write_mark(cfg.org, cfg.namespace)
        await seed_state.advance(
            cfg.org, cfg.namespace, HEAL, expect=(COPY,), copy_mark=max([mark, *written])
        )
    return None


async def _finish_copy(
    repo: Any,
    cfg: Any,
    base_ns: str,
    ns: str,
    before: tuple[Any, ...],
    copied: dict[str, int],
    *,
    advance: bool,
) -> None:
    """A held copy's finish: carry the base's owed state, log the copy, and advance to
    `heal` under the same entry locks when `advance` is set."""
    await _carry(repo, cfg, base_ns, before[2])
    logger.info(
        "seed: %s copied from %s: %s, owed: %s",
        cfg.label,
        base_ns,
        copied,
        sorted(before[2]),
    )
    if advance:
        from server.code.store.index.rows import version_now

        # The greatest of the clock and the target's copied row versions,
        # so a replica clock step between the last copy table and here
        # cannot leave a copied row above the ceiling; written with the
        # phase that follows the copy, under the same entry locks.
        mark = version_now()
        written = await repo.seed_write_mark(cfg.org, ns)
        await seed_state.advance(
            cfg.org,
            ns,
            HEAL,
            expect=(COPY,),
            copy_mark=max([mark, *written]),
        )


async def _copy_marks(repo: Any, org: str, base_ns: str) -> tuple[Any, ...]:
    """The base's head, write mark and owed state: read before and after a copy try."""
    return (
        await repo.get_state(org, base_ns, "git_head"),
        await repo.seed_write_mark(org, base_ns),
        await _owed_state(repo, org, base_ns),
    )


async def _publish_base_through_store(org: str, base_ns: str) -> str:
    """Publish the base's member rows before a copy that reads them through the store;
    '' on success, else the outcome the copy returns (`busy`, `moved` or the erase)."""
    try:
        await store_publish.publish(org, base_ns)
    except leases.LeaseBusy:
        return "busy"
    except store_publish.PublishIncompleteError:
        # Another writer was writing the base's chunks: the same as a base that moved
        # during the copy.
        return "moved"
    except store_publish.ErasedError:
        return "the base is being erased"
    return ""


async def _pin_copy_paths(repo: Any, org: str, base_ns: str, ns: str, store: str) -> None:
    """Pin every base path before the member rows land: the registry row is written, the
    intents next, then the copy (the sweep's liveness)."""
    paths = [str(p) for p, _c, _b in await repo.file_identities(org, base_ns)]
    await code_store_control(repo).pin_paths(org, store, paths)


async def copy(repo: Any, cfg: Any, base: Any, *, epoch: str = "", advance: bool = False) -> str:
    """Copy the base's live rows into the branch: '' once a copy held, `busy` when
    another pass holds either entry, `moved` when the base was written to during every
    try, otherwise why the base no longer qualifies. The per-commit ingest takes no
    entry lock, so the lock keeps out the compiler-tier passes and other builds; the
    base's `git_head` and write mark, read before and after each try, are what prove
    nothing wrote to it during the copy.

    Under the entry locks the target document is rechecked before any discard: a pass
    that observed `copy` and was delayed must not discard a branch another pass has
    since moved on or published. With `advance`, the transition to `heal` is written
    under the same locks, so no pass can interleave between the copy and its phase."""
    from server.code.app.index import erasing
    from server.code.app.index.entry_lock import EntryLockHeld, check_held, entry_lock
    from server.code.store.index.seed_copy import SeedCopyMismatch, seed_tables

    org, ns, base_ns = cfg.org, cfg.namespace, base.namespace
    if await erasing.being_erased(org, base_ns):
        return "the base is being erased"

    async def target_is_copy() -> bool:
        doc = await seed_state.read(org, ns)
        if doc is None:
            return False
        body = doc.body
        return str(body.get("phase") or "") == COPY and (
            not epoch or str(body.get("epoch") or "") == epoch
        )

    try:
        async with entry_lock(org, ns, wait=False), entry_lock(org, base_ns, wait=False):
            for _ in range(_COPY_TRIES):
                if not await target_is_copy():
                    return "moved"
                if why := await base_refusal(repo, base, cfg):
                    if why == MID_COMMIT:
                        # The base publishes its head at the end of its commit: the next
                        # pass finds it settled, so the branch waits rather than gives up.
                        if not await target_is_copy():
                            return "moved"
                        await repo.seed_discard(org, ns)
                        return "busy"
                    if not await target_is_copy():
                        return "moved"
                    await repo.seed_discard(org, ns)
                    return why
                through_store = _reads_base_through_store(base, cfg)
                if through_store:
                    # What the copy reads are the base's member rows: bring them up to date
                    # with its own rows, before the marks that prove nothing wrote to it.
                    if why_pub := await _publish_base_through_store(org, base_ns):
                        await repo.seed_discard(org, ns)
                        return why_pub
                before = await _copy_marks(repo, org, base_ns)
                if not await target_is_copy():
                    return "moved"
                if through_store and not await store_publish.published_at_head(
                    org, base_ns, repo=repo
                ):
                    # The base advanced between its publication and the marks above: the
                    # member rows to copy are not the base as it stands. Publish again.
                    logger.info("seed: %s: %s advanced after its publication", cfg.label, base_ns)
                    continue
                await repo.seed_discard(org, ns)
                store = stores.store_of(org, ns)
                if store:
                    await _pin_copy_paths(repo, org, base_ns, ns, store)
                try:
                    copied = {}
                    for t in seed_tables(bool(store)):
                        check_held()
                        copied[t.table] = await repo.seed_copy_table(t, org, base_ns, ns)
                except SeedCopyMismatch as e:
                    logger.info("seed: %s: the base moved during the copy: %s", cfg.label, e)
                    continue
                after = await _copy_marks(repo, org, base_ns)
                if after == before:
                    await _finish_copy(repo, cfg, base_ns, ns, before, copied, advance=advance)
                    return ""
                logger.info("seed: %s: %s was written to during the copy", cfg.label, base_ns)
            if not await target_is_copy():
                return "moved"
            await repo.seed_discard(org, ns)
            return "moved"
    except EntryLockHeld:
        return "busy"


async def _owed_state(repo: Any, org: str, ns: str) -> dict[str, tuple[str, str]]:
    """The state rows `carries` names, as (value, detail) by key."""
    state = await repo.all_state(org, ns)
    return {
        k: (str(e.get("value") or ""), str(e.get("detail") or ""))
        for k, e in state.items()
        if carries(k)
    }


async def _carry(
    repo: Any,
    cfg: Any,
    base_ns: str,
    owed: dict[str, tuple[str, str]],
    *,
    hold_ownership: Any = None,
    pinned: Any = None,
) -> None:
    """Give the branch the base's owed state as of the copied mark, so that its own
    passes owe what the base's owe: the dependents queue (`dependents_pending`: the
    paths whose edges the drain re-resolves at the branch's head), the record of the
    dependents steps owed (`dependents_owed`: each path's symbols before the base's
    write, against which the step takes its delta from the copied rows), the owed edge
    pass, and the extractor stamps with the migration's cursor (the copied files up to
    `through` are at the running extractor, the rest are not). A row a previous try
    carried and the base no longer holds is cleared.

    The document's `carried_from` is how `_drop_carried` finds the rows, so it exists
    whenever they may: written before the first row they are written to, and, for a drop
    (`base_ns` empty), cleared after the last one is gone. A drop from a give-up
    (`hold_ownership`, `pinned`) owns every write it makes: the recheck runs before each,
    and the write is a compare-and-set on the row the recheck read."""
    from server.code.app.index.dependents import OWED_KEY

    held = await repo.all_state(cfg.org, cfg.namespace)
    doc = await seed_state.body(cfg.org, cfg.namespace)
    stale = {k for k in held if carries(k)} if doc.get("carried_from") else set()
    if base_ns:
        await seed_state.note(cfg.org, cfg.namespace, carried_from=base_ns)
    for key in sorted(set(owed) | stale):
        value, detail = owed.get(key, ("", ""))
        if hold_ownership is not None:
            observed, row_version = await repo.get_state_row(cfg.org, cfg.namespace, key)
            # The recheck runs after the read and before the write: a pause inside the
            # read returns to a row a resumed build just wrote, and a value that happens
            # to match what this pass read is not its to clear — the reservation check,
            # not the value match, is what stops the stale write. The write pins the
            # row's version too: a resumed build from the same base legitimately carries
            # the same value, and only the version tells that row from the one read.
            # The generation the recheck read also re-pins the marker clear below.
            pinned = await hold_ownership()
            if not await repo.set_state_if(
                cfg.org,
                cfg.namespace,
                key,
                observed,
                value,
                detail,
                expect_version=row_version,
            ):
                raise seed_state.SeedMoved(
                    f"{cfg.namespace}: the give-up's drop lost the row it read"
                )
            continue
        write = repo.rewrite_state if key == OWED_KEY else repo.set_state
        await write(cfg.org, cfg.namespace, key, value, detail)
    if not base_ns:
        # The marker clear is the drop's last write: pinned to the generation the last
        # ownership recheck read, it never clears a marker a resumed build noted, and a
        # note that only moved the revision while this pass was paused takes it too.
        await seed_state.note(cfg.org, cfg.namespace, carried_from="", expect_generation=pinned)


async def _drop_carried(repo: Any, cfg: Any, *, hold_ownership: Any = None) -> None:
    """The branch takes the full build: what it carried from the base goes, so that the
    build records its own stamps and owes nothing the base owed. From a give-up
    (`hold_ownership`) every write is owned: the recheck runs before it and the write is
    a compare-and-set on what the recheck read, so a resumed build's carried rows and
    marker stand."""
    doc = await seed_state.read(cfg.org, cfg.namespace)
    if not (doc.body if doc else {}).get("carried_from"):
        return
    await _carry(
        repo,
        cfg,
        "",
        {},
        hold_ownership=hold_ownership,
        pinned=seed_state.generation(doc) if doc is not None else None,
    )


async def _heal_phase(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
    result: Any,
    stop_after: float | None,
) -> int | None:
    """Heal the copied manifest at the branch head, a batch at a time until nothing is
    owed or `stop_after` passes; returns the paths still owed, counting those whose
    dependents step is still recorded (a call that died before it, or whose step
    failed, left them), or None when dropped dependents work took the full build. A
    file the heal could not index keeps its error row and loses the copy's payload for
    it, so the branch does not serve the base's chunks under its own head."""
    import server.code.app.index.reconcile as reconcile
    from server.code.app.index.reconcile import find_stale_paths

    # The tries are the head's: a build moved to a new head heals its files afresh — and
    # so are the paths a spent try already retired.
    same_head = detail.get("head") in (None, head)
    tries: dict[str, int] = dict(detail.get("tries") or {}) if same_head else {}
    retired: set[str] = set(detail.get(_RETIRED) or []) if same_head else set()
    unindexable: dict[str, str] = dict(detail.get(_UNINDEXABLE) or {})
    in_scope = await _scope(cfg, head)
    record = await _owed_record(repo, cfg)
    await _retire_error_payloads(repo, cfg, record)

    async def _record() -> None:
        merged: dict[str, Any] = {
            _UNINDEXABLE: unindexable,
            _RETIRED: sorted(retired),
        }
        await seed_state.advance(
            cfg.org,
            cfg.namespace,
            HEAL,
            expect=(HEAL,),
            head=head,
            tries=tries,
            **merged,
        )

    while True:
        found = await find_stale_paths(
            repo,
            cfg.git_dir,
            cfg.org,
            cfg.namespace,
            head,
            max_commits=settings.code_reconcile_max_commits,
            in_scope=in_scope,
            unindexable=unindexable,
        )
        given_up = {p for p, n in tries.items() if n >= _HEAL_TRIES}
        spent = sorted((given_up & (set(found.stale) | set(found.missing))) - retired)
        if spent:
            # A full build leaves a file it cannot index out of the manifest. The base's
            # rows for it would publish under the branch's head, so the path goes — once,
            # since a retired path comes back as missing on every pass — and its callers
            # re-resolve, since the symbols they named are gone.
            await reconcile.owe_dependents(repo, cfg, record, spent)
            await _retire_payload(repo, cfg, spent)
            retired.update(spent)
            await _record()
        stale = [p for p in found.stale if p not in given_up]
        missing = {p: b for p, b in found.missing.items() if p not in given_up}
        # A copied row the branch's scope no longer takes (an ignore rule added since the
        # base was indexed) is as gone as one head lacks: the reconcile judges only the
        # missing paths by scope.
        gone = sorted(set(found.gone) | {p for p in found.indexed if not in_scope(p)})
        owed = len(stale) + len(missing) + len(gone)
        if not (owed or record):
            if not found.tree_ok:
                # The head tree could not be listed: the missing and gone measures are
                # incomplete, so zero work here is not nothing owed. Stay in heal for
                # the next call to list the head again.
                return 1 + len(record)
            break
        if stop_after is not None and time.monotonic() >= stop_after:
            break
        attempted, refused, dropped = await _heal_batch(
            repo, cfg, head, (stale, missing, gone), record, result, stop_after
        )
        if dropped:
            # The dependents step overflowed the queue and DROPPED paths the EDGES
            # pass will never revisit (their rows are not newer than the copy mark,
            # and the settled owed record no longer names them): a dropped caller
            # keeps a stale edge. The full build loses no path — take it, as a full
            # queue does.
            await _give_up(
                repo,
                cfg,
                "the dependents queue is full",
                expect=(HEAL,),
                epoch=str((await seed_state.body(cfg.org, cfg.namespace)).get("epoch") or ""),
            )
            return None
        for p in attempted:
            tries[p] = tries.get(p, 0) + 1
        unindexable.update(refused)
        await _record()
        record = await _owed_record(repo, cfg)
        if record:
            break  # the step failed: its record stays for the next call
    return owed + len(record)


async def _owed_record(repo: Any, cfg: Any) -> dict[str, Any]:
    """The paths whose dependents step the branch still owes (`dependents.OWED_KEY`)."""
    from server.code.app.index.dependents import read_owed

    return await read_owed(repo, cfg.org, cfg.namespace)


async def _scope(cfg: Any, head: str) -> Any:
    from server.code.app.index import gitrepo
    from server.code.app.index.denylist import load_denylist, takes_path

    rules = await load_denylist(cfg, head, gitrepo.show_file)
    # As the full build's: a generated file under the prefixes is declared, not searched.
    return lambda path: takes_path(cfg.path_prefixes, rules, path, declared=True)


async def _retire_payload(repo: Any, cfg: Any, paths: list[str], *, keep_row: bool = False) -> None:
    """Retire the branch's rows of `paths`: first the chunk rows of every model and table
    the copy brought (`seed_retire_chunks`), then `ingest.tombstone_file` for the graph,
    the facets, the served model's chunks and, unless `keep_row`, the manifest row. The
    other models' rows go first so a retirement that stops leaves the live manifest for
    the next heal to find the path by; a manifest tombstoned first hides a path whose
    other-model rows are still live, which a search naming that model reads directly."""
    from server.code.app.index.ingest import tombstone_file
    from server.embedding.embedder import get_embedder

    if not paths:
        return
    model = get_embedder().model_name
    await repo.seed_retire_chunks(cfg.org, cfg.namespace, paths)
    for path in paths:
        # A seed retirement requires the copied call and guard rows to go before the
        # manifest: a swallowed failure would retire the manifest anyway, the next heal
        # could not find the path, and `code.callers` would count a copied row from a
        # deleted file.
        await tombstone_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            embedding_model=model,
            keep_row=keep_row,
            strict_disclosure=True,
        )


async def _retire_error_payloads(repo: Any, cfg: Any, owed: dict[str, Any]) -> None:
    """The payload a build that stopped between an ingest's error row and its tombstone
    left live: a file whose row carries `index_error` above the copy's mark with the
    copy's chunks still under it. `_heal_batch` retires it in the call that wrote the
    error, and a call that stopped there wrote the row and not the retire. The resume
    heals nothing (the error row names the head, so the reconcile reads the file as
    current), so a full build would leave the base's chunks and symbols publishing under
    the branch's head. The rows themselves say which paths carry such a row; the
    document's persisted verdicts say whether the ingest that wrote each one actually
    produced no usable payload, so a restart with mixed chunk versions retires only the
    file the ingest left empty and keeps the payload of one that kept a copied chunk,
    wrote a new one and then degraded on a later stage. The phase settles it before its
    first batch, and the callers named in the symbols that go re-resolve.
    """
    from server.code.app.index import reconcile

    body = await seed_state.body(cfg.org, cfg.namespace)
    mark = int(body.get("copy_mark") or 0)
    if mark <= 0:
        raise seed_state.SeedMoved(f"{cfg.namespace}: the copy mark is gone")
    paths = await repo.seed_error_payloads(cfg.org, cfg.namespace, mark)
    # A path the batch decided before it stopped has its verdict recorded; one whose
    # call died between the error row and the record is the crash this resume exists
    # for, and goes as before.
    verdicts = body.get(_PAYLOAD_EMPTY) or {}
    paths = [p for p in paths if verdicts.get(p, 1)]
    if not paths:
        return
    await reconcile.owe_dependents(repo, cfg, owed, paths)
    await _retire_payload(repo, cfg, paths, keep_row=True)
    logger.info(
        "seed: %s: %d file(s) kept an error row and lost the copy's payload", cfg.label, len(paths)
    )


async def _heal_batch(
    repo: Any,
    cfg: Any,
    head: str,
    paths: tuple[list[str], dict[str, str], list[str]],
    owed: dict[str, Any],
    result: Any,
    stop_after: float | None,
) -> tuple[list[str], dict[str, str], int]:
    """One batch of `code_bootstrap_files_per_pass` paths (`paths`: the stale, the
    missing and the gone): re-index the stale ones, index the missing ones, retire the
    gone ones, then re-resolve their dependents and those `owed` already holds. Each
    writer's paths are recorded first (`reconcile.owe_dependents`), and the step runs
    from that record (`resolve_owed_dependents`). Returns the paths it took on and the
    missing paths ingest refused. A file it indexed with an error on its row is settled
    here and not handed on: its chunks failed, so the row names the target and no chunk
    of the branch's, and its payload goes in this call."""
    from server.code.app.index import reconcile
    from server.embedding.embedder import get_embedder

    stale, missing, gone = paths
    budget = max(1, int(settings.code_bootstrap_files_per_pass))
    embedder = get_embedder()
    await reconcile.owe_dependents(repo, cfg, owed, stale[:budget])
    if stale[:budget]:
        # A changed file re-embeds the served model only; the copy's rows in every other
        # model's chunk table are still live with the old content. Retire those other
        # tables' rows by the copy's mark before `reconcile.heal` writes the file row, so
        # a heal that dies after it (a lost entry lease) leaves the path stale for the
        # next pass rather than fresh with the other models' old rows live. The served
        # table and its prefix twins are the reconcile's to own (unchanged
        # content-addressed chunks keep their ids and rows at the copied version), and
        # the retire is idempotent. No mark means the document moved on
        # (cleared/settled): stop as moved rather than retiring without a ceiling.
        mark = int((await seed_state.body(cfg.org, cfg.namespace)).get("copy_mark") or 0)
        if mark <= 0:
            raise seed_state.SeedMoved(f"{cfg.namespace}: the copy mark is gone")
        await repo.seed_retire_chunks(
            cfg.org,
            cfg.namespace,
            stale[:budget],
            max_version=mark,
            include_served=False,
            served_model=embedder.model_name,
        )
    healed = await reconcile.heal(
        repo, cfg, head, stale[:budget], embedder=embedder, stop_after=stop_after
    )
    left = budget - healed.attempted
    await reconcile.owe_dependents(repo, cfg, owed, list(missing)[: max(0, left)])
    backfilled, refused = await reconcile.backfill_missing(
        repo, cfg, head, missing, limit=left, embedder=embedder, stop_after=stop_after
    )
    took = healed.attempted + (backfilled.attempted if backfilled else 0)
    degraded: list[str] = []
    empty: list[str] = []
    for s in [*healed.file_stats, *((backfilled.file_stats) if backfilled else [])]:
        if not getattr(s, "error", ""):
            continue
        # A nonempty error can mean only parsing or edge extraction degraded: the Ruby
        # parser fallback writes usable line chunks, and edge extraction can fail after
        # chunks and symbols were written. Such a file keeps its payload, as a full
        # build leaves it; only a file that wrote no payload would publish the base's
        # chunks under the branch's head.
        wrote = sum(
            int(getattr(s, k, 0) or 0)
            for k in ("chunks_new", "chunks_kept", "chunks_moved", "symbols_new", "symbols_moved")
        )
        (degraded if wrote else empty).append(s.path)
    if degraded:
        # The payload is the branch's own; the error row stands as a full build leaves
        # it, and the reconcile reads the file as current.
        logger.info(
            "seed: %s: %d file(s) kept a degraded payload (parser or edge fallback)",
            cfg.label,
            len(degraded),
        )
    if degraded or empty:
        # The batch's per-file verdict is persisted before it retires anything: the
        # resume of a call that stopped between the error row and the tombstone decides
        # from what THIS ingest produced, not from chunk versions a later pass cannot
        # tell apart after a restart with mixed chunk versions.
        doc = await seed_state.body(cfg.org, cfg.namespace)
        verdicts = dict(doc.get(_PAYLOAD_EMPTY) or {})
        verdicts.update(dict.fromkeys(degraded, 0))
        verdicts.update(dict.fromkeys(empty, 1))
        await seed_state.note(cfg.org, cfg.namespace, payload_empty=verdicts)
    if empty:
        # The ingest wrote the target's blob, the target's commit and the error over a row
        # whose chunks failed: the reconcile reads that file as current, so the base's
        # chunks and symbols for it would publish under the branch's head and no tombstone
        # would ever fire. The copy's payload goes, the error row stands — what a full
        # build leaves for a file it cannot index — and the callers named in the symbols
        # that went re-resolve.
        await reconcile.owe_dependents(repo, cfg, owed, empty)
        await _retire_payload(repo, cfg, empty, keep_row=True)
    retire = gone[: max(0, budget - took)]
    await reconcile.owe_dependents(repo, cfg, owed, retire)
    await _retire_payload(repo, cfg, retire)
    deps = await reconcile.resolve_owed_dependents(
        repo,
        cfg,
        head,
        owed,
        result=result,
        stop_after=stop_after,
        max_files=raised_dependents_cap(),
    )
    attempted = (
        stale[: healed.attempted] + list(missing)[: backfilled.attempted if backfilled else 0]
    )
    return attempted, refused, (deps.dropped if deps is not None else 0)


async def _edges_phase(
    repo: Any, cfg: Any, head: str, detail: dict[str, Any], stop_after: float | None
) -> int | None:
    """The second edge pass, over the branch's manifest at its head: every path
    edges-only, in path order from `detail["through"]`, against the name table the heal
    finished, as the full build's second pass binds them. It covers every path when the
    base owed the pass (`_EDGES_OWED_KEY`, cleared once it has run), otherwise the rows
    the branch landed after the copy (`MARK_KEY`), which the base's own pass at that
    commit did not reach. Returns the paths still to do. A path that failed goes into the
    dependents queue (`dependents.enqueue_pending_within_room`), which this build's drain
    and the published branch's reconcile both read: neither the stale walk (its row names
    the head) nor a queue nobody wrote would ever replay it. A path the full queue has no
    room for would be lost, so the branch takes the full build, which loses none; the call
    returns None then."""
    from server.code.app.index import gitrepo
    from server.code.app.index.denylist import load_denylist
    from server.code.app.index.dependents import reextract_paths
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    org, ns = cfg.org, cfg.namespace
    state = await repo.all_state(org, ns)
    owed = bool(_value(state, _EDGES_OWED_KEY))
    # The branch's own writes are the rows landed after the copy; a commit is no measure
    # of that (a file healed while the base was behind carries the heal's head, and one
    # the base's pass reached carries the branch head without the branch writing it).
    body = await seed_state.body(org, ns)
    mark = int(body.get("copy_mark") or 0)
    if mark <= 0:
        raise seed_state.SeedMoved(f"{cfg.namespace}: the copy mark is gone")
    epoch = str(body.get("epoch") or detail.get("epoch") or "")
    versions = await repo.file_versions(org, ns)
    paths = sorted(p for p, v in versions.items() if owed or v > mark)
    if not paths:
        return 0
    through = str(detail.get("through") or "")
    rest = paths[bisect.bisect_right(paths, through) :]
    denylist = await load_denylist(cfg, head, gitrepo.show_file)
    cap = max(1, raised_dependents_cap())
    while rest:
        batch = rest[:cap]
        done = await reextract_paths(
            repo,
            org,
            ns,
            batch,
            commit_sha=head,
            git_dir=cfg.git_dir,
            show_file=gitrepo.show_file,
            ingest_file=ingest_file,
            embedding_model=get_embedder().model_name,
            stop_after=stop_after,
            denylist=denylist,
        )
        cut = stop_after is not None and time.monotonic() >= stop_after
        untried = [p for p in done.retry_paths if p not in set(done.failed_paths)]
        if await _queue_failed(repo, cfg, head, list(done.failed_paths)):
            await _give_up(
                repo, cfg, "the dependents queue is full", expect=(HEAL, EDGES), epoch=epoch
            )
            return None
        if cut:
            # The budget stopped the batch. Resuming at the first path it left undone keeps
            # a path that fails on sight from holding the step; a budget that expires on
            # the batch's last path leaves none, and the pass stops there rather than
            # fetching a batch it has no time to run.
            if untried:
                first = min(batch.index(p) for p in untried)
                through = batch[first - 1] if first else through
                rest = batch[first:] + rest[cap:]
            else:
                through, rest = batch[-1], rest[cap:]
            await seed_state.advance(
                org, ns, EDGES, expect=(HEAL, EDGES), through=through, head=head
            )
            return len(rest)
        through, rest = batch[-1], rest[cap:]
    if owed:
        await repo.set_state(org, ns, _EDGES_OWED_KEY, "")
    return 0


async def _queue_failed(repo: Any, cfg: Any, head: str, failed: list[str]) -> list[str]:
    """Queue the batch's failed paths where the drain and the reconcile read them: the
    stale walk cannot see them (their rows name the head) and the drain only replays what
    is queued. Returns the paths the queue has no room for; they are not queued, and the
    caller must not pass them."""
    if not failed:
        return []
    from server.code.app.index.dependents import enqueue_pending_within_room

    _, total, refused = await enqueue_pending_within_room(
        repo,
        cfg.org,
        cfg.namespace,
        failed,
        head=head,
        pending_max=int(settings.code_ingest_dependents_pending_max),
    )
    logger.warning(
        "seed: %s: %d edge re-extractions failed (%d pending, %d without room in the queue)",
        cfg.label,
        len(failed),
        total,
        len(refused),
    )
    return refused


def raised_dependents_cap() -> int:
    """The dependents a build from a base re-resolves per batch: as many as the queue
    holds, where a commit re-resolves `code_ingest_dependents_max_files`."""
    return max(
        int(settings.code_ingest_dependents_max_files),
        int(settings.code_ingest_dependents_pending_max),
    )


async def _drain_phase(
    repo: Any, cfg: Any, head: str, base_ns: str, stop_after: float | None
) -> int:
    """Drain the dependents the batches queued; returns how many are still queued. A
    drain that re-extracts nothing leaves the rest to the reconcile of the published
    branch, as a commit's overflow is left."""
    from server.code.app.index.reconcile import drain_dependents_pending
    from server.embedding.embedder import get_embedder

    await seed_state.advance(
        cfg.org, cfg.namespace, DEPENDENTS, expect=(HEAL, EDGES, DEPENDENTS), head=head
    )
    while True:
        drained = await drain_dependents_pending(
            repo,
            cfg,
            head,
            budget=raised_dependents_cap(),
            embedding_model=get_embedder().model_name,
            stop_after=stop_after,
        )
        if not drained.remaining:
            return 0
        if stop_after is not None and time.monotonic() >= stop_after:
            # The budget ran out before the drain could try a path: the remaining count
            # is owed, not zero work to publish.
            return int(drained.remaining)
        if not drained.files:
            logger.warning(
                "seed: %s: %d queued dependents re-extract nothing; the reconcile keeps them",
                cfg.label,
                drained.remaining,
            )
            return 0


async def _progress(
    repo: Any, cfg: Any, phase: str, base_ns: str, *, partial: bool, **detail: Any
) -> dict[str, Any]:
    """The stage the card shows while the build runs, and the leg's progress (`partial`:
    the pass budget cut it)."""
    from server.code.app.index.bootstrap import set_stage

    await set_stage(
        repo, cfg.org, cfg.namespace, "indexing", built_from=base_ns, phase=phase, **detail
    )
    return {"done": 0, "total": 0, "stage": "indexing", **({"partial": True} if partial else {})}


async def _finish(repo: Any, cfg: Any, head: str, base_ns: str) -> dict[str, Any]:
    """The branch is built: `git_head`, the stamps and the stage, as a full build's last
    slice, between the intent (`finish`) and the completion (`done`, with the carried state
    released)."""
    from server.code.app.index.bootstrap import finish_first_index

    # The document as this finish found it, read before any await of the publication:
    # a pass paused inside the read itself, or inside `file_identities`, returns to a
    # document another build rewound and walked back to this phase. The generation
    # alone does not prove the read is this build's own — a rewind keeps the epoch, and
    # the pin compares the read's own generation — so the document must also be this
    # finish's own: a phase it may resume from, at the head it is publishing.
    observed = await seed_state.read(cfg.org, cfg.namespace)
    observed_body = observed.body if observed is not None else {}
    if (
        observed is None
        or str(observed_body.get("phase") or "") not in (DEPENDENTS, FINISH)
        or str(observed_body.get("head") or "") != head
    ):
        raise seed_state.SeedMoved(f"{cfg.namespace}: another build's document was observed")
    reserved_observed = seed_state.generation(observed)
    files = len(await repo.file_identities(cfg.org, cfg.namespace))
    # The head is written next by `finish_first_index(..., seeded=True)`, which records
    # `git_head` with detail `seeded`; `id_seed.refresh` completes the `finish` document
    # when that head matches the one it recorded.
    epoch = str((await seed_state.body(cfg.org, cfg.namespace)).get("epoch") or "")
    rev = await seed_state.advance(
        cfg.org,
        cfg.namespace,
        FINISH,
        expect=(DEPENDENTS, FINISH),
        head=head,
        expect_generation=reserved_observed,
    )
    # The reservation of this publication: the exact FINISH revision and head. A
    # rewind that advances the document to `heal` for a newer head moves the
    # generation, and no publication may land over a build that is healing again.
    doc = await seed_state.read(cfg.org, cfg.namespace)
    reserved = seed_state.generation(doc) if doc is not None else ("", -1)
    if (
        doc is None
        or str(doc.body.get("phase") or "") != FINISH
        or str(doc.body.get("head") or "") != head
        or reserved != (epoch, rev)
    ):
        raise seed_state.SeedMoved(f"{cfg.namespace}: the finish was rewound before it published")

    from server.code.app.index import entry_lock

    async def _hold_publication() -> None:
        """The ownership recheck `finish_first_index` runs at the top of the publication
        and again before the watermark: the document must still be the `finish` this call
        reserved — the same generation, the same head — with the entry lease still held.
        A pass that paused at one of the publication's writes may have resumed after
        another pass rewound the build, finished it in full and completed that finish to
        `done`; resuming this one would write its head over the new watermark."""
        entry_lock.check_held()
        now = await seed_state.read(cfg.org, cfg.namespace)
        if (
            now is None
            or seed_state.generation(now) != reserved
            or str(now.body.get("phase") or "") != FINISH
            or str(now.body.get("head") or "") != head
        ):
            raise seed_state.SeedMoved(
                f"{cfg.namespace}: the finish was rewound before it published"
            )

    # The publication returns the version its own conditional write used: the undo
    # pins THAT version, not a read after the publication returned — a same-head,
    # same-detail republish landing in the pause before such a read would otherwise be
    # pinned as this finish's own version and cleared by the undo.
    stage, head_version = await finish_first_index(
        repo, cfg.org, cfg.namespace, head, files, seeded=True, hold_ownership=_hold_publication
    )
    try:
        await seed_state.complete(
            cfg.org, cfg.namespace, expect_generation=reserved, built_from=base_ns
        )
    except seed_state.SeedMoved:
        doc = await seed_state.read(cfg.org, cfg.namespace)
        if (
            doc is not None
            and str(doc.body.get("phase") or "") == seed_state.DONE
            and seed_state.generation(doc) == (epoch, rev + 1)
            and str(doc.body.get("built_from") or "") == base_ns
        ):
            # A refresh completed this very finish at this head (the seed's own
            # publication, completed by the reader's refresh): the document moved by the
            # completion's one revision, kept this build's base, and the watermark stands.
            # A `done` that is not the completion of this finish is another finish's
            # success; this delayed finish may not accept it as its own.
            return {"done": files, "total": files, "stage": stage}
        # A rewind moved the document while the watermark was being written: this
        # finish wrote its head over the rewind's cleared watermark, and readers would
        # see the partial newer build at this head. Undo only what this finish wrote:
        # the clear is a compare-and-delete on this finish's own head AND the version
        # its write landed at, so a head a newer build published after the completion
        # failed — even the same head, republished — is left standing.
        await repo.clear_state_if(
            cfg.org,
            cfg.namespace,
            "git_head",
            head,
            expect_version=head_version,
            expect_detail="seeded",
        )
        raise
    return {"done": files, "total": files, "stage": stage}
