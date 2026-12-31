"""One commit's ingest: its changed files in rounds, then the unit-risk refresh, the
merged PR's pack and brief, and the dependents the change re-resolves."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from server.code.app.index.denylist import default_denylist
from server.code.app.index.gitrepo import BlobTooLarge
from server.code.app.index.ingest import record_oversize
from server.code.app.index.newer_content import newer_paths
from server.code.app.index.pass_budget import _PR_NUMBER_RE, CodeIngestResult, git_text_source
from server.code.domain.index.repos import WHOLE_TREE
from server.core.ch import own_write_reads, stops_when_cut
from server.core.errors import caller_text
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.code.app.index.dependents import DependentsResult
    from server.code.app.index.ingest_stats import FileIngestStats

logger = logging.getLogger("loom.workers.code_ingest")

# A review brief cut short during a merge is built on its first read.
# not a setting: a stuck read must not hold the commit's lane and git_head past the pass
_BRIEF_SECONDS = 60.0
# how many of a file's symbols the pack lists, for a file written or kept, with the keys of
# ingest's `symbol_summaries`
_PACK_SYMBOLS_PER_FILE = 20
_PACK_SYMBOL_KEYS = ("qualified_name", "signature", "symbol_id", "path", "kind")


class CommitFiles(NamedTuple):
    """What `_ingest_commit_files` did with the commit's files."""

    changed_paths: list[str]  # every file it wrote or kept, for the risk refresh
    changed_symbols: list[dict[str, Any]]  # of the files it wrote, for the pack
    file_stats: list[FileIngestStats]  # each file's, refused too, for the risk refresh
    done: int  # how many of the commit's files are durable
    kept_files: list[str]  # files, deletes aside, it kept because a newer commit wrote them


