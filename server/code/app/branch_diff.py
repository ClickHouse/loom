"""code.branch.diff: how two indexed branches of a repository differ.

`namespace` is compared against `against` tip to tip: the files from the two namespaces'
`code_files` rows under the same path prefix, judged by blob; then, for the paths that
differ, the definitions from the two namespaces' tree-sitter `code_symbols` rows, their text
compared through the content hashes of the `code_chunks` rows tagged with them. Each
namespace is one branch's indexed head, so the answer says what the two indexes hold, not
what a merge would do. Both heads are pinned in the answer, and `divergence` gives their
merge-base and ahead/behind counts from the shared git mirror when this process holds it.
`heads_stable` is false when either head, or the head of an overlap row, moved during the
reads, when that side was partway through publishing a commit before or after them, or when
the rows the answer is built from were not the rows the read captured. That leg is the whole
of what each side's definitions were taken from, asked a second time after the diff and
compared read by read: `definition_capture`'s digest of the live `code_chunks` and
`code_symbols` rows, with the commits they name; the `code_symbols` rows `diff_definitions`
paired and compared; and the `definition_fingerprints` it weighed their text by. A publish
that changed a listed definition between those reads moves at least one of the three, and no
one digest standing in for another is trusted. It is also false for definitions that name a
commit the head does not contain (another commit's, either way, whatever version its writer
stamped it with), for a path whose definition rows are all tombstones while its file row is
live (a publish between its chunk tombstones and its file row), and for files the head's
tree does not hold at the manifest's paths.
A file the index declines to hold — a binary, a path outside the configured prefixes — is
not a publish. Where the serving process holds no mirror of the repository, or one that has
not fetched the head, the tree and ancestry legs are left out and the rest stands; a head the
mirror holds whose tree git cannot list within the divergence budget is a read that did not
complete, and `heads_stable` is false.

Both namespaces are authorized before any read (fail closed: one unreadable side refuses
the call). `overlaps` adds the other namespaces of the repository that Loom itself looks up;
an unreadable one is skipped and disclosed, as in every fan-out Loom expands.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.code.api.models_branch import (
    BranchDiffDefinition,
    BranchDiffDivergence,
    BranchDiffOverlap,
    BranchDiffSide,
    CodeBranchDiffInput,
    CodeBranchDiffOutput,
)
from server.code.app.common import (
    index_as_of,
    require_code_intel,
    resolve_code_identity,
)
from server.code.app.spans import code_span, set_code_span_attributes, span_attrs
from server.code.domain.index.branch_diff import (
    DefinitionChange,
    FileDiff,
    Fingerprints,
    Manifest,
    definitions_read_digest,
    diff_definitions,
    diff_files,
    same_blob,
    shared_changes,
)
from server.code.domain.index.state import IndexState
from server.code.store.index import CodeRepo
from server.settings import settings

COMPARES = (
    "the two indexed heads, tip to tip: each namespace's own index at the commit pinned "
    "in `head` and `base`. It is not a merge-base diff and does not say what a merge "
    "would change; `divergence` gives the heads' merge-base and how far each is from it."
)

logger = logging.getLogger("loom.code_index.branch_diff")
_TIER = "treesitter"


async def handle_code_branch_diff(input: CodeBranchDiffInput) -> CodeBranchDiffOutput:
    from server.code.app.search_fanout import authorize
    from server.core.errors import PreconditionFailedError, ValidationError

    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    against = input.against.strip()
    if not against or against == ns:
        raise ValidationError("code.branch.diff: `against` must name another namespace")
    await authorize(org, [ns, against], op="code.branch.diff")
    repo = CodeRepo()
    (head_commit, base_commit), publishing = await _published_heads(repo, org, [ns, against])
    missing = [n for n, c in ((ns, head_commit), (against, base_commit)) if not c]
    if missing:
        raise PreconditionFailedError(
            f"code.branch.diff: {missing} has no indexed head yet; compare once it is indexed"
        )
    with code_span("branch_diff.files", route="branch_diff") as sp:
        head_files, base_files, divergence = await asyncio.gather(
            _manifest(repo, org, ns, input.path_prefix),
            _manifest(repo, org, against, input.path_prefix),
            _divergence(org, ns, against, head_commit, base_commit),
        )
        files = diff_files(head_files, base_files)
        span_attrs(
            sp, added=len(files.added), removed=len(files.removed), changed=len(files.changed)
        )
    paths = files.paths
    read_paths = paths[: settings.code_branch_diff_max_definition_paths]
    model = _chunk_model()
    with code_span("branch_diff.definitions", route="branch_diff") as sp:
        (
            head_capture,
            base_capture,
            head_symbols,
            base_symbols,
            head_fps,
            base_fps,
        ) = await asyncio.gather(
            repo.definition_capture(org, ns, read_paths, model, _TIER),
            repo.definition_capture(org, against, read_paths, model, _TIER),
            repo.live_symbols_for_paths(org, ns, read_paths, _TIER),
            repo.live_symbols_for_paths(org, against, read_paths, _TIER),
            repo.definition_fingerprints(org, ns, read_paths, model),
            repo.definition_fingerprints(org, against, read_paths, model),
        )
        changes, moved = diff_definitions(head_symbols, base_symbols, head_fps, base_fps)
        span_attrs(sp, paths=len(read_paths), definitions=len(changes))
    # the two reads the diff's definitions came from, digested for `_settled` to re-ask
    reads = {
        ns: definitions_read_digest(head_symbols, head_fps),
        against: definitions_read_digest(base_symbols, base_fps),
    }
    overlaps: list[BranchDiffOverlap] = []
    skipped: list[dict[str, str]] = []
    overlaps_stable = True
    if input.overlaps:
        overlaps, skipped, overlaps_stable = await _overlaps(
            repo,
            org,
            ns,
            against,
            changes,
            _Base(base_files, base_symbols, base_fps, input.path_prefix),
            files,
            input.limit,
        )
    stable = (
        not publishing
        and overlaps_stable
        and await _settled(
            repo,
            org,
            {ns: head_commit, against: base_commit},
            input.path_prefix,
            manifests={ns: head_files, against: base_files},
            captures={
                ns: _Captured(head_capture[0], head_capture[1], tuple(read_paths), reads[ns]),
                against: _Captured(
                    base_capture[0], base_capture[1], tuple(read_paths), reads[against]
                ),
            },
        )
    )
    limit = input.limit
    out = CodeBranchDiffOutput(
        compares=COMPARES,
        head=_side(org, ns, head_commit),
        base=_side(org, against, base_commit),
        divergence=divergence,
        heads_stable=stable,
        files_added=files.added[:limit],
        files_removed=files.removed[:limit],
        files_changed=files.changed[:limit],
        files_added_total=len(files.added),
        files_removed_total=len(files.removed),
        files_changed_total=len(files.changed),
        definitions=[_definition(c) for c in changes[:limit]],
        definitions_total=len(changes),
        definitions_moved=moved,
        definitions_complete=len(paths) <= settings.code_branch_diff_max_definition_paths,
        truncated=_truncated(files, len(changes), limit, overlaps),
        overlaps=overlaps,
        overlaps_skipped=skipped,
        as_of=await _as_of(repo, org, ns, head_commit),
        against_as_of=await _as_of(repo, org, against, base_commit),
    )
    set_code_span_attributes(
        route="branch_diff",
        results=len(changes),
        truncated=out.truncated,
        consumer=input.consumer,
    )
    return out


async def _published_heads(
    repo: CodeRepo, org: str, namespaces: list[str]
) -> tuple[tuple[str, ...], bool]:
    """Each namespace's `git_head`, and whether any is partway through publishing a
    commit: an incremental pass writing a commit on top of `git_head` (its slice cursor
    names that base), or a bootstrap between its slices (its index cursor set). The
    writer sets the slice cursor before the commit's first row and clears it only after
    `git_head` moves, so while it names the current head the rows may hold files that
    head does not; a cursor naming another base is one a pass left behind after moving
    `git_head`. Each state write lands past its key's newest row whatever the writer's
    clock (`set_state`), and the read is sequentially consistent, so a worker on a slower
    clock than the last one, or a replica behind the writer's, still shows the cursor. A
    writer of an earlier build sets no cursor for a commit of one round and clears it
    before `git_head` moves, so a missing cursor proves nothing alone: `_settled` reads
    the rows too. One read of the namespaces' state rows."""
    from server.code.app.index.bootstrap import CURSOR_KEY
    from server.code.app.index.pass_stream import SLICE_KEY
    from server.core.ch import own_write_reads

    with own_write_reads():
        states = await repo.all_state_many([(org, n) for n in namespaces])
    sides = [states.get((org, n)) or {} for n in namespaces]

    def value(state: IndexState, key: str) -> str:
        return str((state.get(key) or {}).get("value") or "")

    def busy(state: IndexState) -> bool:
        base, dots, _ = value(state, SLICE_KEY).partition("..")
        return bool(value(state, CURSOR_KEY)) or (bool(dots) and base == value(state, "git_head"))

    return tuple(value(s, "git_head") for s in sides), any(busy(s) for s in sides)


