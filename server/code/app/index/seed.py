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
   most `code_seed_max_differing_share` of the files the two hold between them. A base
   the add named is taken whatever the distance. None qualifies, or the nearest of the
   unnamed ones is farther: the branch takes the full build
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
   name changes re-resolve the files that depend on them, as many as the call has room
   left for (the rest is queued and drained by the dependents step). As in the reconcile,
   each batch's symbols are recorded before its writes (`reconcile.owe_dependents`) and
   the step takes its delta from the rows against that record
   (`resolve_owed_dependents`), so a build that dies between the writes and the step, or
   whose step fails, runs it on its next call. A copied row that recorded no blob is
   judged by a diff only, which cannot tell a row the branch lacks: the branch takes the
   full build.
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

A call takes on at most `code_bootstrap_files_per_pass` files over its phases together (the
files it heals, the dependents it re-resolves, the files of the edge pass, the dependents it
drains), as a slice of the first index does, and returns its progress; the next pass goes on
from the document, so one build does not hold the pass from the other entries.

A call runs under the branch's `code_seed` lease (`entry_lock.pass_lease`) on either store:
one pass at a time builds a branch, and a pass that lost the lease writes nothing more. What
a stopped call left, a give-up included, the next call takes up from the document's phase.
"""

from __future__ import annotations

import bisect
import logging
import time
from typing import Any

from server.code.app.index import id_seed, seed_state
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
from server.core.listed_names import quoted_name
from server.settings import settings

logger = logging.getLogger("loom.code_index.seed")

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
# The resumes that ingested an error row's file again and did not settle it (the ingest
# raised, or the stop came first), by path, per head: `_HEAL_TRIES` of them retire the
# stale payload, as a spent try does.
_ERROR_TRIES = "error_tries"
# The base is between a commit's slices and its `git_head` write (`pass_stream.SLICE_KEY`):
# a copy taken now would take one commit's rows under another's head.
MID_COMMIT = "it is mid-commit"
# What `_choose` returns when the branch waits for a candidate that is mid-commit.
WAITING = ""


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


def carries(key: str) -> bool:
    """Whether the copy hands the `key` state row of the base to the branch: what the
    base owes and the extractor stamps its rows are at."""
    from server.code.app.index.dependents import OWED_KEY, PENDING_KEY

    return key in (PENDING_KEY, OWED_KEY, _EDGES_OWED_KEY) or key.startswith(_STAMP_PREFIX)


async def base_refusal(repo: Any, base: Any, cfg: Any) -> str:
    """Why `base` cannot seed `cfg` now; '' when it can. The base must be another
    branch of the same repository with the same extraction profile, indexed, with no
    first index or build under way. A base that is behind (dependents queued or owed, a
    second edge pass owed, files to heal, an extractor stamp migration in progress) is
    no reason to refuse: a live repository is always in some of those states, and the
    copy carries them (`carries`), so the branch converges at its own head as the base
    does at its."""
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY
    from server.code.app.index.pass_stream import SLICE_KEY as COMMIT_SLICE
    from server.code.app.index.pass_stream import slice_in_flight
    from server.code.domain.index.state import STAGE_KEY

    if not same_repository(base, cfg) or base.namespace == cfg.namespace:
        return "it is not another branch of this repository"
    if not _same_profile(base, cfg):
        return "its path prefixes or exclusion rules differ"
    state = await repo.all_state(base.org, base.namespace)
    if not _value(state, "git_head"):
        return "it has no index yet"
    if slice_in_flight(_value(state, COMMIT_SLICE), _value(state, "git_head")):
        # Its commit's slices are written and its `git_head` is not: the rows it holds
        # are one commit's and the head it reports another's.
        return MID_COMMIT
    if _value(state, SLICE_KEY) or _value(state, STAGE_KEY) in ("queued", "cloning", "indexing"):
        return "its first index is not finished"
    return await access_refusal(base, cfg)


async def offer(org: str, ns: str, candidates: list[str], *, named: bool = False) -> None:
    """Record the bases a new branch may be built from (`branch_base.seed_bases`), over what
    an earlier namespace of the name left; `named` when the add named the base. No
    candidates deletes the document: a namespace name registered afresh starts its index in
    full."""
    await seed_state.offer(org, ns, candidates, named=named)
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
    the full build (no base recorded, none qualifies, or a full build is under way). The
    branch is left for a later pass while another pass builds it, and when the document
    moved since a step read it (`SeedMoved`: an erasure, a new add); the next call reads
    what is there."""
    from server.code.app.index.entry_lock import EntryLockHeld, pass_lease

    org, ns = cfg.org, cfg.namespace
    if (await seed_state.body(org, ns)).get("phase") in (None, "", seed_state.DONE):
        return None
    try:
        async with pass_lease("code_seed", org, ns):
            return await _build_step(cfg, repo, head, result=result, stop_after=stop_after)
    except EntryLockHeld:
        logger.info("seed: %s is being built by another pass", cfg.label)
        return {"done": 0, "total": 0, "stage": "indexing"}
    except seed_state.SeedMoved as e:
        logger.info("seed: %s", e)
        return {"done": 0, "total": 0, "stage": "indexing", "partial": True}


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
    # As a slice of the first index: a call takes on at most `code_bootstrap_files_per_pass`
    # files over its phases together, so one build does not hold the pass from the other
    # entries. `room` is what is left of it.
    room = [max(1, int(settings.code_bootstrap_files_per_pass))]
    # A process that read the document at `choose` and resumes at `heal` (another
    # process chose, copied and stopped) never saw the chooser's `remember`: bind the
    # seed from the current document before any step can ingest, so unchanged chunks
    # keep the identifiers the copy gave them across processes.
    if bound := str(detail.get("chunk_id_seed") or ""):
        id_seed.remember(org, ns, bound)
    if _value(await repo.all_state(org, ns), SLICE_KEY):
        # A build that cannot read this row (or one that gave up) took the entry.
        await _give_up(repo, cfg, "a full build is under way")
        return None
    if phase == GIVING_UP:
        # A give-up that stopped before it ended: the discard may not have run.
        await _give_up(repo, cfg, str(detail.get("full") or "an earlier give-up"))
        return None
    if phase == CHOOSE:
        base = await _choose(repo, cfg, head, detail)
        if not base:  # `WAITING`, or None: it gave up
            return None if base is None else await _wait_for_a_base(repo, cfg)
        phase, detail = COPY, {"base": base}
    base_ns = str(detail.get("base") or "")
    # Before the copy and before every step a resume can start at, finish included: the
    # base may have stopped qualifying to seed the branch since the choice or the copy.
    if why := await _barred(cfg, base_ns):
        await _give_up(repo, cfg, why)
        return None
    if phase in (EDGES, DEPENDENTS, FINISH) and str(detail.get("head") or "") != head:
        # The branch moved after its heal: it is healed again at the head it is published at.
        # A resume at `finish` is covered too: its detail names the head the heal reconciled.
        # The rewind is persisted from the phase observed before the heal writes from it.
        await seed_state.advance(org, ns, HEAL, expect=(phase,), head=head, base=base_ns)
        phase, detail = HEAL, {"base": base_ns, "head": head}
    if phase == HEAL:
        # The head of a finish the branch moved past, or one a rewind that stopped here left.
        await _clear_watermark(repo, org, ns)
    if phase == COPY:
        copied = await _copy_phase(repo, cfg, base_ns)
        if copied is not None:
            return None if copied is _GAVE_UP else copied
        phase, detail = HEAL, {"base": base_ns}
    if phase == HEAL:
        owed = await _heal_phase(repo, cfg, head, detail, result, stop_after, room)
        if owed is None:
            return None
        if owed:
            return await _progress(repo, cfg, HEAL, base_ns, stop_after, owed=owed)
        phase, detail = EDGES, {"base": base_ns}
    if phase == EDGES:
        left = await _edges_phase(repo, cfg, head, detail, stop_after, room)
        if left is None:
            return None
        if left:
            return await _progress(repo, cfg, EDGES, base_ns, stop_after, owed=left)
        phase = DEPENDENTS
    if phase == DEPENDENTS:
        queued = await _drain_phase(repo, cfg, head, base_ns, stop_after, room)
        if queued:
            return await _progress(repo, cfg, DEPENDENTS, base_ns, stop_after, owed=queued)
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
        return f"{quoted_name(base_ns)} is no longer an index here"
    return await access_refusal(base, cfg)


