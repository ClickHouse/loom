"""A new branch built from its base, instead of from every file.

`code.repo.add_branch` records the indexed branches a new branch may be built from
(`branch_base.seed_bases`; `seed_state` holds the document). The first-index leg of the
ingest pass then builds the branch here, resumed from the document's phase:

1. choose: of the candidates `base_refusal` lets through, the one whose tree differs from
   the branch head in the fewest files, when those files are at most
   `code_seed_max_differing_share` of the files the two hold between them. A base the add
   named is taken whatever the distance. The head is fixed here: a commit that arrives
   during the build is the walk of the published branch.
2. copy: the base's rows of the files whose content is the same at the head, server-side
   (`SeedCopyMixin`). Nothing of any other file enters the branch.
3. repair: the reconcile of the ingest pass (`ingest_pass._maybe_reconcile`) at the head,
   pass after pass, until it owes nothing: it indexes the files the branch lacks and
   re-resolves the files that depend on them.
4. finish: the first index (`bootstrap._finish`), then the document ends (`seed_state.complete`).

None qualifies, the nearest is too far, the head leaves the clone or the dependents queue
overflows: the branch takes the full build (`bootstrap.index_slice`) and the document records
why (`_give_up`).

While it is built the branch is as any branch in its first index: stage `indexing`, no
`git_head`, its rows so far served with freshness `unknown`. Compiler tiers are not copied:
a branch built from a base runs them in full.

A call takes on at most `code_bootstrap_files_per_pass` files, as a slice of the first index
does, and runs under the branch's `code_seed` lease (`entry_lock.pass_lease`) on either
store: one pass at a time builds a branch. What a stopped call left, a give-up included, the
next call takes up from the document's phase.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Collection
from typing import Any

from server.code.app.index import id_seed, seed_state
from server.code.app.index.seed_state import (
    CHOOSE,
    COPY,
    GIVING_UP,
    REPAIR,
)
from server.core.ch import sequential_reads
from server.settings import settings

logger = logging.getLogger("loom.code_index.seed")

# Tries of the copy in one call while the base keeps moving under it; the next pass
# tries again.
_COPY_TRIES = 3
# The state key of the reconcile's record (`ingest_pass._maybe_reconcile`).
_RECONCILE_KEY = "reconcile"
# What a pass of the reconcile got done, by the counts of its record.
_DONE_COUNTS = (
    "healed",
    "backfilled",
    "gone_tombstoned",
    "dependents_drained",
)
_EDGES_OWED_KEY = "backfill_edges_owed:index"
_STAMP_PREFIX = "extractor_stamp"
# The base is between a commit's slices and its `git_head` write (`pass_stream.SLICE_KEY`):
# a copy taken now would take one commit's rows under another's head.
MID_COMMIT = "it is mid-commit"
# A queue past `code_ingest_dependents_pending_max` drops what does not fit, and the file it
# dropped would keep its missing or old edges: the full build loses none.
_QUEUE_FULL = "the dependents queue is full"
# What `_choose` returns when the branch waits for a candidate that is mid-commit.
WAITING = ""


def _value(state: Any, key: str) -> str:
    return str((state.get(key) or {}).get("value") or "")


def _detail(state: Any, key: str) -> str:
    return str((state.get(key) or {}).get("detail") or "")


def _mid_commit(state: Any) -> bool:
    """Whether the namespace is between a commit's slices and its `git_head` write
    (`pass_stream.SLICE_KEY`): the slices of a commit on top of its `git_head` are written
    and the head is not moved. A cursor naming another base is one a pass left behind after
    it moved."""
    from server.code.app.index.pass_stream import SLICE_KEY as COMMIT_SLICE

    return _value(state, COMMIT_SLICE).startswith(_value(state, "git_head") + "..")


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

    return key in (PENDING_KEY, OWED_KEY) or key.startswith(_STAMP_PREFIX)


async def base_refusal(repo: Any, base: Any, cfg: Any) -> str:
    """Why `base` cannot seed `cfg` now; '' when it can. The base must be another
    branch of the same repository with the same extraction profile, indexed, with no
    first index or build under way. A base that is behind (dependents queued or owed, a
    second edge pass owed, files to heal, an extractor stamp migration in progress) is
    no reason to refuse: a live repository is always in some of those states, and the
    copy carries them (`carries`), so the branch converges at its own head as the base
    does at its."""
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY
    from server.code.domain.index.repos import INDEXED_ELSEWHERE, externally_indexed
    from server.code.domain.index.state import STAGE_KEY

    if not same_repository(base, cfg) or base.namespace == cfg.namespace:
        return "it is not another branch of this repository"
    if externally_indexed(base):
        return f"it {INDEXED_ELSEWHERE}"
    if not _same_profile(base, cfg):
        return "its path prefixes or exclusion rules differ"
    state = await repo.all_state(base.org, base.namespace)
    if not _value(state, "git_head"):
        return "it has no index yet"
    if _mid_commit(state):
        return MID_COMMIT
    if _value(state, SLICE_KEY) or _value(state, STAGE_KEY) in ("queued", "cloning", "indexing"):
        return "its first index is not finished"
    if _value(state, _EDGES_OWED_KEY):
        return "its backfill has not bound its edges yet"
    return ""


async def offer(org: str, ns: str, candidates: list[str], *, named: bool = False) -> None:
    """Record the bases a new branch may be built from (`branch_base.seed_bases`), over what
    an earlier namespace of the name left; `named` when the add named the base. No
    candidates deletes the document: a namespace name registered afresh starts its index in
    full."""
    await seed_state.offer(org, ns, candidates, named=named)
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
    from server.code.app.index import gitrepo
    from server.code.app.index.bootstrap import CURSOR_KEY as SLICE_KEY
    from server.code.app.index.pass_budget import git_text_source

    org, ns = cfg.org, cfg.namespace
    detail = await seed_state.body(org, ns)
    phase = str(detail.get("phase") or "")
    if phase in ("", seed_state.DONE):
        return None
    # A process that resumes a build another one chose the base of never saw the chooser
    # `remember`: bind the seed before any step can ingest.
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
    if not (settings.code_reconcile_enabled and settings.code_ingest_dependents_enabled):
        await _give_up(repo, cfg, "code_reconcile_enabled or code_ingest_dependents_enabled is off")
        return None
    if phase == CHOOSE:
        base = await _choose(repo, cfg, head, detail)
        if not base:  # `WAITING`, or None: it gave up
            return None if base is None else await _wait_for_a_base(repo, cfg)
        phase, detail = COPY, {"base": base, "head": head}
    base_ns = str(detail.get("base") or "")
    # The commit the base was chosen for is the one the branch is built and published at; a
    # commit that arrives meanwhile is the walk of the published branch.
    head = str(detail.get("head") or "")
    if not await gitrepo.has_commit(cfg.git_dir, head):
        await _give_up(repo, cfg, f"its commit {head[:12]} is no longer in the clone")
        return None
    with git_text_source(cfg.git_dir, head):
        if phase == COPY:
            copied = await _copy_phase(repo, cfg, base_ns, head)
            if copied is not None:
                return None if copied is _GAVE_UP else copied
        owed = await _repair(repo, cfg, head, result, stop_after)
        if owed is None:
            return None
        if owed:
            return await _progress(repo, cfg, REPAIR, base_ns, stop_after, owed=owed)
        return await _finish(repo, cfg, head, base_ns)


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
        # again. A watermark over discarded rows would keep the branch from its full build.
        await repo.set_state(org, ns, SLICE_KEY, "")
        if await repo.get_state(org, ns, "git_head"):
            await repo.set_state(org, ns, "git_head", "")
        await repo.seed_discard(org, ns)
        # What the copy carried and the repair recorded: the full build records its own.
        for key in await repo.all_state(org, ns):
            if carries(key) or key == _RECONCILE_KEY:
                await _write_owed(repo, org, ns, key, "", "")
    await seed_state.settle(org, ns, full=why)
    id_seed.remember(org, ns, "")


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
        head=head,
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

    rules = await load_denylist(cfg, head, gitrepo.show_file)
    wanted = await _tree_in_scope(cfg, head)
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
            if not await asyncio.to_thread(os.path.isdir, base.git_dir):
                refusal = "its clone is not on this worker"
            elif not await gitrepo.has_commit(base.git_dir, base_head):
                refusal = f"its commit {base_head[:12]} is not in its clone"
            elif await load_denylist(base, base_head, gitrepo.show_file) != rules:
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


async def _tree_in_scope(cfg: Any, head: str) -> dict[str, str]:
    """path -> blob of the files at `head` the branch's own rules take."""
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest_pass import _scope_of

    in_scope = await _scope_of(cfg, head)
    return {
        p: b for p, b in (await gitrepo.ls_tree_blobs(cfg.git_dir, head)).items() if in_scope(p)
    }