async def _head_tree(org: str, ns: str, head: str, paths: list[str]) -> dict[str, str] | None:
    """Blob ids at `head` of exactly `paths` — the manifest's paths and the deleted ones — from
    the mirror this process holds, None when it holds none, or holds one behind the index that
    has not fetched `head`: a mirror cannot be asked about a commit it does not have, and the
    legs that read rows stand without it, as they do for a process with no mirror at all. A
    head the mirror holds whose listing fails or runs out of the divergence budget raises
    `gitrepo.GitError`, which `_tree_holds` reads as a fence it could not check and never as one
    that agreed. One listing scoped to the directory those paths share, holding one entry per
    path asked."""
    from server.code.app.index import gitrepo, mirrors
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    git_dir = await mirrors.present_dir(cfg)
    if not git_dir:
        return None
    try:
        return await gitrepo.tree_blobs_at(
            git_dir, head, paths, timeout_s=settings.code_branch_diff_divergence_timeout_s
        )
    except gitrepo.GitError:
        if await _head_not_fetched(git_dir, head):
            return None
        raise


async def _head_not_fetched(git_dir: str, head: str) -> bool:
    """Whether the mirror lacks `head` itself — one `cat-file`, and only ever asked after a
    listing failed: a rev it does not hold is not a read that failed. Bounded by the same
    divergence budget the listing had, and False when that cannot be answered either (a
    `cat-file` that stalls included), so the caller keeps the failure it had and answers
    unstable."""
    from server.code.app.index import gitrepo

    try:
        return head in await gitrepo.missing_commits(
            git_dir, [head], timeout_s=settings.code_branch_diff_divergence_timeout_s
        )
    except gitrepo.GitError:
        return False