async def _ingest_commit(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    base_sha: str,
    sha: str,
    *,
    embedder: Any,
    llm: Any,
    describe: bool,
    prefixes: tuple[str, ...],
    result: CodeIngestResult,
    build_pack: Any,
    estimate_tokens: Any,
    build_row: Any,
    gitrepo: Any,
    ingest_file: Any,
    tombstone_file: Any,
    embed_reuse_from: str = "",
    denylist: Any = None,
    build_brief: Any = None,
    skip: int = 0,
    clock: Any = None,
    on_round: Any = None,
) -> int | None:
    """None when the commit landed whole; else how many of its files are
    durable: a commit too big for one pass is ingested in
    round slices, each flushed before the next starts, and the caller keeps
    the watermark until the last slice lands."""
    entries = await gitrepo.diff_files(git_dir, base_sha, sha)
    entries = [e for e in entries if e.path.startswith(prefixes)]
    # `Foo.h` before `Foo.cpp`, so the source's edge stage
    # reads the header's chunks as this commit leaves them
    from server.code.app.index.ingest_headers import HEADER_EXTS

    entries.sort(key=lambda e: 0 if e.path.endswith(HEADER_EXTS) else 1)
    if len(entries) > settings.code_ingest_max_files_per_commit:
        logger.warning(
            "code_ingest: commit %s touches %d files (cap %d) — indexing the cap, "
            "rest heal on next backfill",
            sha[:12],
            len(entries),
            settings.code_ingest_max_files_per_commit,
        )
        entries = entries[: settings.code_ingest_max_files_per_commit]

    owed = None
    # the dependents steps' re-extracted files, whose edge moves the risk refresh reads
    dependents: list[DependentsResult] = []
    if settings.code_ingest_dependents_enabled or settings.code_closure_repair_enabled:
        from server.code.app.index.dependents import read_owed_record

        with own_write_reads():  # a killed step's record may sit on another replica
            owed, revision = await read_owed_record(repo, org, ns)
        if owed:
            # An earlier step's record runs first, as the retirement scan settles its own
            # ahead of the scan: a path this commit changes again keeps the older record,
            # so a name added and removed in between would never reach the delta. Until it
            # runs, the commit fails and waits for the next pass. It runs at the revision
            # whose writes it records, kept with it (this commit's when its own rounds
            # wrote it, the commit the index holds for a reconcile's), so a dependent, and
            # every sibling text it reads, is never read from a tree not landed.
            deps = await _resolve_owed(
                repo,
                org,
                ns,
                git_dir,
                revision or base_sha,
                owed,
                prefixes=prefixes,
                embedding_model=embedder.model_name,
                gitrepo=gitrepo,
                ingest_file=ingest_file,
                denylist=denylist,
                result=result,
                fail=True,
            )
            if deps:
                dependents.append(deps)
            owed = {}
    files = await _ingest_commit_files(
        repo,
        org,
        ns,
        git_dir,
        sha,
        entries,
        embedder=embedder,
        llm=llm,
        describe=describe,
        embed_reuse_from=embed_reuse_from,
        denylist=denylist,
        result=result,
        gitrepo=gitrepo,
        ingest_file=ingest_file,
        tombstone_file=tombstone_file,
        skip=skip,
        clock=clock,
        on_round=on_round,
        owed=owed,
    )

    if owed:
        deps = await _resolve_owed(
            repo,
            org,
            ns,
            git_dir,
            sha,
            owed,
            prefixes=prefixes,
            embedding_model=embedder.model_name,
            gitrepo=gitrepo,
            ingest_file=ingest_file,
            denylist=denylist,
            result=result,
        )
        if deps:
            dependents.append(deps)
    await _refresh_unit_risk(
        repo,
        org,
        ns,
        embedder.model_name,
        sha,
        files.changed_paths,
        [*files.file_stats, *dependents],
        result,
    )
    if files.done < len(entries):
        return files.done  # This slice's files and dependents are durable
    # The pack names every file of the commit, whichever slice ingested it.
    changed_paths = [e.path for e in entries]

    # Context pack when the squash-merge subject names a PR (#NNNNN).
    subject = await gitrepo.commit_subject(git_dir, sha)
    # Last #N in the subject wins: "Merge pull request #N" and "(#N)" both
    # put the PR number at the end.
    matches = _PR_NUMBER_RE.findall(subject)
    if matches and changed_paths:
        pr_number = int(matches[-1])
        listed = await _kept_symbols(repo, org, ns, git_dir, sha, files.kept_files, gitrepo)
        kept_symbols = [s for symbols in listed.values() for s in symbols]
        earlier_files = sum(1 for e in entries[:skip] if e.status != "D")
        pack = await build_pack(
            repo,
            org,
            ns,
            pr_number=pr_number,
            title=subject,
            commit_sha=sha,
            changed_paths=changed_paths,
            changed_symbols=files.changed_symbols + kept_symbols,
            unlisted_files=earlier_files + len(files.kept_files) - len(listed),
        )
        await repo.insert_rows(
            "code_context_packs",
            [
                build_row(
                    "code_context_packs",
                    org=org,
                    namespace=ns,
                    pr_number=pr_number,
                    merge_commit_sha=sha,
                    pack=pack,
                    pack_tokens=estimate_tokens(pack),
                )
            ],
        )
        result.packs_built += 1
        await _brief_after_pack(
            build_brief,
            repo,
            org,
            ns,
            git_dir=git_dir,
            pr_number=pr_number,
            title=subject,
            merge_sha=sha,
            parent_sha=base_sha,
            changed_paths=changed_paths,
            result=result,
            clock=clock,
        )
    return None