async def _give_up(repo: Any, cfg: Any, why: str, *, leftover: bool = False) -> None:
    """The branch takes the full build: its seed goes back to its own name. The phase
    `giving_up` is written first, with whether rows go too (`discard`): they do once the build
    is past `choose`, or when the choice found live rows under the branch (`leftover`). A
    call that stops before the document ends (`done`, with why) leaves `giving_up`, and the
    next call runs the give-up again as it was recorded. Every caller returns None to the
    ingest pass in the same call, so the full build starts at once."""
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY

    org, ns = cfg.org, cfg.namespace
    logger.info("seed: %s is built in full: %s", cfg.label, why)
    have = await seed_state.body(org, ns)
    phase = have.get("phase")
    discard = bool(have.get("discard")) if phase == GIVING_UP else leftover or phase != CHOOSE
    await seed_state.advance(
        org,
        ns,
        GIVING_UP,
        expect=(CHOOSE, *seed_state.RUNNING, GIVING_UP),
        full=why,
        discard=discard,
    )
    if discard:
        # The full build resumes from the file cursor, so that goes back before the rows do:
        # a discard that left it at its mark would tombstone files the build would not index
        # again. The rows are the copy's and the heal's own: a row left live under a path the
        # head lacks would stay searchable.
        await repo.set_state(org, ns, SLICE_KEY, "")
        await _clear_watermark(repo, org, ns)
        await repo.seed_discard(org, ns)
    await _drop_carried(repo, cfg)
    await seed_state.settle(org, ns, full=why)
    id_seed.remember(org, ns, "")