def _holds_tree(
    manifest: dict[str, tuple[str, str]],
    tree: dict[str, str],
    paths: set[str] | None,
    deleted: dict[str, tuple[str, str]] | None = None,
) -> bool:
    """Whether every live row in scope is a file of `tree`: the tree holds the row's path,
    and the blob it holds there is the row's. One direction only. A tree path with no live
    row is a path the index declines to hold — the denylist, a binary or oversized file, a
    path outside the repository's `path_prefixes`, a submodule, a parse skip — so its
    absence is declared, not evidence, and asking the reverse read a settled partial index
    as a publish in progress. A row whose path the tree does not hold, or whose blob differs,
    is a commit the head does not name yet. A row older than `blob_sha` ('') cannot be told
    from a tree id at all, and is left to the version count and the definition fence,
    unless its path is not in the tree, which is evidence whatever the row holds. `paths`
    limits the comparison (an overlap's wanted set); None is every path of the manifest.

    `deleted` is the other half: the paths whose newest row is a tombstone, with the blob of
    the row each retired. A deleted file has no live row, so the manifest cannot say whose
    deletion it is, and the tree does: a tombstone at a path the tree holds with the blob it
    retired deleted the head's own file, which only a commit the head does not name yet does.
    A path the tree does not hold is a deletion the head names, whenever it was written. A
    tombstone whose blob is not the tree's retired a file the head no longer holds (it was
    rewritten, or the index came to decline it), and one older than `blob_sha` cannot be told
    from a tree id: both are left alone, as a live row of that kind is."""
    for path, (blob, _hash) in manifest.items():
        if paths is not None and path not in paths:
            continue
        held = tree.get(path)
        if held is None:
            return False
        if blob and held != blob:
            return False
    for path, (blob, _hash) in (deleted or {}).items():
        if (paths is None or path in paths) and blob and tree.get(path) == blob:
            return False
    return True


