"""code.branch.diff: how two indexed branches of a repository differ.

`namespace` is compared against `against` tip to tip: the files from the two namespaces'
`code_files` rows under the same path prefix, judged by blob; then, for the paths that
differ, the definitions from the two namespaces' tree-sitter `code_symbols` rows, their text
compared through the content hashes of the `code_chunks` rows tagged with them. Each
namespace is one branch's indexed head, so the answer says what the two indexes hold, not
what a merge would do: it does not walk history and states no merge-base divergence. Both
heads are pinned in the answer.

Both namespaces are authorized before any read (fail closed: one unreadable side refuses
the call). `overlaps` adds the other namespaces of the repository that Loom itself looks up;
an unreadable one is skipped and disclosed, as in every fan-out Loom expands.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from server.code.api.models_branch import (
    BranchDiffDefinition,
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
    diff_definitions,
    diff_files,
    same_blob,
    shared_changes,
)
from server.code.store.index import CodeRepo

# Rows one side's manifest may hold before the call asks for a narrower `path_prefix`
# (the largest indexed repository holds about 40 thousand files).
MAX_MANIFEST_FILES = 200_000
# Differing paths whose definitions are read; the rest are counted and disclosed.
MAX_DEFINITION_PATHS = 2_000
# Namespaces the overlap read compares.
MAX_OVERLAP_NAMESPACES = 16
COMPARES = (
    "the two indexed heads, tip to tip: each namespace's own index at the commit pinned "
    "in `head` and `base`. It is not a merge-base diff and does not say what a merge "
    "would change."
)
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
    head_commit, base_commit = await asyncio.gather(
        repo.get_state(org, ns, "git_head"), repo.get_state(org, against, "git_head")
    )
    missing = [n for n, c in ((ns, head_commit), (against, base_commit)) if not c]
    if missing:
        raise PreconditionFailedError(
            f"code.branch.diff: {missing} has no indexed head yet; compare once it is indexed"
        )
    with code_span("branch_diff.files", route="branch_diff") as sp:
        head_files, base_files = await asyncio.gather(
            _manifest(repo, org, ns, input.path_prefix),
            _manifest(repo, org, against, input.path_prefix),
        )
        files = diff_files(head_files, base_files)
        span_attrs(
            sp, added=len(files.added), removed=len(files.removed), changed=len(files.changed)
        )
    paths = files.paths
    read_paths = paths[:MAX_DEFINITION_PATHS]
    with code_span("branch_diff.definitions", route="branch_diff") as sp:
        head_symbols, base_symbols, head_fps, base_fps = await asyncio.gather(
            repo.live_symbols_for_paths(org, ns, read_paths, _TIER),
            repo.live_symbols_for_paths(org, against, read_paths, _TIER),
            repo.definition_fingerprints(org, ns, read_paths),
            repo.definition_fingerprints(org, against, read_paths),
        )
        changes, moved = diff_definitions(head_symbols, base_symbols, head_fps, base_fps)
        span_attrs(sp, paths=len(read_paths), definitions=len(changes))
    overlaps: list[BranchDiffOverlap] = []
    skipped: list[dict[str, str]] = []
    if input.overlaps:
        overlaps, skipped = await _overlaps(
            repo,
            org,
            ns,
            against,
            changes,
            _Base(base_files, base_symbols, base_fps),
            files,
            input.limit,
        )
    heads_after = await asyncio.gather(
        repo.get_state(org, ns, "git_head"), repo.get_state(org, against, "git_head")
    )
    stable = tuple(heads_after) == (head_commit, base_commit)
    limit = input.limit
    out = CodeBranchDiffOutput(
        compares=COMPARES,
        head=_side(org, ns, head_commit),
        base=_side(org, against, base_commit),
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
        definitions_complete=len(paths) <= MAX_DEFINITION_PATHS,
        truncated=_truncated(files, len(changes), limit, overlaps),
        overlaps=overlaps,
        overlaps_skipped=skipped,
        as_of=await index_as_of(repo, org, ns),
        against_as_of=await index_as_of(repo, org, against),
    )
    set_code_span_attributes(
        route="branch_diff",
        results=len(changes),
        truncated=out.truncated,
        consumer=input.consumer,
    )
    return out


def _truncated(
    files: FileDiff, definitions: int, limit: int, overlaps: list[BranchDiffOverlap]
) -> bool:
    return max(
        len(files.added), len(files.removed), len(files.changed), definitions
    ) > limit or any(o.definitions_total > limit for o in overlaps)


def _side(org: str, ns: str, commit: str) -> BranchDiffSide:
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    return BranchDiffSide(namespace=ns, git_branch=cfg.git_branch if cfg else "", git_head=commit)


async def _manifest(
    repo: CodeRepo, org: str, ns: str, prefix: str, paths: list[str] | None = None
) -> Manifest:
    from server.core.errors import ValidationError

    rows = await repo.file_manifest(
        org, ns, prefix=prefix, paths=paths, limit=MAX_MANIFEST_FILES + 1
    )
    if len(rows) > MAX_MANIFEST_FILES:
        raise ValidationError(
            f"code.branch.diff: {ns} holds more than {MAX_MANIFEST_FILES} files under "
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
    """`against`'s rows on the paths this diff names, which every sibling is compared to."""

    files: Manifest
    symbols: dict[str, list[dict[str, Any]]]
    fingerprints: Fingerprints