async def _clear_watermark(repo: Any, org: str, ns: str) -> None:
    """Clear the branch's `git_head` when the build returns to unpublished work or
    discards its copied rows: the watermark a seeded finish wrote before the document
    said `done` must not keep the branch readable while rows are healed or discarded."""
    if await repo.get_state(org, ns, "git_head"):
        await repo.set_state(org, ns, "git_head", "")


async def _wait_for_a_base(repo: Any, cfg: Any) -> dict[str, Any]:
    """The progress of a pass that chose nothing yet: the document stays in `choose`."""
    return await _progress(repo, cfg, CHOOSE, "", None, waiting="busy")


async def _choose(repo: Any, cfg: Any, head: str, detail: dict[str, Any]) -> str | None:
    """Pick the base and record it with the inherited seed; `WAITING`, nothing written, when
    none qualifies now and one is only mid-commit, which its next pass ends (the copy waits
    for the same reason); None (after recording why) when no candidate qualifies or the
    nearest, unless the add named it, is too far to pay: the copy is cheap, but the
    re-extract of the files that depend on the differing ones grows with their number until
    it costs what the full build does (`code_seed_max_differing_share`)."""
    share = float(settings.code_seed_max_differing_share)
    if await repo.seed_target_rows(cfg.org, cfg.namespace):
        await _give_up(repo, cfg, "the branch already holds rows", leftover=True)
        return None
    if share <= 0:
        await _give_up(repo, cfg, "seeding is off (code_seed_max_differing_share is 0)")
        return None
    best, best_diff, best_total, why = await _nearest(repo, cfg, head, detail)
    if not best and why == MID_COMMIT:
        return WAITING
    if not best:
        await _give_up(repo, cfg, why)
        return None
    if not detail.get("named") and best_diff > share * best_total:
        await _give_up(
            repo,
            cfg,
            f"{best} is the nearest base and {best_diff} of {best_total} files differ, over "
            f"the {share:.0%} a seed pays for (code_seed_max_differing_share)",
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
    hold between them, ''); ('', 0, 0, why none qualifies) otherwise, where `MID_COMMIT`
    alone means a candidate may qualify at the next pass. A file counts as differing when
    its blob at the base's `git_head` is not its blob at `head`, so the files ingest refuses
    (binary, translations, images) weigh nothing unless they changed."""
    from server.code.app.index import gitrepo
    from server.code.app.index.denylist import load_denylist, takes_path
    from server.code.domain.index.repos import repo_for_namespace

    tree = await gitrepo.ls_tree_blobs(cfg.git_dir, head)
    rules = await load_denylist(cfg, head, gitrepo.show_file)
    wanted = {
        p: b for p, b in tree.items() if takes_path(cfg.path_prefixes, rules, p, declared=True)
    }
    best, best_diff, best_total, why = "", -1, 0, "no candidate"
    mid_commit = False
    for ns in [str(c) for c in detail.get("candidates") or []]:
        base = repo_for_namespace(cfg.org, ns)
        if base is None:
            why = f"{ns}: it is not indexed here"
            continue
        refusal = await base_refusal(repo, base, cfg)
        if not refusal:
            base_head = await repo.get_state(cfg.org, ns, "git_head")
            if await load_denylist(base, base_head, gitrepo.show_file) != rules:
                refusal = "its ignore rules differ at its head"
        if refusal:
            why = f"{ns}: {refusal}"
            mid_commit = mid_commit or refusal == MID_COMMIT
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
    return "", 0, 0, MID_COMMIT if mid_commit else why


# What `_copy_phase` returns once the base no longer qualifies and the give-up has run:
# the branch takes the full build in the same call.
_GAVE_UP: dict[str, Any] = {}


async def _copy_phase(repo: Any, cfg: Any, base_ns: str) -> dict[str, Any] | None:
    """The copy; None once it holds, else the progress to return (waiting on a lock or
    on a base that kept moving), or `_GAVE_UP` when the base no longer qualifies."""
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index.rows import version_now

    base = repo_for_namespace(cfg.org, base_ns)
    outcome = "the base is no longer indexed here" if base is None else await copy(repo, cfg, base)
    if outcome in ("busy", "moved"):
        return await _progress(repo, cfg, COPY, base_ns, None, waiting=outcome)
    if outcome:
        await _give_up(repo, cfg, outcome)
        return _GAVE_UP
    # The greatest of the clock and the copied row versions, so a replica clock step between
    # the last copy table and here cannot leave a copied row above the mark.
    mark = max([version_now(), *await repo.seed_write_mark(cfg.org, cfg.namespace)])
    await seed_state.advance(cfg.org, cfg.namespace, HEAL, expect=(COPY,), copy_mark=mark)
    return None


async def copy(repo: Any, cfg: Any, base: Any) -> str:
    """Copy the base's live rows into the branch: '' once a copy held, `busy` when
    another pass holds either entry, `moved` when the base was written to during every
    try, otherwise why the base no longer qualifies. The per-commit ingest takes no
    entry lock, so the lock keeps out the compiler-tier passes and other builds; the
    base's `git_head` and write mark, read before and after each try, are what prove
    nothing wrote to it during the copy."""
    from server.code.app.index import erasing
    from server.code.app.index.entry_lock import EntryLockHeld, check_held, entry_lock
    from server.code.store.index.seed_copy import SeedCopyMismatch, seed_tables

    org, ns, base_ns = cfg.org, cfg.namespace, base.namespace
    if await erasing.being_erased(org, base_ns):
        return "the base is being erased"

    try:
        async with entry_lock(org, ns, wait=False), entry_lock(org, base_ns, wait=False):
            for _ in range(_COPY_TRIES):
                if why := await base_refusal(repo, base, cfg):
                    await repo.seed_discard(org, ns)
                    # The base publishes its head at the end of its commit: the next pass
                    # finds it settled, so the branch waits rather than gives up.
                    return "busy" if why == MID_COMMIT else why
                before = (
                    await repo.get_state(org, base_ns, "git_head"),
                    await repo.seed_write_mark(org, base_ns),
                    await _owed_state(repo, org, base_ns),
                )
                await repo.seed_discard(org, ns)
                try:
                    copied = {}
                    for t in seed_tables():
                        check_held()
                        copied[t.table] = await repo.seed_copy_table(t, org, base_ns, ns)
                except SeedCopyMismatch as e:
                    logger.info("seed: %s: the base moved during the copy: %s", cfg.label, e)
                    continue
                after = (
                    await repo.get_state(org, base_ns, "git_head"),
                    await repo.seed_write_mark(org, base_ns),
                    await _owed_state(repo, org, base_ns),
                )
                if after == before:
                    await _carry(repo, cfg, base_ns, before[2])
                    logger.info(
                        "seed: %s copied from %s: %s, owed: %s",
                        cfg.label,
                        base_ns,
                        copied,
                        sorted(before[2]),
                    )
                    return ""
                logger.info("seed: %s: %s was written to during the copy", cfg.label, base_ns)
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


async def _carry(repo: Any, cfg: Any, base_ns: str, owed: dict[str, tuple[str, str]]) -> None:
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
    (`base_ns` empty), cleared after the last one is gone."""
    from server.code.app.index.dependents import OWED_KEY

    held = await repo.all_state(cfg.org, cfg.namespace)
    doc = await seed_state.body(cfg.org, cfg.namespace)
    stale = {k for k in held if carries(k)} if doc.get("carried_from") else set()
    if base_ns:
        await seed_state.note(cfg.org, cfg.namespace, carried_from=base_ns)
    for key in sorted(set(owed) | stale):
        value, detail = owed.get(key, ("", ""))
        write = repo.rewrite_state if key == OWED_KEY else repo.set_state
        await write(cfg.org, cfg.namespace, key, value, detail)
    if not base_ns:
        await seed_state.note(cfg.org, cfg.namespace, carried_from="")


