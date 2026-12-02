"""`at` on `code.test_gate` and `code.tests_for`: the answer as of an older commit.

The index keeps one live version of each file, definition, edge and facet row: the
indexed head's. A test the head holds may have come after the commit a reader asks
about, as the regression test of a later fix does. A read `at` a commit keeps the head's
rows and checks every test file they name against the namespace's mirror, in one
`git cat-file --batch-check` at the commit and at the head. A file the commit does not
hold is left out. One it holds with other content than the head's stays and carries
`changed_since_at`: a test or a call added to it after the commit still links. A
coverage run counts only at a commit `at` contains.

The commit must be one the indexed head contains (`history_bound.contains`) on a mirror
this host holds. Any other is refused, never answered at the head.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from server.code.app.index import gitrepo, history_bound
from server.code.app.index.mirrors import history_dir
from server.code.app.symbol.test_links import Links
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.index.test_gate import is_test_path
from server.core.errors import BackendUnavailableError, ValidationError

# The key a row whose test file differs between the commit and the head carries.
CHANGED = "changed_since_at"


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
    """The test files checked at the commit: the ones it holds (None at the head itself,
    which holds every file its rows name), the ones of those whose content differs at the
    head, and how many it does not hold."""

    present: set[str] | None = None
    changed: set[str] = field(default_factory=set)
    dropped: int = 0

    def holds(self, path: str) -> bool:
        return self.present is None or path in self.present

    def held(self, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        """The rows whose `key` file the commit holds."""
        return [r for r in rows if self.holds(str(r.get(key) or ""))]

    def keep(self, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        """`held`, each row flagged when its file changed since the commit."""
        return [
            {**r, CHANGED: True} if str(r.get(key) or "") in self.changed else r
            for r in self.held(rows, key)
        ]

    def block(self, at: AtCommit) -> dict[str, Any]:
        """The response's `at`."""
        return {"sha": at.sha, "head": at.head, "dropped": self.dropped}


async def resolve(repo: Any, org: str, ns: str, at: str, *, op: str) -> AtCommit | None:
    """The commit `at` names, None for ''. Refused when this host has no mirror of the
    namespace, or the mirror cannot place the commit inside the indexed head."""
    at = at.strip().lower()
    if not at:
        return None
    head = str(await repo.get_state(org, ns, "git_head") or "")
    git_dir, gap = await history_dir(repo_for_namespace(org, ns), op=op, head=head)
    if not git_dir:
        why = gap or "the namespace names no repository"
        raise ValidationError(f"{op}: `at` reads the namespace's git mirror: {why}")
    try:
        sha = await gitrepo.resolve_commit(git_dir, at)
    except ValueError:
        sha = ""
    if not head or not sha or not await history_bound.contains(git_dir, head, sha):
        raise ValidationError(f"{op}: at {at} is not a commit the indexed head contains")
    return AtCommit(sha=sha, head=head, git_dir=git_dir)


async def files_at(at: AtCommit, paths: Iterable[str], *, op: str) -> Seen:
    """Which of `paths` the commit holds and which of those changed since: one batch over
    both revisions, none at the head itself."""
    wanted = {p for p in paths if p}
    if not at.past:
        return Seen()
    if not wanted:
        return Seen(present=set())
    try:
        ids = await gitrepo.blob_ids_at(at.git_dir, (at.sha, at.head), wanted)
    except gitrepo.GitError as e:
        raise BackendUnavailableError(
            f"{op}: the mirror did not read the test files at {at.sha[:12]}", operation=op
        ) from e
    then, now = ids[at.sha], ids[at.head]
    return Seen(
        present=set(then),
        changed={p for p, oid in then.items() if now.get(p) != oid},
        dropped=len(wanted) - len(then),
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
    # the change's paths less the test files the commit does not hold
    paths: list[str]
    seen: Seen


async def gate_inputs(
    at: AtCommit,
    links: Links,
    test_map: list[dict[str, Any]],
    paths: list[str],
    *,
    op: str,
) -> GateAt:
    """`code.test_gate`'s inputs as of the commit: every test file they name checked in
    one batch, and the coverage runs at commits it does not contain left out with the
    coverage rows they alone measured. A node outside a test file stays: a call chain
    passes it."""
    if not at.past:
        return GateAt(links, test_map, paths, Seen())
    measured = links.measured
    seen, runs = await asyncio.gather(
        files_at(at, _test_paths(links, test_map, paths), op=op),
        _runs_at(at, (str(m.get("commit") or "") for m in measured.values())),
    )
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
        paths=[p for p in paths if not is_test_path(p) or seen.holds(p)],
        seen=seen,
    )


def _test_paths(links: Links, test_map: list[dict[str, Any]], paths: list[str]) -> set[str]:
    """Every test file the gate's inputs name."""
    nodes = (str(v.get("path") or "") for v in links.impacted.values())
    return {
        *(p for p in paths if is_test_path(p)),
        *(p for p in nodes if is_test_path(p)),
        *(str(n.get("path") or "") for n in links.neighbors),
        *links.named,
        *(str(c.get("test_path") or "") for c in links.coverage),
        *(str(t.get("test_path") or "") for t in test_map),
    } - {""}