async def _ingest_commit_files(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    sha: str,
    entries: list[Any],
    *,
    embedder: Any,
    llm: Any,
    describe: bool,
    embed_reuse_from: str,
    denylist: Any,
    result: CodeIngestResult,
    gitrepo: Any,
    ingest_file: Any,
    tombstone_file: Any,
    skip: int = 0,
    clock: Any = None,
    on_round: Any = None,
    owed: dict[str, Any] | None = None,
) -> CommitFiles:
    """The commit's files, in rounds: each round's per-file resolution reads are answered
    from two round-wide statements; the order (headers first) and the per-file sequence are
    unchanged. The first `skip` files landed in an earlier pass; a round starts only if
    `clock` says it can finish before the pass deadline, so the pass stops between rounds
    (each flushed) and never dies holding unsaved work. With `owed`, each round's paths are
    recorded there (`reconcile.owe_symbols`) before the round writes them. A file whose live
    row a newer commit wrote is kept as it is (`newer_content`): it counts as done and among
    the changed paths, which the risk refresh reads."""
    from server.code.app.index.round_reads import RoundReads, round_size, rounds

    changed_paths: list[str] = []
    changed_symbols: list[dict[str, Any]] = []
    file_stats: list[FileIngestStats] = []
    done = min(max(0, skip), len(entries))
    result.files_planned += len(entries) - done
    size = round_size()
    descends: dict[str, bool] = {}
    kept: list[Any] = []
    for planned in rounds(entries[done:], size):
        if clock is not None and not clock.can_start(len(planned)):
            break
        round_started = time.monotonic()
        newer = await newer_paths(
            repo,
            org,
            ns,
            git_dir,
            sha,
            [e.path for e in planned],
            is_ancestor=gitrepo.is_ancestor,
            descends=descends,
        )
        round_entries = [e for e in planned if e.path not in newer]
        round_kept = [e for e in planned if e.path in newer]
        sources, oversize = await _read_round_sources(gitrepo, git_dir, sha, round_entries)
        if owed is not None:
            from server.code.app.index.reconcile import owe_symbols

            with own_write_reads():  # the symbols before this round, not a lagging replica's
                await owe_symbols(repo, org, ns, owed, [e.path for e in round_entries], sha=sha)
        reads = RoundReads(repo, org, ns)
        rules = denylist if denylist is not None else default_denylist()
        if size > 0:
            await reads.prefetch(sources, denylist)
            await _prefetch_round_models(
                reads,
                org,
                ns,
                # an embed-excluded file is neither described nor embedded
                {p: src for p, src in sources.items() if not rules.embed_excluded(p)},
                embedder=embedder,
                llm=llm if describe else None,
                embed_reuse_from=embed_reuse_from,
            )
        try:
            await _ingest_round_files(
                reads,
                org,
                ns,
                sha,
                round_entries,
                sources,
                oversize=oversize,
                embedder=embedder,
                llm=llm,
                describe=describe,
                embed_reuse_from=embed_reuse_from,
                denylist=denylist,
                result=result,
                ingest_file=ingest_file,
                tombstone_file=tombstone_file,
                changed_paths=changed_paths,
                changed_symbols=changed_symbols,
                file_stats=file_stats,
            )
        finally:
            await reads.flush()  # The round's buffered rows
        # a dropped write fails the commit, which the next pass ingests from this round
        reads.check_landed()
        result.read_hits += reads.hits
        result.read_misses += reads.misses
        done += len(planned)
        kept += round_kept
        _count_kept(result, round_kept)  # once the round lands
        if clock is not None:
            # the time of the files it wrote: a kept file costs no blob read and no write
            clock.observe(len(round_entries), time.monotonic() - round_started)
        if on_round is not None and done < len(entries):
            await on_round(done)  # the round is flushed: a kill now loses nothing
    changed_paths += [e.path for e in kept]  # the risk refresh reads their live rows
    kept_files = [e.path for e in kept if e.status != "D"]
    if kept:
        logger.info(
            "code_ingest: %s commit %s kept %d files (%d deletes) a newer commit wrote",
            ns,
            sha[:12],
            len(kept),
            len(kept) - len(kept_files),
        )
    return CommitFiles(changed_paths, changed_symbols, file_stats, done, kept_files)


def _count_kept(result: CodeIngestResult, kept: list[Any]) -> None:
    """Count a landed round's kept entries in the pass result."""
    deletes = sum(1 for e in kept if e.status == "D")
    result.files_done += len(kept)
    result.kept_newer_files += len(kept) - deletes
    result.kept_newer_deletes += deletes


async def _read_round_sources(
    gitrepo: Any, git_dir: str, sha: str, entries: list[Any]
) -> tuple[dict[str, bytes], dict[str, BlobTooLarge]]:
    """The round's blobs at `sha`, deletes aside, and the files over the size cap."""
    sources: dict[str, bytes] = {}
    oversize: dict[str, BlobTooLarge] = {}
    for entry in entries:
        if entry.status == "D":
            continue
        try:
            src = await gitrepo.show_file(
                git_dir, sha, entry.path, max_bytes=settings.code_ingest_max_file_bytes
            )
        except BlobTooLarge as e:
            oversize[entry.path] = e
            continue
        if src is not None:
            sources[entry.path] = src
    return sources, oversize