async def _drop_carried(repo: Any, cfg: Any) -> None:
    """The branch takes the full build: what it carried from the base goes, so that the
    build records its own stamps and owes nothing the base owed."""
    if (await seed_state.body(cfg.org, cfg.namespace)).get("carried_from"):
        await _carry(repo, cfg, "", {})


async def _heal_phase(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
    result: Any,
    stop_after: float | None,
    room: list[int],
) -> int | None:
    """Heal the copied manifest at the branch head, a batch at a time until nothing is
    owed, `room` is spent or `stop_after` passes; returns the paths still owed, counting those whose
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
    error_tries: dict[str, int] = dict(detail.get(_ERROR_TRIES) or {}) if same_head else {}
    in_scope = await _scope(cfg, head)
    record = await _owed_record(repo, cfg)

    async def _record() -> None:
        merged: dict[str, Any] = {
            _UNINDEXABLE: unindexable,
            _RETIRED: sorted(retired),
            _ERROR_TRIES: error_tries,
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

    unsettled = await _retire_error_payloads(
        repo, cfg, record, head, stop_after=stop_after, tries=error_tries
    )
    if unsettled:
        await _record()  # the attempts that did not settle count towards the spent try
        return unsettled + len(record)

    # Payload no manifest row names (`seed_orphan_paths`): the reconcile reads the manifest
    # alone, so it can neither retire it (the file is gone from the head) nor see it under a
    # file it indexes. Retired as a deleted file is, whether the base's copy or this heal's
    # own interrupted ingest wrote it; a path the head still has comes back as missing.
    if orphans := await repo.seed_orphan_paths(cfg.org, cfg.namespace):
        await reconcile.owe_dependents(repo, cfg, record, orphans)
        await _retire_payload(repo, cfg, orphans)
        logger.info("seed: %s: %d path(s) had payload and no manifest row", cfg.label, len(orphans))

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
        if found.truncated or (found.tree_ok and found.by_tree < found.paths_total):
            # Commits past `code_reconcile_max_commits` were never compared: the stale set
            # is a floor, so zero owed here is not nothing owed. A row with no blob is
            # judged by a diff of its commit, which cannot tell a copied row the branch
            # does not have (a commit unknown to the clone, or a deleted file whose test
            # facets stay). Publishing would serve copied rows that do not match the head:
            # take the full build, which loses no path, before any batch or publication.
            await _give_up(
                repo,
                cfg,
                "the history scan is truncated" if found.truncated else "a copied row has no blob",
            )
            return None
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
        if room[0] <= 0 or (stop_after is not None and time.monotonic() >= stop_after):
            break
        attempted, refused, dropped = await _heal_batch(
            repo, cfg, head, (stale, missing, gone), record, result, stop_after, room
        )
        if dropped:
            # The dependents step overflowed the queue and DROPPED paths the EDGES
            # pass will never revisit (their rows are not newer than the copy mark,
            # and the settled owed record no longer names them): a dropped caller
            # keeps a stale edge. The full build loses no path — take it, as a full
            # queue does.
            await _give_up(repo, cfg, "the dependents queue is full")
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
    the copy brought (`seed_retire_chunks`), then the test facets, then `ingest.tombstone_file`
    for the graph, the served model's chunks and, unless `keep_row`, the manifest row. The
    other models' rows go first so a retirement that stops leaves the live manifest for
    the next heal to find the path by; a manifest tombstoned first hides a path whose
    other-model rows are still live, which a search naming that model reads directly."""
    from server.code.app.index.ingest import tombstone_file
    from server.code.store.index import CodeRepo
    from server.embedding.embedder import get_embedder

    if not paths:
        return
    model = get_embedder().model_name
    await repo.seed_retire_chunks(cfg.org, cfg.namespace, paths)
    for path in paths:
        # The copy kept the base's test facets for the path, which an ordinary delete does
        # not retire (they are not the manifest's): they go before the manifest row does.
        facets = await repo.live_facets_for_path(cfg.org, cfg.namespace, path)
        await repo.insert_rows(
            "code_test_facets", [CodeRepo.tombstone_of("code_test_facets", r) for r in facets]
        )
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