class _Captured(NamedTuple):
    """What a side's definition read was founded on: a digest of the live rows per path (a
    path with no row has none), every commit those rows name, the paths it asked about, and
    a digest of the definitions the diff itself was built from — the `code_symbols` rows it
    paired and the `definition_fingerprints` it weighed their text by (see
    `definitions_read_digest`). All of it is read again after the reads, over the same
    paths: the capture's digest and the diff's own, because a row that moved in between is
    another commit's, and a publish can change what a path lists without moving a row the
    capture digests — a definition retied to another chunk that capture already counted
    leaves it identical. The commits are asked of git against the head, because a row that
    names a commit the head does not contain was another commit's before the read began.
    None of the questions is put to a clock."""

    rows: dict[str, str]
    commits: tuple[str, ...]
    paths: tuple[str, ...]
    definitions: dict[str, str]


async def _commits_outside(org: str, ns: str, head: str, commits: tuple[str, ...]) -> set[str]:
    """The commits a side's definitions name that `head` does not contain, read from the
    mirror this process holds: rows of a commit the head does not name yet, whatever version
    their writer stamped them with. Empty when there is nothing to ask, when the process
    holds no mirror or git cannot read the head (the fence then keeps the evidence it has),
    and empty for a commit the mirror does not hold, which is unverifiable and not evidence."""
    if not commits:
        return set()
    from server.code.app.index import gitrepo, mirrors
    from server.code.domain.index.repos import repo_for_namespace

    git_dir = await mirrors.present_dir(repo_for_namespace(org, ns))
    if not git_dir:
        return set()
    try:
        return await gitrepo.commits_outside(
            git_dir, head, commits, timeout_s=settings.code_branch_diff_divergence_timeout_s
        )
    except gitrepo.GitError as e:
        logger.debug("code.branch.diff: ancestry of %s at %s: %s", ns, head[:12], e)
        return set()


async def _definition_reads(
    repo: CodeRepo, org: str, ns: str, paths: tuple[str, ...], model: str
) -> tuple[dict[str, str], dict[str, str]]:
    """The three reads a side's definitions were built from, asked again: the capture and
    the commits it names, and the digest of the symbol rows and fingerprints the diff
    compared (see `definitions_read_digest`). The three run together, over exactly `paths`,
    so the second read is bounded by the first and cannot reach a row the diff did not."""
    want = sorted(paths)
    (digests, commits), symbols, fingerprints = await asyncio.gather(
        repo.definition_capture(org, ns, want, model, _TIER),
        repo.live_symbols_for_paths(org, ns, want, _TIER),
        repo.definition_fingerprints(org, ns, want, model),
    )
    return digests, definitions_read_digest(symbols, fingerprints)