async def _kept_symbols(
    repo: Any, org: str, ns: str, git_dir: str, sha: str, paths: list[str], gitrepo: Any
) -> dict[str, list[dict[str, Any]]]:
    """The live symbols of the kept `paths` whose row holds the file as it is at `sha`, by
    path and in source order, listed in the pack as a written file's are: a later commit
    wrote that row without changing the file again. A file it did change has none, and none
    are read when a read fails: the pack counts those files as not listed."""
    if not paths:
        return {}
    try:
        with own_write_reads():  # a heal's rows just written through another replica
            rows = await repo.file_rows_for_paths(org, ns, paths)
            held = (await gitrepo.blob_ids_at(git_dir, [sha], set(rows)))[sha]
            same = [p for p, row in rows.items() if row["blob_sha"] == held.get(p)]
            live = await repo.live_symbols_for_paths(org, ns, same, "treesitter") if same else {}
    except Exception as e:  # noqa: BLE001 — the pack is written all the same, without them
        logger.warning("code_ingest: %s commit %s kept files' symbols unread: %s", ns, sha[:12], e)
        return {}
    return {
        path: [
            {key: s[key] for key in _PACK_SYMBOL_KEYS}
            for s in sorted(symbols, key=lambda s: s["start_line"])[:_PACK_SYMBOLS_PER_FILE]
        ]
        for path, symbols in live.items()
    }


async def _prefetch_round_models(
    reads: Any,
    org: str,
    ns: str,
    sources: dict[str, bytes],
    *,
    embedder: Any,
    llm: Any,
    embed_reuse_from: str,
) -> None:
    """The round's descriptions and embeddings, made together.
    Skipped where a file's embedding text is not the round's to know: a
    namespace that copies vectors from another (embed_reuse_from) or a callee
    outline read from the index at the file's turn."""
    from server.code.app.index.round_models import prefetch_models

    await prefetch_models(
        reads,
        org,
        ns,
        sources,
        llm=llm,
        embedder=embedder,
        embedding_model=embedder.model_name,
        max_chunk_chars=settings.code_chunk_max_chars,
        embed=not embed_reuse_from,
    )


async def _ingest_round_files(
    reads: Any,
    org: str,
    ns: str,
    sha: str,
    round_entries: list[Any],
    sources: dict[str, bytes],
    *,
    oversize: dict[str, BlobTooLarge],
    embedder: Any,
    llm: Any,
    describe: bool,
    embed_reuse_from: str,
    denylist: Any,
    result: CodeIngestResult,
    ingest_file: Any,
    tombstone_file: Any,
    changed_paths: list[str],
    changed_symbols: list[dict[str, Any]],
    file_stats: list[FileIngestStats],
) -> None:
    """One round's files in order (headers first), each through `ingest_file`; a file
    over the byte cap gets its verdict from its size, unread."""
    for entry in round_entries:
        result.files_done += 1
        changed_paths.append(entry.path)
        if entry.status == "D":
            file_stats.append(
                await tombstone_file(
                    reads,
                    org,
                    ns,
                    path=entry.path,
                    embedding_model=embedder.model_name,
                )
            )
            continue
        source = sources.get(entry.path)
        if entry.path in oversize:
            stats = await record_oversize(
                reads,
                org,
                ns,
                path=entry.path,
                too_large=oversize[entry.path],
                commit_sha=sha,
                embedding_model=embedder.model_name,
                denylist=denylist,
            )
        elif source is None:
            continue
        else:
            stats = await ingest_file(
                reads,
                org,
                ns,
                path=entry.path,
                source=source,
                commit_sha=sha,
                embedding_model=embedder.model_name,
                embedder=embedder,
                llm=llm,
                max_chunk_chars=settings.code_chunk_max_chars,
                describe=describe,
                embed_reuse_from=embed_reuse_from,
                denylist=denylist,
                parsed=reads.parsed.get(entry.path),
            )
        # a refused file's tombstones and a declared-only file's edges move risk rows too
        file_stats.append(stats)
        if stats.excluded:
            result.files_excluded += 1
            continue
        if stats.skipped:
            continue
        _count_file(result, stats, changed_symbols)


def _count_file(
    result: CodeIngestResult,
    stats: Any,
    changed_symbols: list[dict[str, Any]],
) -> None:
    result.files_indexed += 1
    if stats.error:
        result.files_errored += 1
    result.chunks_new += stats.chunks_new
    result.chunks_kept += stats.chunks_kept
    result.embedded += stats.embedded
    result.embed_stubs += stats.embed_stubs
    result.symbols_new += stats.symbols_new
    result.edges_new += stats.edges_new
    result.described += stats.described
    # only symbols in files that actually changed matter for the pack
    changed_symbols.extend(stats.symbol_summaries[:_PACK_SYMBOLS_PER_FILE])