# What `_copy_phase` returns once the base no longer qualifies and the give-up has run:
# the branch takes the full build in the same call.
_GAVE_UP: dict[str, Any] = {}


async def _copy_phase(repo: Any, cfg: Any, base_ns: str, head: str) -> dict[str, Any] | None:
    """The copy; None once it holds, else the progress to return (waiting on a lock or
    on a base that kept moving), or `_GAVE_UP` when the base no longer qualifies."""
    from server.code.domain.index.repos import repo_for_namespace

    base = repo_for_namespace(cfg.org, base_ns)
    outcome = (
        "the base is no longer indexed here" if base is None else await copy(repo, cfg, base, head)
    )
    if outcome in ("busy", "moved"):
        return await _progress(repo, cfg, COPY, base_ns, None, waiting=outcome)
    if outcome:
        await _give_up(repo, cfg, outcome)
        return _GAVE_UP
    await seed_state.advance(cfg.org, cfg.namespace, REPAIR, expect=(COPY,))
    return None


async def copy(repo: Any, cfg: Any, base: Any, head: str) -> str:
    """Copy into the branch the base rows of the files whose content is the same at `head`:
    '' once a copy held, `busy` when another pass holds either entry, `moved` when the base
    was written to during every try, otherwise why the base no longer qualifies. The
    per-commit ingest takes no entry lock, so the lock keeps out the compiler-tier passes
    and other builds; the base's `git_head` and write mark, read before and after each try,
    are what prove nothing wrote to it during the copy."""
    from server.code.app.index import erasing
    from server.code.app.index.entry_lock import EntryLockHeld, entry_lock

    org, ns, base_ns = cfg.org, cfg.namespace, base.namespace
    if await erasing.being_erased(org, base_ns):
        return "the base is being erased"
    wanted = await _tree_in_scope(cfg, head)
    try:
        async with entry_lock(org, ns, wait=False), entry_lock(org, base_ns, wait=False):
            for _ in range(_COPY_TRIES):
                if why := await base_refusal(repo, base, cfg):
                    await repo.seed_discard(org, ns)
                    # The base publishes its head at the end of its commit: the next pass
                    # finds it settled, so the branch waits rather than gives up.
                    return "busy" if why == MID_COMMIT else why
                if (outcome := await _copied(repo, cfg, base_ns, head, wanted)) != "moved":
                    return outcome
            await repo.seed_discard(org, ns)
            return "moved"
    except EntryLockHeld:
        return "busy"