async def _settled(
    repo: CodeRepo,
    org: str,
    heads: dict[str, str],
    prefix: str,
    *,
    manifests: dict[str, Manifest] | None = None,
    paths: set[str] | None = None,
    captures: dict[str, _Captured] | None = None,
) -> bool:
    """After the reads: every namespace still at the head read before them, none partway
    through publishing, and none holding a row under `prefix` written after its `git_head`
    for another commit. Every writer moves `git_head` only after a commit's rows, whichever
    build it runs, so such a row belongs to a commit the head does not name yet. A live row
    rewritten at the head itself (a heal) is not counted, but a tombstone is: it keeps the
    commit of the row it retires, so it cannot be told from a previous-build commit's
    deletion. A reconcile that tombstones rows after the head therefore reads as unstable
    until the branch's next commit; unstable is a lower bound, never a false stable.

    That count reads one writer's clock against another's, so it is the first exclusion and
    not the fence: a previous build whose clock trails the head's is invisible to it. The
    fence is what the read itself captured. `captures` is what each side's definitions were
    read from — the capture's digest of the live chunk and symbol rows, the symbol rows the
    diff paired, and the fingerprints it weighed their text by — asked again here as the
    same three reads over the same paths (`_definition_reads`), so a publish that landed
    between any of them is not read as a pair that held still, whatever it changed and
    whatever clock its writer stamped it with; and the commits those rows
    name, asked of git against the head, so a row that had already landed before the read
    began — N-1's shape, it writes a round's chunks before its file rows — is another
    commit's too. A retirement is neither: its rows have left the set the digest and the
    commits are read from, so the paths the read took definitions from are asked what the
    store holds for them now — a path whose definition chunks are all tombstones while its
    file row is still live is a publish between its chunk tombstones and its file row, and
    the version count sees it only when its writer's clock is ahead of this one. `manifests`
    is the file manifest the read judged
    the files by, compared with the blobs `head`'s tree holds at exactly those paths: a row
    whose path the tree does not hold, or whose blob differs, is a file of another commit,
    and a tree path with no row is one the index declines to hold (see `_holds_tree`). A
    deleted file has no row to compare, so the paths the diff reports as missing on this side
    (the other manifest holds them, this one lacks them) and whose newest row is a tombstone
    are asked of the same tree: one it still holds as the file the tombstone retired was
    deleted by a commit the head does not name yet, whichever clock stamped the tombstone. A mirror
    this process does not hold leaves the tree leg out, as before, and the capture leg does not
    depend on git; a mirror it holds whose tree git cannot list is a read that failed, and
    answers unstable."""
    after, publishing = await _published_heads(repo, org, list(heads))
    if publishing or after != tuple(heads.values()):
        return False
    unnamed = await asyncio.gather(
        *(repo.rows_after_head(org, n, head, prefix, _chunk_model()) for n, head in heads.items())
    )
    if any(unnamed):
        return False
    if captures:
        model = _chunk_model()
        sides = [(n, held) for n, held in captures.items() if held.paths]
        fresh = await asyncio.gather(
            *(_definition_reads(repo, org, n, held.paths, model) for n, held in sides)
        )
        if any(
            digests != held.rows or definitions != held.definitions
            for (digests, definitions), (_n, held) in zip(fresh, sides, strict=True)
        ):
            return False
        outside = await asyncio.gather(
            *(_commits_outside(org, n, heads[n], held.commits) for n, held in sides)
        )
        if any(outside):
            return False
        if manifests:
            retired = await asyncio.gather(
                *(
                    repo.paths_with_retired_definitions(
                        org, n, [p for p in held.paths if p in manifests[n]], model
                    )
                    for n, held in sides
                    if n in manifests
                )
            )
            if any(retired):
                return False
    if manifests:
        held = await asyncio.gather(
            *(
                _tree_holds(repo, org, n, head, manifests[n], _missing(n, manifests, paths))
                for n, head in heads.items()
                if n in manifests
            )
        )
        return all(held)
    return True


