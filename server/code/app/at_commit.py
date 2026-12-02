"""`at` on `code.test_gate` and `code.tests_for`: the answer as of an older commit.

The index keeps one live version of each file, definition, edge and facet row: the
indexed head's. A test the head holds may have come after the commit a reader asks
about, as the regression test of a later fix does. A read `at` a commit keeps the head's
rows and checks every test file they name against the namespace's mirror, in one
`git cat-file --batch-check` at the commit and at the head. A file the commit does not
hold is left out. One it holds with other content than the head's stays and carries
`changed_since_at`: a test or a call added to it after the commit still links. A
coverage run counts only at a commit `at` contains.

The change a caller sends to `code.test_gate` is the caller's own and is read as sent,
its hunks against the head's definitions: its test files are never left out, and its
source files are compared in the same batch, so a touched definition in one that differs
at the head carries the flag too.

The commit must be one the indexed head contains, on the namespace's mirror (the
deployment's default mirror for a namespace no entry indexes, as the other commit reads
do). One the mirror places outside the head is refused with a validation error. A mirror
still cloning, retrying a failed clone or not yet holding the indexed head answers
`BackendUnavailableError`, a retry. Neither is answered at the head.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from server.code.app.blame import history_git_dir
from server.code.app.index import commit_coverage, gitrepo, history_bound, mirrors
from server.code.app.symbol.test_links import Links
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.index.test_gate import is_test_path
from server.core.errors import BackendUnavailableError, ValidationError

# The key a row whose file differs between the commit and the head carries.
CHANGED = "changed_since_at"
# The wait a refusal for a mirror that is still catching up asks for: a clone is retried
# each minute, and a missing head is fetched in the background of the refused read.
_RETRY_S = 30


@dataclass(frozen=True)
class AtCommit:
    sha: str  # the commit answered as of, in full
    head: str  # the indexed head the rows were read at
    git_dir: str

    @property
    def past(self) -> bool:
        """Whether the commit is older than the head, so the head's rows need checking."""
        return self.sha != self.head