async def _copied(repo: Any, cfg: Any, base_ns: str, head: str, wanted: dict[str, str]) -> str:
    """One try of the copy, over an emptied branch: '' when it held, `moved` when the base was
    written to during it, else why the branch takes the full build.

    What a copied row says is true of the branch: it is what an ingest of the file at `head`
    writes. A file whose edges point at something the branch does not hold yet comes without
    its edges, declined sites and guards (`seed_unbound_paths`), and is queued for the drain
    that derives them. For every file of the base that stays out, the symbols the base holds
    for it are owed, as a reconcile records them before it changes a file (`dependents.owe`):
    the copied files' declined sites and ambiguous calls were derived with those names."""
    from server.code.app.index.entry_lock import check_held
    from server.code.app.index.reconcile import symbol_keys
    from server.code.store.index import version_now
    from server.code.store.index.seed_copy import SeedCopyMismatch, seed_tables
    from server.embedding.embedder import get_embedder

    org, ns = cfg.org, cfg.namespace

    async def base_now() -> tuple[Any, ...]:
        state = await repo.all_state(org, base_ns)
        return (
            _value(state, "git_head"),
            await repo.seed_write_mark(org, base_ns),
            _owed_state(state),
            _mid_commit(state),
        )

    before = await base_now()
    ceilings = dict(zip((t.table for t in seed_tables()), before[1], strict=True))
    await repo.seed_discard(org, ns)
    held = {p: b for p, _c, b in await repo.file_identities(org, base_ns)}
    model = get_embedder().model_name
    # A file whose rows the base wrote past its manifest row is not the manifest's: it stays out.
    same = {p for p, b in held.items() if b and wanted.get(p) == b}
    same -= await repo.seed_unsettled(org, base_ns, model)
    # A file whose chunk holds a symbol the base's one row names for a file that stays out, or
    # that has no live row (its last owner deleted), has the symbol in a full index but not in
    # the copy; it stays out too, and so on.
    displaced = await repo.seed_displaced(org, base_ns, model)
    while gone := {p for p, owner in displaced if p in same and owner not in same}:
        same -= gone
    paths = sorted(same)
    copied: dict[str, int] = {}
    version = version_now()
    try:
        for t in seed_tables():
            check_held()
            copied[t.table] = await repo.seed_copy_table(
                t, org, base_ns, ns, head, paths, ceilings[t.table], version
            )
    except SeedCopyMismatch as e:
        logger.info("seed: %s: the base moved during the copy: %s", cfg.label, e)
        return "moved"
    with sequential_reads():
        copied_paths = {p for p, _c, _b in await repo.file_identities(org, ns)}
    left_out = sorted(held.keys() - copied_paths)
    keys = await symbol_keys(repo, org, base_ns, left_out)
    unbound = await repo.seed_unbound_paths(org, base_ns, ns)
    after = await base_now()
    if after != before or after[3]:
        # A commit under way at either sample: its chunks may be of a commit its manifest
        # is not.
        logger.info("seed: %s: %s was written to during the copy", cfg.label, base_ns)
        return "moved"
    logger.info(
        "seed: %s copied from %s: %s, %d of its files left out, %d to bind again, owed: %s",
        cfg.label,
        base_ns,
        copied,
        len(left_out),
        len(unbound),
        sorted(before[2]),
    )
    return await _carry(repo, cfg, head, before[2], keys, unbound, wanted.keys())