def _missing(ns: str, manifests: dict[str, Manifest], paths: set[str] | None) -> set[str]:
    """The paths a deletion on `ns`'s side could change the answer for: those the diff reports
    as missing there, which the other manifest holds and `ns`'s lacks (for an overlap's
    sibling, the wanted `paths` its manifest lacks). Bounded by the manifests the call
    already holds, not by the tombstones a repository has accumulated."""
    if paths is not None:
        return paths - manifests[ns].keys()
    theirs = {p for n, m in manifests.items() if n != ns for p in m}
    return theirs - manifests[ns].keys()


async def _tree_holds(
    repo: CodeRepo,
    org: str,
    ns: str,
    head: str,
    manifest: Manifest,
    missing: set[str],
) -> bool:
    """Whether the head's tree agrees with the index about the files the read judged by: the
    live rows of `manifest` and the `missing` paths that are deleted (their newest row a
    tombstone), both asked of one listing of the tree (see `_holds_tree`). False when this
    process holds the head and the listing of its tree failed: a read that could not be
    completed is not an index that agrees with its head, and `heads_stable` answers whether the
    reads held still. The leg is left out only where it cannot be asked — no mirror, or one
    that has not fetched `head` — which `_head_tree` decides and the caller can see. The
    tombstones are read for exactly `missing`, in batches, so a path no manifest holds costs
    nothing however many a long history has left."""
    from server.code.app.index import gitrepo

    deleted = (
        await repo.file_manifest(org, ns, paths=sorted(missing), deleted=True) if missing else {}
    )
    try:
        tree = await _head_tree(org, ns, head, sorted({*manifest, *deleted}))
    except gitrepo.GitError as e:
        logger.debug("code.branch.diff: tree of %s at %s: %s", ns, head[:12], e)
        return False
    return tree is None or _holds_tree(manifest, tree, None, deleted)


async def _as_of(repo: CodeRepo, org: str, ns: str, commit: str) -> dict[str, Any]:
    """The namespace's provenance block when it names `commit`, the head the answer
    pinned, and {} otherwise: `index_as_of` serves from a 30 s cache, which can still
    name the commit before that head."""
    block = await index_as_of(repo, org, ns)
    return block if block.get("commit") == commit else {}


def _truncated(
    files: FileDiff, definitions: int, limit: int, overlaps: list[BranchDiffOverlap]
) -> bool:
    return max(
        len(files.added), len(files.removed), len(files.changed), definitions
    ) > limit or any(o.definitions_total > limit for o in overlaps)


async def _divergence(
    org: str, ns: str, against: str, head: str, base: str
) -> BranchDiffDivergence:
    """The two heads' merge-base and how many commits each has that the other lacks, from
    the mirror both namespaces share on this process: two git reads, gathered, each bounded
    by `code_branch_diff_divergence_timeout_s`. It never clones or fetches; anything it
    cannot read answers as unknown with the reason and never fails the call."""
    from server.code.app.index import gitrepo, mirrors
    from server.code.domain.index.repos import repo_for_namespace

    here, there = repo_for_namespace(org, ns), repo_for_namespace(org, against)
    if here is None or there is None or not here.git_dir or here.git_dir != there.git_dir:
        return _unknown("no_shared_mirror: the two namespaces name no common git mirror")
    git_dir = await mirrors.present_dir(here)
    if not git_dir:
        return _unknown("no_git_mirror: this process holds no mirror of the repository")
    timeout_s = settings.code_branch_diff_divergence_timeout_s
    deadline = asyncio.get_running_loop().time() + timeout_s
    try:
        merge_base, (ahead, behind) = await asyncio.gather(
            gitrepo.merge_base(git_dir, head, base, timeout_s=timeout_s),
            gitrepo.ahead_behind(git_dir, head, base, timeout_s=timeout_s),
        )
    except gitrepo.GitError as e:
        logger.debug("code.branch.diff: divergence of %s and %s: %s", ns, against, e)
        left = deadline - asyncio.get_running_loop().time()
        return _unknown(await _why_unknown(git_dir, [head, base], e, left))
    if not merge_base:
        return _unknown("git_failed: no merge-base or count")
    return BranchDiffDivergence(state="known", merge_base=merge_base, ahead=ahead, behind=behind)