async def _overlaps(
    repo: CodeRepo,
    org: str,
    ns: str,
    against: str,
    here: list[DefinitionChange],
    base: _Base,
    files: FileDiff,
    limit: int,
) -> tuple[list[BranchDiffOverlap], list[dict[str, str]]]:
    """The other readable namespaces of `ns`'s repository that change a definition `ns`
    changes against `against`. A sibling is compared to `against` on the paths `ns`
    differs on, so the cost follows this diff, not the repository."""
    from server.code.app.search_fanout import readable_subset

    # Readability first: an unreadable sibling takes no slot under the cap and is
    # named only as not readable.
    readable, skipped = await readable_subset(org, _siblings(org, ns, against))
    if len(readable) > MAX_OVERLAP_NAMESPACES:
        skipped.extend(
            {"namespace": n, "reason": "over_cap"} for n in readable[MAX_OVERLAP_NAMESPACES:]
        )
        readable = readable[:MAX_OVERLAP_NAMESPACES]
    if not here or not readable:
        return [], skipped
    results = await asyncio.gather(
        *(_overlap_with(repo, org, n, here, base, files.paths) for n in readable)
    )
    overlaps: list[BranchDiffOverlap] = []
    for n, found in zip(readable, results, strict=True):
        if found is None:
            skipped.append({"namespace": n, "reason": "not_indexed"})
        elif found[1]:
            overlaps.append(_overlap_row(org, n, found, limit))
    return overlaps, skipped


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
) -> tuple[str, list[tuple[DefinitionChange, DefinitionChange]]] | None:
    """(the sibling's head, the definitions it shares with `here`), None without an index."""
    head = await repo.get_state(org, sibling, "git_head")
    if not head:
        return None
    wanted = paths[:MAX_DEFINITION_PATHS]
    theirs = await _manifest(repo, org, sibling, "", wanted)
    differing = [
        p
        for p in wanted
        if (p in theirs) != (p in base.files)
        or (p in theirs and not same_blob(theirs[p], base.files[p]))
    ]
    symbols, fps = await asyncio.gather(
        repo.live_symbols_for_paths(org, sibling, differing, _TIER),
        repo.definition_fingerprints(org, sibling, differing),
    )
    there, _moved = diff_definitions(
        symbols, {p: base.symbols.get(p, []) for p in differing}, fps, base.fingerprints
    )
    return head, shared_changes(here, there)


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