@dataclass
class Seen:
    """The files checked at the commit: the ones it holds (None at the head itself, which
    holds every file its rows name), the ones whose content differs at the head, and how
    many of the checked ones it does not hold."""

    present: set[str] | None = None
    changed: set[str] = field(default_factory=set)
    dropped: int = 0

    def holds(self, path: str) -> bool:
        return self.present is None or path in self.present

    def held(self, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        """The rows whose `key` file the commit holds."""
        return [r for r in rows if self.holds(str(r.get(key) or ""))]

    def flag(self, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        """The rows, each flagged when its `key` file differs at the head."""
        return [{**r, CHANGED: True} if str(r.get(key) or "") in self.changed else r for r in rows]

    def keep(self, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        """`held`, then `flag`."""
        return self.flag(self.held(rows, key), key)

    def block(self, at: AtCommit) -> dict[str, Any]:
        """The response's `at`."""
        return {"sha": at.sha, "head": at.head, "dropped": self.dropped}


def _catching_up(op: str, why: str) -> BackendUnavailableError:
    return BackendUnavailableError(
        f"{op}: `at` reads the namespace's git mirror: {why}", operation=op, retry_after_s=_RETRY_S
    )


async def _holds(git_dir: str, sha: str) -> bool:
    try:
        return await gitrepo.has_commit(git_dir, sha)
    except gitrepo.GitError:
        return False


async def resolve(repo: Any, org: str, ns: str, at: str, *, op: str) -> AtCommit | None:
    """The commit `at` names, None for ''. A 422 when the namespace has no mirror or no
    indexed head, or the mirror places the commit outside the head; a 503 while the mirror
    clones, retries a clone or lacks the head (`commit_coverage.covered` answers the
    ancestry, the question `history_bound.contains` asks, with its unknown kept)."""
    at = at.lower()
    if not at:
        return None
    head = str(await repo.get_state(org, ns, "git_head") or "")
    cfg = repo_for_namespace(org, ns)
    git_dir, gap = await history_git_dir(cfg, op, head=head)
    if not git_dir:
        if gap and mirrors.clones_here(cfg):
            raise _catching_up(op, gap)
        why = gap or "the namespace names no repository"
        raise ValidationError(f"{op}: `at` reads the namespace's git mirror: {why}")
    if not head:
        raise ValidationError(f"{op}: at {at}: the namespace has no indexed head")
    try:
        sha = await gitrepo.resolve_commit(git_dir, at)
    except ValueError:
        sha = ""
    placed = await commit_coverage.covered(git_dir, sha, head) if sha else False
    if placed:
        return AtCommit(sha=sha, head=head, git_dir=git_dir)
    if placed is None or not await _holds(git_dir, head):
        raise _catching_up(op, f"it does not hold the indexed head {head[:12]} yet")
    raise ValidationError(f"{op}: at {at} is not a commit the indexed head contains")


async def files_at(
    at: AtCommit, paths: Iterable[str], *, op: str, also: Iterable[str] = ()
) -> Seen:
    """Which of `paths` the commit holds, and which of those and of `also` differ between
    the commit and the head: one batch over both revisions, none at the head itself.
    `also` is compared only: none of it is left out or counted as dropped."""
    if not at.past:
        return Seen()
    wanted = {p for p in paths if p}
    compared = wanted | {p for p in also if p}
    if not compared:
        return Seen(present=set())
    try:
        ids = await gitrepo.blob_ids_at(at.git_dir, (at.sha, at.head), compared)
    except gitrepo.GitError as e:
        raise BackendUnavailableError(
            f"{op}: the mirror did not read the files at {at.sha[:12]}", operation=op
        ) from e
    then, now = ids[at.sha], ids[at.head]
    present = {p for p in wanted if p in then}
    return Seen(
        present=present,
        changed={p for p in present | (compared - wanted) if then.get(p) != now.get(p)},
        dropped=len(wanted) - len(present),
    )


async def _runs_at(at: AtCommit, commits: Iterable[str]) -> set[str]:
    """The coverage-run commits among `commits` that `at` contains: one ancestry question
    per distinct commit, remembered per pair (`commit_coverage.covered`)."""
    wanted = list(dict.fromkeys(c for c in commits if c))
    held = await asyncio.gather(*(history_bound.contains(at.git_dir, at.sha, c) for c in wanted))
    return {c for c, ok in zip(wanted, held, strict=True) if ok}


@dataclass
class GateAt:
    links: Links
    test_map: list[dict[str, Any]]
    seen: Seen


async def gate_inputs(
    at: AtCommit,
    links: Links,
    test_map: list[dict[str, Any]],
    paths: list[str],
    *,
    op: str,
) -> GateAt:
    """`code.test_gate`'s inputs as of the commit: every test file the index rows name
    checked in one batch with the change's source files `paths`, and the coverage runs at
    commits the commit does not contain left out with the coverage rows they alone
    measured. The change's own test files stay as sent. A node outside a test file stays:
    a call chain passes it."""
    if not at.past:
        return GateAt(links, test_map, Seen())
    sent = {p for p in paths if is_test_path(p)}
    measured = links.measured
    seen, runs = await asyncio.gather(
        files_at(
            at,
            _test_paths(links, test_map) - sent,
            op=op,
            also=(p for p in paths if p not in sent),
        ),
        _runs_at(at, (str(m.get("commit") or "") for m in measured.values())),
    )
    seen.present = (seen.present or set()) | sent
    kept = {sid: m for sid, m in measured.items() if str(m.get("commit") or "") in runs}
    executed = {sid for sid, m in kept.items() if m.get("executed")}
    coverage = [
        {**c, "roots": roots}
        for c in seen.held(links.coverage, "test_path")
        if (roots := [r for r in c.get("roots") or () if r in executed])
    ]
    return GateAt(
        links=replace(
            links,
            impacted={
                sid: v
                for sid, v in links.impacted.items()
                if not is_test_path(p := str(v.get("path") or "")) or seen.holds(p)
            },
            neighbors=seen.held(links.neighbors, "path"),
            measured=kept,
            coverage=coverage,
            named={tp: src for tp, src in links.named.items() if seen.holds(tp)},
        ),
        test_map=seen.held(test_map, "test_path"),
        seen=seen,
    )


def _test_paths(links: Links, test_map: list[dict[str, Any]]) -> set[str]:
    """Every test file the index rows of the gate name."""
    nodes = (str(v.get("path") or "") for v in links.impacted.values())
    return {
        *(p for p in nodes if is_test_path(p)),
        *(str(n.get("path") or "") for n in links.neighbors),
        *links.named,
        *(str(c.get("test_path") or "") for c in links.coverage),
        *(str(t.get("test_path") or "") for t in test_map),
    } - {""}