async def _why_unknown(git_dir: str, heads: list[str], error: Exception, left_s: float) -> str:
    """The reason a divergence read failed: a timeout, a head the mirror lacks (one
    `cat-file --batch-check`, read only on this path, within the `left_s` seconds left of
    the divergence budget), or git failing otherwise. The reason names no path on the
    host."""
    from server.code.app.index import gitrepo

    if isinstance(error, gitrepo.GitTimedOut) or left_s <= 0:
        return "git_timeout"
    try:
        missing = await gitrepo.missing_commits(git_dir, heads, timeout_s=left_s)
    except gitrepo.GitTimedOut:
        return "git_timeout"
    except gitrepo.GitError:
        missing = []
    if missing:
        return f"head_not_in_mirror: {', '.join(missing)}"
    return "git_failed: no merge-base or count"


def _unknown(reason: str) -> BranchDiffDivergence:
    return BranchDiffDivergence(state="unknown", reason=reason)


def _chunk_model() -> str:
    """The embedding model label the indexer writes chunk rows under, which leads the
    chunk table's key after the namespace."""
    from server.embedding.embedder import get_embedder

    return str(get_embedder().model_name)


def _side(org: str, ns: str, commit: str) -> BranchDiffSide:
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    return BranchDiffSide(namespace=ns, git_branch=cfg.git_branch if cfg else "", git_head=commit)


async def _manifest(
    repo: CodeRepo, org: str, ns: str, prefix: str, paths: list[str] | None = None
) -> Manifest:
    from server.core.errors import ValidationError

    cap = settings.code_branch_diff_max_manifest_files
    rows = await repo.file_manifest(org, ns, prefix=prefix, paths=paths, limit=cap + 1)
    if len(rows) > cap:
        raise ValidationError(
            f"code.branch.diff: {ns} holds more than {cap} files under "
            f"{prefix!r}; name a narrower path_prefix"
        )
    return rows


def _definition(c: DefinitionChange) -> BranchDiffDefinition:
    head, base = c.head or {}, c.base or {}
    return BranchDiffDefinition(
        path=c.path,
        qualified_name=c.qualified_name,
        kind=c.kind,
        change=c.change,
        reasons=list(c.reasons),
        start_line=int(head.get("start_line") or 0),
        end_line=int(head.get("end_line") or 0),
        signature=str(head.get("signature") or ""),
        base_start_line=int(base.get("start_line") or 0),
        base_end_line=int(base.get("end_line") or 0),
        base_signature=str(base.get("signature") or ""),
    )


@dataclass(frozen=True)
class _Base:
    """`against`'s rows on the paths this diff names, which every sibling is compared to,
    and the path prefix they were read under."""

    files: Manifest
    symbols: dict[str, list[dict[str, Any]]]
    fingerprints: Fingerprints
    prefix: str