def _owed_state(state: Any) -> dict[str, tuple[str, str]]:
    """The state rows `carries` names in a namespace's state rows (`all_state`), as
    (value, detail) by key."""
    return {
        k: (str(e.get("value") or ""), str(e.get("detail") or ""))
        for k, e in state.items()
        if carries(k)
    }


async def _write_owed(repo: Any, org: str, ns: str, key: str, value: str, detail: str) -> None:
    from server.code.app.index.dependents import OWED_KEY

    write = repo.rewrite_state if key == OWED_KEY else repo.set_state
    await write(org, ns, key, value, detail)


async def _carry(
    repo: Any,
    cfg: Any,
    head: str,
    owed: dict[str, tuple[str, str]],
    left_out: dict[str, Any],
    unbound: list[str],
    tree: Collection[str],
) -> str:
    """Give the branch the base's owed state as of the copied mark, so that its own passes
    owe what the base's owe: the dependents queue, the record of the dependents steps owed,
    and the extractor stamps with the migration's cursor (the copied files up to `through`
    are at the running extractor, the rest are not). `left_out` joins that record and
    `unbound` the queue, which keeps the files of `tree` only. A row a previous try carried
    and the base no longer holds is cleared. Returns why the branch takes the full build
    when the queue has no room."""
    from server.code.app.index.dependents import PENDING_KEY, owe, read_pending, write_pending

    org, ns = cfg.org, cfg.namespace
    held = {k for k in await repo.all_state(org, ns) if carries(k)}
    for key in sorted(set(owed) | held):
        await _write_owed(repo, org, ns, key, *owed.get(key, ("", "")))
    queued = sorted({*(await read_pending(repo, org, ns))[0], *unbound} & set(tree))
    if len(queued) > int(settings.code_ingest_dependents_pending_max):
        return _QUEUE_FULL
    if PENDING_KEY in owed or queued:
        # nothing dropped so far: what the base dropped is the base's
        await write_pending(repo, org, ns, queued, head=head)
    if left_out:
        await owe(repo, org, ns, left_out)
    return ""