async def _refresh_unit_risk(
    repo: Any,
    org: str,
    ns: str,
    model: str,
    sha: str,
    changed_paths: list[str],
    diffs: Sequence[FileIngestStats | DependentsResult],
    result: CodeIngestResult,
) -> None:
    """After a commit's files and their dependents are durable, rewrite the precomputed risk
    rows of the changed files and of the files whose amp or callees the edge `diffs` of the
    commit's files and dependents steps moved. Never fatal to the commit — a unit without a
    fresh row is annotated live."""
    from server.code.app import unit_risk as code_unit_risk

    moves = [m for d in diffs for m in d.caller_moves]
    sources = sorted({s for d in diffs for s in d.call_sources})
    if not (changed_paths or moves or sources):
        return
    try:
        result.unit_risk_rows += await code_unit_risk.refresh_for_commit(
            repo, org, ns, model, changed_paths, moves, sources
        )
    except Exception as e:  # noqa: BLE001 — the live reads serve until the weekly pass
        result.unit_risk_failed += 1
        result.errors.append(f"{sha[:12]} unit_risk: {type(e).__name__}: {e}")
        logger.warning("code_ingest: unit risk refresh for %s failed: %s", sha[:12], e)


async def _brief_after_pack(
    build_brief: Any,
    repo: Any,
    org: str,
    ns: str,
    *,
    git_dir: str,
    pr_number: int,
    title: str,
    merge_sha: str,
    parent_sha: str,
    changed_paths: list[str],
    result: CodeIngestResult,
    clock: Any = None,
) -> None:
    """The review brief rides the pack's trigger and inputs.
    Never fatal to the commit — the pack and the index are durable, and a
    brief the ingest did not write is built on its first read. It is cut at
    `_BRIEF_SECONDS` or at the pass deadline `clock` names, whichever comes first, and
    ClickHouse stops the reads a cut leaves running."""
    if build_brief is None:
        return
    left = _BRIEF_SECONDS if clock is None else min(_BRIEF_SECONDS, clock.seconds_left())
    if left <= 0:
        result.briefs_failed += 1
        logger.warning("code_ingest: review brief for PR %s not started: no time left", pr_number)
        return
    cut = asyncio.timeout(left)
    try:
        with stops_when_cut():
            async with cut:
                await build_brief(
                    repo,
                    org,
                    ns,
                    git_dir=git_dir,
                    pr_number=pr_number,
                    title=title,
                    merge_sha=merge_sha,
                    parent_sha=parent_sha,
                    changed_paths=changed_paths,
                    # the rows of the PR's files are at the merge this step wrote, except
                    # those it kept or did not write, which the brief checks; `git_head`
                    # moves after it
                    rows_at=merge_sha,
                )
        result.briefs_built += 1
    except Exception as e:  # noqa: BLE001 — a missing brief is a miss, built on read
        result.briefs_failed += 1
        why = f"not done in {left:.0f} s" if cut.expired() else e
        logger.warning("code_ingest: review brief for PR %s failed: %s", pr_number, why)


async def _resolve_owed(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    sha: str,
    owed: dict[str, Any],
    fail: bool = False,
    prefixes: tuple[str, ...] = WHOLE_TREE,
    **step: Any,
) -> DependentsResult | None:
    """The commit's dependents step from `owed`, the `dependents.OWED_KEY` record its
    rounds wrote before their writes (and whatever an earlier step left): the delta is
    what the rows say changed since, as the reconcile's `resolve_owed_dependents` takes
    it, so a worker that died after the writes, a commit sliced across passes and a
    failed step all leave the record for the next step or reconcile to run. It is
    cleared once the step has run. Returns the step's result, None when nothing ran. A
    failure is recorded; with `fail` it is raised too."""
    from server.code.app.index.dependents import settle_owed
    from server.code.app.index.shared_definitions import Scope, settled_changes

    async def scope() -> Scope:
        return Scope(step["embedding_model"], prefixes, step["denylist"] or default_denylist())

    result = step["result"]
    recorded = len(result.errors)
    try:
        # The symbols after the writes and the rows the step resolves against, read where
        # the writes landed: a lagging replica's older rows would make the delta empty
        # and the record would be cleared with the step owed. Sibling texts come from
        # `sha` too, the revision the step re-extracts at, not the pass's commit.
        with own_write_reads(), git_text_source(git_dir, sha):
            changes = await settled_changes(
                repo,
                org,
                ns,
                git_dir,
                sha,
                owed,
                gitrepo=step["gitrepo"],
                load_scope=scope,
            )
            deps = await resolve_dependents(
                repo,
                org,
                ns,
                git_dir,
                sha,
                changes,
                set(owed),
                **step,
                reraise=True,
            )
        await settle_owed(repo, org, ns, owed)
    except Exception as e:  # the record stays for the next step
        if len(result.errors) == recorded:  # `resolve_dependents` records its own
            result.errors.append(f"{sha[:12]} dependents: {caller_text(e)}")
            logger.exception("code_ingest: dependents record for %s failed", sha[:12])
        if fail:
            raise
        return None
    return deps