async def _overlaps(
    repo: CodeRepo,
    org: str,
    ns: str,
    against: str,
    here: list[DefinitionChange],
    base: _Base,
    files: FileDiff,
    limit: int,
) -> tuple[list[BranchDiffOverlap], list[dict[str, str]], bool]:
    """The other readable namespaces of `ns`'s repository that change a definition `ns`
    changes against `against`, and whether every sibling read held still, as `_settled`
    judges the pair. A sibling is compared to `against` on the paths `ns` differs on, so
    the cost follows this diff, not the repository."""
    from server.code.app.search_fanout import readable_subset

    # Readability first: an unreadable sibling takes no slot under the cap and is
    # named only as not readable.
    readable, skipped = await readable_subset(org, _siblings(org, ns, against))
    if len(readable) > settings.code_branch_diff_max_overlap_namespaces:
        skipped.extend(
            {"namespace": n, "reason": "over_cap"}
            for n in readable[settings.code_branch_diff_max_overlap_namespaces :]
        )
        readable = readable[: settings.code_branch_diff_max_overlap_namespaces]
    if not here or not readable:
        return [], skipped, True
    results = await asyncio.gather(
        *(_overlap_with(repo, org, n, here, base, files.paths) for n in readable)
    )
    overlaps: list[BranchDiffOverlap] = []
    stable = True
    for n, found in zip(readable, results, strict=True):
        if found is None:
            skipped.append({"namespace": n, "reason": "not_indexed"})
            continue
        head, shared, held = found
        stable = stable and held
        if shared:
            overlaps.append(_overlap_row(org, n, (head, shared), limit))
    return overlaps, skipped, stable


def _siblings(org: str, ns: str, against: str) -> list[str]:
    """The configured namespaces of `ns`'s repository, other than the two compared."""
    from server.code.domain.index.remote import repo_key
    from server.code.domain.index.repos import configured_repos, repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    if cfg is None:
        return []
    want = repo_key(cfg.repo, cfg.git_remote)
    return sorted(
        c.namespace
        for c in configured_repos()
        if c.org == org
        and c.namespace not in (ns, against)
        and repo_key(c.repo, c.git_remote) == want
    )


async def _overlap_with(
    repo: CodeRepo,
    org: str,
    sibling: str,
    here: list[DefinitionChange],
    base: _Base,
    paths: list[str],
) -> tuple[str, list[tuple[DefinitionChange, DefinitionChange]], bool] | None:
    """(the sibling's head, the definitions it shares with `here`, whether its rows held
    still at that head through the read), None without an index. The sibling is fenced
    as the pair is: its state before the reads, `_settled` after them."""
    (head,), publishing = await _published_heads(repo, org, [sibling])
    if not head:
        return None
    wanted = paths[: settings.code_branch_diff_max_definition_paths]
    theirs = await _manifest(repo, org, sibling, "", wanted)
    differing = [
        p
        for p in wanted
        if (p in theirs) != (p in base.files)
        or (p in theirs and not same_blob(theirs[p], base.files[p]))
    ]
    capture, symbols, fps = await asyncio.gather(
        repo.definition_capture(org, sibling, differing, _chunk_model(), _TIER),
        repo.live_symbols_for_paths(org, sibling, differing, _TIER),
        repo.definition_fingerprints(org, sibling, differing, _chunk_model()),
    )
    there, _moved = diff_definitions(
        symbols, {p: base.symbols.get(p, []) for p in differing}, fps, base.fingerprints
    )
    held = not publishing and await _settled(
        repo,
        org,
        {sibling: head},
        base.prefix,
        manifests={sibling: theirs},
        paths=set(wanted),
        captures={
            sibling: _Captured(
                capture[0], capture[1], tuple(differing), definitions_read_digest(symbols, fps)
            )
        },
    )
    return head, shared_changes(here, there), held


def _overlap_row(
    org: str,
    ns: str,
    found: tuple[str, list[tuple[DefinitionChange, DefinitionChange]]],
    limit: int,
) -> BranchDiffOverlap:
    head, shared = found
    side = _side(org, ns, head)
    return BranchDiffOverlap(
        namespace=ns,
        git_branch=side.git_branch,
        git_head=head,
        definitions=[
            {
                "path": here.path,
                "qualified_name": here.qualified_name,
                "kind": here.kind,
                "change": here.change,
                "change_there": there.change,
            }
            for here, there in shared[:limit]
        ],
        definitions_total=len(shared),
    )