async def _retire_error_payloads(
    repo: Any,
    cfg: Any,
    owed: dict[str, Any],
    head: str,
    *,
    stop_after: float | None = None,
    tries: dict[str, int] | None = None,
) -> int:
    """The payload a build that stopped between an ingest's error row and its tombstone
    left live: a file whose row carries `index_error` above the copy's mark with the
    copy's chunks still under it. `_heal_batch` settles it in the call that wrote the
    error, and a call that stopped there wrote the row and not the settlement. The resume
    heals nothing (the error row names the head, so the reconcile reads the file as
    current), so a full build would leave the base's chunks and symbols publishing under
    the branch's head. The rows themselves say which paths carry such a row; the
    document's persisted verdicts say whether the ingest that wrote each one actually
    produced no usable payload, so a restart with mixed chunk versions retires only the
    file the ingest left empty and keeps the payload of one that kept a copied chunk,
    wrote a new one and then degraded on a later stage.

    A path with no verdict is a path whose ingest ran and whose verdict write did not
    land: that is not a negative verdict (the ingest may have kept a payload), so the
    resume ingests it again (the ingest is idempotent over the head, and the same stats
    decide as in the batch), records the verdict and only then retires. A path is
    settled when that ingest returned stats for it: one that raised, or that the stop
    came before, left the row and the payload as they were, so the path stays owed
    (counted in the return) until a retry settles it; `_HEAL_TRIES` retries that did not
    (`tries`, the document's, per head) are a spent try, and the stale payload is
    retired as an empty verdict's is. Returns the paths still owed; the heal stays owed
    for those. The callers named in the symbols that go re-resolve.
    """
    from server.code.app.index import reconcile
    from server.embedding.embedder import get_embedder

    body = await seed_state.body(cfg.org, cfg.namespace)
    mark = int(body.get("copy_mark") or 0)
    if mark <= 0:
        raise seed_state.SeedMoved(f"{quoted_name(cfg.namespace)}: the copy mark is gone")
    paths = await repo.seed_error_payloads(cfg.org, cfg.namespace, mark)
    verdicts = dict(body.get(_PAYLOAD_EMPTY) or {})
    unknown = [p for p in paths if p not in verdicts]
    left = 0
    if unknown:
        tries = tries if tries is not None else {}
        spent = [p for p in unknown if tries.get(p, 0) >= _HEAL_TRIES]
        retry = [p for p in unknown if p not in spent]
        if retry:
            healed = await reconcile.heal(
                repo, cfg, head, retry, embedder=get_embedder(), stop_after=stop_after
            )
            degraded, empty = _classify_errors(healed.file_stats)
            await _record_verdicts(cfg, degraded, empty)
            verdicts.update(dict.fromkeys(degraded, 0))
            verdicts.update(dict.fromkeys(empty, 1))
            # Stats exist for the files an ingest returned from; a clean one needs no
            # verdict. A raise is no stats and no settlement.
            returned = {str(getattr(s, "path", "")) for s in healed.file_stats}
            # `heal` stops before a round it does not start (the stop came first), so only
            # the first `attempted` paths were tried: a path past them was never reached,
            # is not a failed try, stays owed and is charged nothing.
            attempted = retry[: int(getattr(healed, "attempted", len(retry)) or 0)]
            left += len(retry) - len(attempted)
            for p in attempted:
                if p not in returned:
                    tries[p] = tries.get(p, 0) + 1
                    if tries[p] >= _HEAL_TRIES:
                        spent.append(p)
                    else:
                        left += 1
        if spent:
            await _record_verdicts(cfg, [], spent)
            verdicts.update(dict.fromkeys(spent, 1))
    paths = [p for p in paths if verdicts.get(p)]
    if not paths:
        return left
    await reconcile.owe_dependents(repo, cfg, owed, paths)
    await _retire_payload(repo, cfg, paths, keep_row=True)
    logger.info(
        "seed: %s: %d file(s) kept an error row and lost the copy's payload", cfg.label, len(paths)
    )
    return left