async def resolve_dependents(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    sha: str,
    file_stats: list[Any],
    touched: set[str],
    *,
    embedding_model: str,
    gitrepo: Any,
    ingest_file: Any,
    denylist: Any,
    result: CodeIngestResult,
    stop_after: float | None = None,
    reraise: bool = False,
    at_head: bool = False,
) -> DependentsResult | None:
    """After a commit's touched files (or a reconcile's healed ones): bind declined sites
    whose name just gained its one definition, then re-extract edges for the untouched files
    whose edges or declined sites depend on what this commit added, removed or retired.
    Bounded per commit; failures are recorded, never fatal to the commit (its own files are
    already durable). Paths `stop_after` leaves unread queue with the overflow. Returns the
    dependents' result, None when nothing ran; with `reraise`, a failure is raised once it
    is recorded. With `at_head`, `sha` is the branch head a heal wrote at: no row is past
    it, so no dependent's row is checked for a newer commit (`newer_content`)."""
    if not (settings.code_ingest_dependents_enabled or settings.code_closure_repair_enabled):
        return None
    from server.code.app.index.dependents import CommitDelta, run_for_commit

    delta = CommitDelta.from_stats(file_stats, touched)
    if delta.empty and not (settings.code_ingest_dependents_enabled and delta.binding_paths):
        return None
    try:
        closure, deps = await run_for_commit(
            repo,
            org,
            ns,
            delta=delta,
            commit_sha=sha,
            git_dir=git_dir,
            show_file=gitrepo.show_file,
            is_ancestor=None if at_head else gitrepo.is_ancestor,
            ingest_file=ingest_file,
            embedding_model=embedding_model,
            dependents_enabled=settings.code_ingest_dependents_enabled,
            closure_enabled=settings.code_closure_repair_enabled,
            max_files=settings.code_ingest_dependents_max_files,
            pending_max=settings.code_ingest_dependents_pending_max,
            closure_max_names=settings.code_closure_repair_max_names,
            closure_max_sites=settings.code_closure_repair_max_sites,
            denylist=denylist,
            stop_after=stop_after,
        )
    except Exception as e:
        result.errors.append(f"{sha[:12]} dependents: {type(e).__name__}: {e}")
        logger.exception("code_ingest: dependents for %s failed", sha[:12])
        if reraise:
            raise
        return None
    if closure is not None:
        result.closure_resolved += closure.resolved
        result.closure_ms += closure.ms
    if deps is not None:
        result.dependents_reingested += deps.reingested
        result.dependents_queued += deps.queued
        result.kept_newer_dependents += deps.kept_newer
        result.dependents_ms += deps.ms
        result.edges_new += deps.edges_new
        if deps.errors:
            result.errors.append(f"{sha[:12]} dependents: {deps.errors} path(s) failed")
    if (closure and closure.resolved) or (deps and (deps.candidates or deps.queued)):
        logger.info(
            "code_ingest: %s dependents: %d candidate paths %s, re-extracted %d "
            "(edges +%d/-%d, misses +%d/-%d/~%d), queued %d (pending %d, saved %d) in %d ms; "
            "closure: %d/%d names unique, %d sites bound, %d left declined in %d ms",
            sha[:12],
            deps.candidates if deps else 0,
            deps.by_source if deps else {},
            deps.reingested if deps else 0,
            deps.edges_new if deps else 0,
            deps.edges_tombstoned if deps else 0,
            deps.misses_new if deps else 0,
            deps.misses_tombstoned if deps else 0,
            deps.misses_refreshed if deps else 0,
            deps.queued if deps else 0,
            deps.pending_total if deps else 0,
            deps.scans if deps else 0,
            deps.ms if deps else 0,
            closure.names_unique if closure else 0,
            closure.names if closure else 0,
            closure.resolved if closure else 0,
            closure.left_declined if closure else 0,
            closure.ms if closure else 0,
        )
    return deps