async def _repair(
    repo: Any, cfg: Any, head: str, result: Any, stop_after: float | None
) -> int | None:
    """The reconcile of the ingest pass (`ingest_pass._maybe_reconcile`) at `head`, pass
    after pass, until it owes nothing: what is still owed, 0 when the branch can be
    published, or None when it took the full build. First the passes that index the files
    the copy left out, then the ones that bind: the dependents step and the queue re-extract
    edges against the names the branch holds, so they wait until every file is in. The files
    the passes indexed are queued too, since a file bound before a later one was in. The
    branch is ready when the owed record is empty, the queue left as main leaves it after a
    first index. A call takes on at most `code_bootstrap_files_per_pass` files, as a slice of
    the first index, and ends when it has spent them.

    A repair that cannot go on takes the full build: a tree of the branch that cannot be
    scanned, or a call that had the time and made the owed record no smaller (a file that
    keeps failing would hold the files behind it). A call the pass budget cut, or one the
    reconcile failed in, leaves the repair to the next."""
    from server.code.app.index.dependents import owed_in, read_pending
    from server.code.app.index.ingest_pass import _UNINDEXABLE_KEPT, _maybe_reconcile
    from server.code.app.index.pass_budget import PassBudget

    org, ns = cfg.org, cfg.namespace
    budget = None if stop_after is None else PassBudget(time.monotonic(), stop_after)
    room = max(1, int(settings.code_bootstrap_files_per_pass))
    refused = len(_reconcile_record(await repo.all_state(org, ns)).get("unindexable") or {})
    files_only = True
    queued = 0  # the owed record, as the binding passes last left it
    while True:
        failed = len(result.errors)
        await _maybe_reconcile(
            repo,
            cfg,
            head,
            result,
            budget=budget,
            files=room,
            files_only=files_only,
            first_index=True,
        )
        state = await repo.all_state(org, ns)
        record, owed = _reconcile_record(state), owed_in(state)
        if len(result.errors) > failed:
            return 1 + len(owed)  # recorded; the next call goes on
        kept = len(record.get("unindexable") or {})
        # The record forgets the oldest refusal past this many, and would ask for it again in
        # every pass.
        if not record.get("tree_ok"):
            why = "the files of the branch cannot be listed"
        else:
            why = (
                f"over {_UNINDEXABLE_KEPT} files have nothing to index"
                if kept >= _UNINDEXABLE_KEPT
                else ""
            )
        if why:
            await _give_up(repo, cfg, why)
            return None
        did = kept - refused + sum(int(record.get(k) or 0) for k in _DONE_COUNTS)
        refused = kept
        room -= did
        cut = stop_after is not None and time.monotonic() >= stop_after
        dropped = 0
        stuck = False
        if files_only:
            left = (
                int(record["missing"])
                + sum(int(record[k]) for k in ("stale", "gone"))
                - sum(int(record[k]) for k in ("healed", "gone_tombstoned"))
            )
            if left > 0 and not did and not cut:
                await _give_up(repo, cfg, "a call indexed none of the files the copy left out")
                return None
            if left <= 0:
                files_only = False
                dropped = await _queue_for_binding(repo, cfg, head, owed)
                queued = len(owed)
                left = queued + 1  # a pass that binds is owed
        else:
            pending, detail = await read_pending(repo, org, ns)
            dropped = int(detail.get("dropped_total") or 0)
            left = len(owed) + (len(pending) if did or cut else 0)
            stuck = len(owed) >= queued and not did
            queued = len(owed)
        if dropped:
            # A dropped file keeps the edges it has; the full build loses none.
            await _give_up(repo, cfg, _QUEUE_FULL)
            return None
        if not left:
            return 0
        if stuck and not cut:
            await _give_up(repo, cfg, "a call made what the branch owes no smaller")
            return None
        if room <= 0 or cut or stuck:
            return left


async def _queue_for_binding(repo: Any, cfg: Any, head: str, owed: dict[str, Any]) -> int:
    """Every file is in: what the passes cached of the index was read before that, and the files
    they indexed are queued for the binding passes. The files the queue dropped."""
    from server.code.app.index.dependents import enqueue_pending
    from server.code.app.index.ingest_resolve import forget_index_reads

    forget_index_reads()
    if not owed:
        return 0
    present = {p for p, _c, _b in await repo.file_identities(cfg.org, cfg.namespace)}
    _, _, dropped = await enqueue_pending(
        repo,
        cfg.org,
        cfg.namespace,
        sorted(owed.keys() & present),
        head=head,
        pending_max=int(settings.code_ingest_dependents_pending_max),
    )
    return int(dropped)


def _reconcile_record(state: Any) -> dict[str, Any]:
    """The detail of the last reconcile in a namespace's state rows (`all_state`)."""
    try:
        return dict(json.loads(_detail(state, _RECONCILE_KEY) or "{}"))
    except ValueError:
        return {}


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
    """The end of a first index (`bootstrap._finish`), then the document's end. A stop
    between them leaves a published branch and a document in `repair`, which the ingest pass
    ends (`_run_repo`); a stop before the first leaves the build to finish at the same
    head."""
    from server.code.app.index import bootstrap

    files = len(await repo.file_identities(cfg.org, cfg.namespace))
    stage = await bootstrap._finish(repo, cfg.org, cfg.namespace, head, files)
    await seed_state.complete(cfg.org, cfg.namespace, built_from=base_ns)
    return {"done": files, "total": files, "stage": stage}