def _classify_errors(file_stats: list[Any]) -> tuple[list[str], list[str]]:
    """The (degraded, empty) paths among an ingest's file stats: a nonempty error can
    mean only parsing or edge extraction degraded (the Ruby parser fallback writes usable
    line chunks, and edge extraction can fail after chunks and symbols were written), so
    such a file keeps its payload, as a full build leaves it; only a file that wrote no
    payload would publish the base's chunks under the branch's head."""
    degraded: list[str] = []
    empty: list[str] = []
    for s in file_stats:
        if not getattr(s, "error", ""):
            continue
        wrote = sum(
            int(getattr(s, k, 0) or 0)
            for k in ("chunks_new", "chunks_kept", "chunks_moved", "symbols_new", "symbols_moved")
        )
        (degraded if wrote else empty).append(s.path)
    return degraded, empty


async def _forget_verdicts(cfg: Any, paths: list[str]) -> None:
    """Drop the recorded verdicts of `paths`, before an ingest of them: the verdict is
    bound to the ingest that decided it, and the one about to run may leave an error row
    its own verdict never lands for."""
    doc = await seed_state.body(cfg.org, cfg.namespace)
    verdicts = dict(doc.get(_PAYLOAD_EMPTY) or {})
    held = [p for p in paths if p in verdicts]
    if not held:
        return
    for p in held:
        del verdicts[p]
    await seed_state.note(cfg.org, cfg.namespace, payload_empty=verdicts)


async def _record_verdicts(cfg: Any, degraded: list[str], empty: list[str]) -> None:
    """Persist the per-file verdicts before anything is retired: the resume of a call that
    stopped between the error row and the tombstone decides from what an ingest produced,
    not from chunk versions a later pass cannot tell apart after a restart with mixed
    chunk versions."""
    if not (degraded or empty):
        return
    doc = await seed_state.body(cfg.org, cfg.namespace)
    verdicts = dict(doc.get(_PAYLOAD_EMPTY) or {})
    verdicts.update(dict.fromkeys(degraded, 0))
    verdicts.update(dict.fromkeys(empty, 1))
    await seed_state.note(cfg.org, cfg.namespace, payload_empty=verdicts)


async def _heal_batch(
    repo: Any,
    cfg: Any,
    head: str,
    paths: tuple[list[str], dict[str, str], list[str]],
    owed: dict[str, Any],
    result: Any,
    stop_after: float | None,
    room: list[int],
) -> tuple[list[str], dict[str, str], int]:
    """One batch of at most `room` paths (`paths`: the stale, the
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
    budget = max(1, room[0])
    embedder = get_embedder()
    # A verdict is the verdict of the ingest that recorded it: each ingest below starts
    # from none for its paths, so a call that stops after the error row and before its
    # own verdict resumes with the path unrecorded (and ingests it again), never with an
    # earlier head's verdict standing for it.
    await _forget_verdicts(
        cfg, [*stale[:budget], *list(missing)[: max(0, budget - len(stale[:budget]))]]
    )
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
            raise seed_state.SeedMoved(f"{quoted_name(cfg.namespace)}: the copy mark is gone")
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
    degraded, empty = _classify_errors(
        [*healed.file_stats, *((backfilled.file_stats) if backfilled else [])]
    )
    if degraded:
        # The payload is the branch's own; the error row stands as a full build leaves
        # it, and the reconcile reads the file as current.
        logger.info(
            "seed: %s: %d file(s) kept a degraded payload (parser or edge fallback)",
            cfg.label,
            len(degraded),
        )
    await _record_verdicts(cfg, degraded, empty)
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
    room[0] -= took + len(retire)
    deps = await reconcile.resolve_owed_dependents(
        repo,
        cfg,
        head,
        owed,
        result=result,
        stop_after=stop_after,
        max_files=max(1, room[0]),  # what goes over it is queued, and drained after
        keep_on_drop=True,
    )
    room[0] -= deps.reingested if deps is not None else 0
    attempted = (
        stale[: healed.attempted] + list(missing)[: backfilled.attempted if backfilled else 0]
    )
    return attempted, refused, (deps.dropped if deps is not None else 0)


async def _edges_phase(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
    stop_after: float | None,
    room: list[int],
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
        raise seed_state.SeedMoved(f"{quoted_name(cfg.namespace)}: the copy mark is gone")
    versions = await repo.file_versions(org, ns)
    paths = sorted(p for p, v in versions.items() if owed or v > mark)
    if not paths:
        return 0
    through = str(detail.get("through") or "")
    rest = paths[bisect.bisect_right(paths, through) :]
    denylist = await load_denylist(cfg, head, gitrepo.show_file)
    while rest and room[0] > 0:
        batch = rest[: room[0]]
        room[0] -= len(batch)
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
            await _give_up(repo, cfg, "the dependents queue is full")
            return None
        if cut:
            # The budget stopped the batch. Resuming at the first path it left undone keeps
            # a path that fails on sight from holding the step; a budget that expires on
            # the batch's last path leaves none, and the pass stops there rather than
            # fetching a batch it has no time to run.
            if untried:
                first = min(batch.index(p) for p in untried)
                through = batch[first - 1] if first else through
                rest = batch[first:] + rest[len(batch) :]
            else:
                through, rest = batch[-1], rest[len(batch) :]
            await seed_state.advance(
                org, ns, EDGES, expect=(HEAL, EDGES), through=through, head=head
            )
            return len(rest)
        through, rest = batch[-1], rest[len(batch) :]
    if rest:  # the call's files are spent: the next pass goes on from `through`
        await seed_state.advance(org, ns, EDGES, expect=(HEAL, EDGES), through=through, head=head)
        return len(rest)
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


async def _drain_phase(
    repo: Any, cfg: Any, head: str, base_ns: str, stop_after: float | None, room: list[int]
) -> int:
    """Drain the dependents the batches queued, as many as `room` has left; returns how
    many are still queued. A drain that re-extracts nothing leaves the rest to the
    reconcile of the published branch, as a commit's overflow is left."""
    from server.code.app.index.dependents import read_pending
    from server.code.app.index.reconcile import drain_dependents_pending
    from server.embedding.embedder import get_embedder

    await seed_state.advance(
        cfg.org, cfg.namespace, DEPENDENTS, expect=(HEAL, EDGES, DEPENDENTS), head=head
    )
    if room[0] <= 0:
        return len((await read_pending(repo, cfg.org, cfg.namespace))[0])
    drained = await drain_dependents_pending(
        repo,
        cfg,
        head,
        budget=room[0],
        embedding_model=get_embedder().model_name,
        stop_after=stop_after,
    )
    room[0] -= drained.files
    if not drained.remaining:
        return 0
    if (stop_after is not None and time.monotonic() >= stop_after) or drained.files:
        # The budget or the call's files ran out: what remains is owed, not zero work to
        # publish.
        return int(drained.remaining)
    logger.warning(
        "seed: %s: %d queued dependents re-extract nothing; the reconcile keeps them",
        cfg.label,
        drained.remaining,
    )
    return 0


async def _progress(
    repo: Any, cfg: Any, phase: str, base_ns: str, stop_after: float | None, **detail: Any
) -> dict[str, Any]:
    """The stage the card shows while the build runs, and the leg's progress (`partial`:
    the pass budget cut it; a call that spent its files is as a spent slice, not cut)."""
    partial = stop_after is not None and time.monotonic() >= stop_after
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

    files = len(await repo.file_identities(cfg.org, cfg.namespace))
    await seed_state.advance(cfg.org, cfg.namespace, FINISH, expect=(DEPENDENTS, FINISH), head=head)
    stage = await finish_first_index(repo, cfg.org, cfg.namespace, head, files, seeded=True)
    await seed_state.complete(cfg.org, cfg.namespace, built_from=base_ns)
    return {"done": files, "total": files, "stage": stage}
