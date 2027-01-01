"""A Go upload is a batch per module the producer built, so before a batch moves
`scip_commit_go` the apply worker marks stale the Go files that read stale against it,
hold compiler rows and are not in the batch: a module the producer skipped keeps reading
stale until its own delta applies."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import entry_lock, scip_delta
from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol
from server.code.domain.index.compiler_tiers import (
    moved_by,
    moved_detail,
    owns_path,
    watermark_key_for,
)
from server.code.store.index import base as store_base
from server.code.workers import scip_apply
from server.core.ch import LateSendError, sequential_reads_active
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.core.lease_writes import FenceUnavailableError
from server.core.leases import LeaseUnavailable

pytestmark = pytest.mark.revision_marks

C = "c" * 40
FOUND_AT = datetime(2026, 1, 1)  # the stamp of the watermark a pass finds
_TEN_MINUTES = 600 * 10**9
_WRITTEN = ["a/x.go", "a/new.go", "b/y.go", "b/gone.go", "b/bad.go", "web/app.ts"]


class _Uploads:
    """`CodeRepo` for the apply worker: complete pending batches of `producer`, one
    namespace. A read sees the marks and the watermark this pass wrote only with
    sequential consistency, as a replica that has not caught up would answer it."""

    def __init__(
        self,
        batches: list[ScipDelta],
        producer: str = "go",
        *,
        rows: set[str],
        written: list[str] = _WRITTEN,
    ) -> None:
        self.payloads = {f"b{i}": d.model_dump_json() for i, d in enumerate(batches)}
        self.commits = {f"b{i}": d.commit for i, d in enumerate(batches)}
        self.producer = producer
        self.written = written  # the fast tier's rows newer than the watermark
        self.manifests: list[str] = []  # its `go.mod` rows newer than the watermark
        self.modules: list[str] = []  # every live `go.mod`
        self.workspaces: list[str] = []  # every live `go.work`
        self.layout_reads: list[str] = []  # the name each read of the layout asked for
        self.written_before = written  # the same, against the watermark the pass found
        self.rows = rows  # the paths holding compiler rows
        self.replicated: dict[str, str] = {}  # marks every read sees
        self.marks: dict[str, str] = {}
        self.writes: list[tuple[str, Any]] = []
        self.stamps: list[datetime | None] = []  # each watermark's `updated_at`
        self.statuses: list[str] = []
        self.late: list[str] = []  # rows that landed after the first read
        self.pages: list[tuple[str, datetime | None]] = []  # each read's `after`, `since`
        self.mark_reads: list[list[str] | None] = []  # the paths each marks read asked for
        self.rowed_reads: list[tuple[list[str], bool]] = []  # paths asked, in a fence
        self.producers: list[str] = []  # each batch's, when they differ
        self.fences: list[list[tuple[str, str]]] = []  # each file-rows fence taken
        self.fenced = False  # one is held now
        self.refusals: list[Exception | None] = []  # the next takes fail with these, in turn
        self.calls: list[tuple[str, bool]] = []  # each call, and whether a fence was held
        # the commit and blob of the fast tier's row of a file, where a test names one
        self.revisions: dict[str, tuple[str, str]] = {}
        # the batch each tier's `applying_key` names, written apart from the watermarks,
        # and the commit beside it
        self.applying: dict[str, str] = {}
        self.applying_at: dict[str, str] = {}
        self.named_at: dict[str, int] = {}  # the version of each key's row
        # the versions the key rows take, ten minutes apart, as the rows of `rows_at` do
        self.clock = 10**18
        self.uploaded: dict[str, datetime] = {}  # a batch's `created_at`, where a test sets one
        self.marks_at: dict[str, int] = {}  # the version of a path's newest mark row
        self.rows_at: dict[str, int] = {}  # the version of a file's newest compiler row
        # the commits of the newest version of each compiler row of a file, by its path
        self.row_commits: dict[str, set[str]] = {}
        self.gone: set[str] = set()  # the batches whose record expired

    @asynccontextmanager
    async def fence(
        self, namespaces: list[tuple[str, str]], **kw: object
    ) -> AsyncIterator[Callable[[bool], None]]:
        if self.refusals and (refusal := self.refusals.pop(0)) is not None:
            raise refusal
        self.fences.append(namespaces)
        self.fenced = True
        try:
            yield lambda _: None
        finally:
            self.fenced = False

    async def pending_scip_batches(self, **kw: object) -> list[dict[str, object]]:
        row = {"org": "o", "namespace": "n", "commit_sha": C, "base_sha": "", "total_parts": 1}
        producers = self.producers or [self.producer] * len(self.payloads)
        return [
            {**row, "batch_id": b, "commit_sha": self.commits[b], "producer": producer}
            | {"created_at": self.uploaded.get(b)}
            for b, producer in zip(self.payloads, producers, strict=True)
        ]

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> dict[str, object] | None:
        """The batch's last recorded status; pending until a pass records one."""
        if batch_id in self.gone:
            return None
        recorded = [s.split()[1] for s in self.statuses if s.split()[0] == batch_id]
        status = (recorded or ["pending"])[-1]
        producers = self.producers or [self.producer] * len(self.payloads)
        producer = dict(zip(self.payloads, producers, strict=True)).get(batch_id, self.producer)
        commit = self.commits.get(batch_id, C)
        return {
            "batch_id": batch_id,
            "status": status,
            "total_parts": 1,
            "producer": producer,
            "commit_sha": commit,
        }

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.applying.get(key, "")

    async def scip_parts_received(self, org: str, ns: str, batch_id: str, total: int) -> int:
        return 1 if batch_id in self.payloads else 0  # each batch is one part

    async def scip_parts(
        self, org: str, ns: str, batch_id: str, total: int
    ) -> list[dict[str, object]]:
        payload = self.payloads[batch_id]
        digest = hashlib.sha256(payload.encode()).hexdigest()
        return [{"seq": 0, "payload": payload, "payload_hash": digest}]

    async def scip_part_hashes(
        self, batches: list[tuple[str, str, str]]
    ) -> list[dict[str, object]]:
        return await self.scip_parts(*batches[0], 1)

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: object) -> None:
        self.calls.append((f"batch {kw['status']}", self.fenced))
        self.statuses.append(f"{batch_id} {kw['status']}")

    async def paths_written_after(
        self,
        org: str,
        ns: str,
        key: str,
        tier: str,
        *,
        limit: int,
        after: str = "",
        since: datetime | None = None,
        until: datetime | None = None,
        other_than: str = "",
        held_to: datetime | None = None,
    ) -> list[str]:
        """`late` holds the rows stamped at `since` or later, `written` the rows before.
        Another tier's batch reads only the rows to tie to its commit (`mark_uncovered`)."""
        if key != "scip_commit_go":
            assert other_than == C
            self.calls.append((f"read {key}", self.fenced))
            return sorted(p for p in self.written if owns_path(tier, p) and p > after)
        assert (key, tier) == ("scip_commit_go", "go")
        assert not other_than  # a Go batch reads its rows once for both marks
        self.calls.append(("read", self.fenced))
        self.pages.append((after, since))
        written = self.written if sequential_reads_active() else self.written_before
        if since is not None:
            written = self.late if self.fenced else []
        return sorted(p for p in written if owns_path(tier, p) and p > after)[:limit]

    async def module_files_written_after(
        self,
        org: str,
        ns: str,
        key: str,
        names: tuple[str, ...],
        *,
        limit: int,
        after: str = "",
        since: datetime | None = None,
        held_to: datetime | None = None,
    ) -> list[str]:
        """`manifests`, the module files' rows newer than the watermark, none of them late."""
        assert (key, names) == ("scip_commit_go", ("go.mod", "go.work"))
        written = self.manifests if since is None else []
        return sorted(p for p in written if p > after)[:limit]

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any] | None:
        """The watermark the pass found, stamped before every row of `written`, or the
        batch an `applying_key` names, with its commit."""
        if key.endswith("_applying"):
            if (named := self.applying.get(key)) is None:
                return None
            return {"value": named, "detail": self.applying_at[key], "version": self.named_at[key]}
        return {"value": C, "detail": "", "updated_at": FOUND_AT, "version": 1}

    async def scip_paths_written_since(
        self,
        org: str,
        ns: str,
        version: int,
        tier: str,
        *,
        limit: int,
        after: str = "",
    ) -> list[str]:
        rows = (p for p in self.rows if owns_path(tier, p) and p > after)
        return sorted(p for p in rows if self.rows_at.get(p, 0) >= version)[:limit]

    async def scip_marks_written_since(
        self, org: str, ns: str, tier: str, version: int, *, limit: int, after: str = ""
    ) -> list[str]:
        marked = (p for p, at in self.marks_at.items() if at >= version and p > after)
        return sorted(marked)[:limit]

    async def file_revisions(
        self, org: str, ns: str, paths: list[str], *, held_to: datetime | None = None
    ) -> dict[str, tuple[str, str]]:
        """With `held_to`, only the rows no newer than that stamp (not `written`)."""
        held = [p for p in paths if held_to is None or p not in self.written]
        return {p: self.revisions[p] for p in held if p in self.revisions}

    async def scip_revision_marks(self, org: str, ns: str, tier: str) -> dict[str, str]:
        prefix = f"scip_stale:{tier}:"
        return {
            k.removeprefix(prefix): v.removeprefix("revision:")
            for k, v in self.marks.items()
            if k.startswith(prefix) and v.startswith("revision:")
        }

    async def scip_row_commits(self, org: str, ns: str, paths: list[str]) -> dict[str, set[str]]:
        return {p: self.row_commits[p] for p in paths if p in self.row_commits}

    async def scip_rowed_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        self.rowed_reads.append((list(paths), self.fenced))
        return set(paths) & self.rows

    async def live_scip_rowed_paths(self, org: str, ns: str) -> set[str]:
        return set(self.rows)

    async def live_paths_named(self, org: str, ns: str, name: str, limit: int = 4000) -> list[str]:
        assert name in ("go.mod", "go.work")
        self.layout_reads.append(name)
        return sorted(self.modules if name == "go.mod" else self.workspaces)[:limit]

    async def scip_stale_marks(
        self, org: str, ns: str, tier: str, *, paths: list[str] | None = None
    ) -> set[str]:
        self.mark_reads.append(paths)
        marks = self.marks if sequential_reads_active() else self.replicated
        prefix = f"scip_stale:{tier}:"
        marked = {k.removeprefix(prefix) for k, v in marks.items() if v and k.startswith(prefix)}
        return marked if paths is None else marked & set(paths)

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        marks = self.marks if sequential_reads_active() else self.replicated
        return {k: marks[k] for k in keys if k in marks}

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.calls.append(("marks", self.fenced))
        self.writes.append(("marks", rows))
        self.marks.update(rows)

    async def set_state(
        self,
        org: str,
        ns: str,
        key: str,
        value: str,
        detail: str = "",
        *,
        updated_at: datetime | None = None,
        past: int | None = None,
    ) -> None:
        if key.endswith("_applying"):
            self.applying[key], self.applying_at[key] = value, detail
            self.clock += _TEN_MINUTES
            self.named_at[key] = self.clock
            return
        self.calls.append((key, self.fenced))
        self.writes.append((key, value))
        self.stamps.append(updated_at)
        self.written = []  # no row is newer than the watermark just written


def _commit_named(repo: _Uploads, tier: str) -> str:
    """The commit the tier's `applying_key` holds beside the batch it names."""
    return str(json.loads(repo.applying_at[f"scip_commit_{tier}_applying"])["commit"])


async def _run(monkeypatch: pytest.MonkeyPatch, repo: _Uploads) -> scip_apply.CodeScipApplyResult:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(store_base, "file_rows_fence", repo.fence)
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    return result


# a symbol a document holds: a document with none writes the record of an empty build
_SYM = ScipSymbol(qualified_name="b.y", line_start=1, line_end=2)


def _module_b(**kw: Any) -> ScipDelta:
    return ScipDelta(
        delta_version=2, commit=C, files=[ScipFile(path="b/y.go", symbols=[_SYM])], **kw
    )


@pytest.mark.asyncio
async def test_a_go_batch_marks_the_changed_files_with_rows_it_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b`'s batch holds `b/y.go`, deletes `b/gone.go` and skipped `b/bad.go`'s document;
    `a/new.go` has no compiler rows, `web/app.ts` is another tier's, and `a/x.go` is the
    one file left to mark, before the watermark moves. The deletion is recorded as the
    build's, its rows retired or not."""
    delta = _module_b(deleted_files=["b/gone.go"], skipped_files=["b/bad.go"])
    repo = _Uploads([delta], rows={"a/x.go", "b/y.go", "b/gone.go", "b/bad.go", "web/app.ts"})
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [
        # the apply's own mark, and its record of the deletion
        ("marks", {"scip_stale:go:b/bad.go": C, "scip_dropped:go:b/gone.go": C}),
        ("marks", {"scip_stale:go:a/x.go": C}),
        ("scip_commit_go", C),
    ]
    assert repo.statuses == ["b0 applied"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manifest", "marked"),
    [("a/go.mod", {"a/x.go"}), ("go.work", {"a/x.go", "a/sub/z.go"})],
    ids=["module", "workspace"],
)
@pytest.mark.parametrize(
    "standing", ["", "revision:" + "e" * 40, "f" * 40], ids=["unmarked", "revision", "in-force"]
)
async def test_a_go_batch_marks_the_unlisted_files_of_a_module_whose_go_mod_changed(
    monkeypatch: pytest.MonkeyPatch, manifest: str, marked: set[str], standing: str
) -> None:
    """The fast tier wrote `a/go.mod` again, or the workspace's `go.work`, and none of `a`'s
    sources: `b`'s batch marks the files of `a` it does not list, but those of the nested
    module `a/sub`, whose own `go.mod` stayed, unless the workspace changed. A revision
    mark of `a/x.go`, which a later move could end by the row's bytes alone, gives way to
    the batch's; any other mark in force stands. The watermark holds the batch's commit,
    so the window between is empty and the manifests are read by their rows' age alone;
    the integration tests read the mirror's window."""
    repo = _Uploads([_module_b()], rows={"a/x.go", "a/sub/z.go", "b/y.go"}, written=["b/y.go"])
    repo.manifests = [manifest]
    repo.modules = ["a/go.mod", "a/sub/go.mod", "b/go.mod"]
    if standing:
        repo.marks["scip_stale:go:a/x.go"] = repo.replicated["scip_stale:go:a/x.go"] = standing
    assert not (await _run(monkeypatch, repo)).errors
    if standing == "f" * 40:
        marked = marked - {"a/x.go"}
    written = [("marks", {f"scip_stale:go:{p}": C for p in sorted(marked)})] if marked else []
    assert repo.writes == [*written, ("scip_commit_go", C)]


# A mirror's history: `E`, then `CHANGED`, which changes the manifests, `C` and a later
# commit; `FORK` is on a branch of its own off `E` with `CHANGED`'s manifests, so neither
# it nor `CHANGED` contains the other.
E, CHANGED, FORK = "e" * 40, "1" * 40, "f" * 40
_PARENTS = {CHANGED: E, C: CHANGED, "d" * 40: C, FORK: E}


def _contained(sha: str) -> set[str]:
    """`sha` and each commit before it."""
    out = set()
    while sha:
        out.add(sha)
        sha = _PARENTS.get(sha, "")
    return out


def _mirror(
    monkeypatch: pytest.MonkeyPatch,
    *,
    held: bool = True,
    fails: bool = False,
    probes: list[str] | None = None,
) -> None:
    """A mirror of the entry here that holds that history (none when not `held`), whose
    ancestry read raises when it `fails` and appends its tip to `probes`; the fast tier's
    rows tie as `_ties` reads them."""
    from server.code.app.index import gitrepo

    _ties(monkeypatch)

    async def mirror(org: str, ns: str, commit: str) -> str | None:
        return "mirror.git" if held else None

    async def missing(git_dir: str, shas: list[str], **kw: object) -> list[str]:
        return []

    async def not_contained(git_dir: str, shas: Any, tip: str) -> set[str]:
        if fails:
            raise gitrepo.GitError("git rev-list exit 128")
        if probes is not None:
            probes.append(tip)
        return {s for s in shas if s not in _contained(tip)}

    async def blobs(
        git_dir: str, wanted: dict[str, set[str]], *, follow: bool = False
    ) -> dict[str, dict[str, str]]:
        assert follow  # a link reads as the file it leads to
        new = {s for s in wanted if s == FORK or CHANGED in _contained(s)}
        return {s: {p: "new" if s in new else "old" for p in ps} for s, ps in wanted.items()}

    monkeypatch.setattr(scip_delta, "_mirror_for", mirror)
    monkeypatch.setattr(gitrepo, "missing_commits", missing)
    monkeypatch.setattr(gitrepo, "not_contained", not_contained)
    monkeypatch.setattr(gitrepo, "blob_ids_of", blobs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manifest", "marked"),
    [("a/go.mod", set()), ("go.work", {"a/sub/z.go"})],
    ids=["module", "workspace"],
)
@pytest.mark.parametrize(
    ("case", "built", "kept"),
    [
        pytest.param(case, built, kept, id=case)
        for case, built, kept in [
            ("at-its-commit", {E, C}, True),
            ("earlier-same-bytes", {E, CHANGED}, True),
            ("earlier-old-bytes", {E}, False),
            ("no-newest", {CHANGED, FORK}, False),
            ("past-it", {E, C}, False),
            ("no-mirror", {E, C}, False),
            ("unread", {E, C}, False),
        ]
    ],
)
async def test_a_go_batch_leaves_a_file_whose_newest_build_read_the_manifest_as_its_commit(
    monkeypatch: pytest.MonkeyPatch,
    manifest: str,
    marked: set[str],
    case: str,
    built: set[str],
    kept: bool,
) -> None:
    """The fast tier wrote `a/go.mod`, or the workspace's `go.work`, again, and `b`'s batch
    of `C` reads it. `a/x.go` holds compiler rows of the commits `built` names
    (`scip_row_commits`). The one of them that contains the others is the newest build
    of the file, which wrote one of its rows: where that build is `C`'s, as another
    module's batch of `C` is, or one of a commit that holds the manifest's bytes `C` holds,
    by the entry's mirror, it read the manifest as `C` holds it, and the batch leaves the
    file. It marks the file where that build read older bytes, where none of the commits
    contains the others, where the fast tier's row of the manifest holds bytes `C` lacks
    (`uncovered_of`, a later commit's), where no mirror here holds `C`, and where a read
    of the mirror fails. `a/sub/z.go`, whose rows hold only the old bytes' build, is marked
    for the workspace."""
    _mirror(monkeypatch, held=case != "no-mirror", fails=case == "unread")
    repo = _Uploads([_module_b()], rows={"a/x.go", "a/sub/z.go", "b/y.go"}, written=["b/y.go"])
    repo.manifests = [manifest]
    repo.modules = ["a/go.mod", "a/sub/go.mod", "b/go.mod"]
    repo.row_commits = {"a/x.go": built, "a/sub/z.go": {E}, "b/y.go": {E}}
    repo.revisions = {manifest: (LATER if case == "past-it" else C, "blob")}
    assert not (await _run(monkeypatch, repo)).errors
    marked = marked if kept else marked | {"a/x.go"}
    written = [("marks", {f"scip_stale:go:{p}": C for p in sorted(marked)})] if marked else []
    assert repo.writes == [*written, ("scip_commit_go", C)]


@pytest.mark.asyncio
async def test_a_go_batch_reads_the_newest_build_of_each_file_once_per_commit_of_their_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The files of `a` hold rows of four sets of commits that share three: the mirror is
    asked which of them contains the others once per commit, whatever the sets, and each
    file takes the newest commit of its own set. `CHANGED` holds `C`'s `go.mod`, so the
    files whose newest build is `CHANGED` or `C` are left, and the one whose rows hold
    `CHANGED` and `FORK`, neither of which contains the other, is marked."""
    probes: list[str] = []
    _mirror(monkeypatch, probes=probes)
    sets = {
        "a/one.go": {E, CHANGED},
        "a/two.go": {E, C},
        "a/three.go": {CHANGED, C},
        "a/four.go": {E, CHANGED, C},
        "a/five.go": {CHANGED, FORK},
        "a/six.go": {C},
    }
    repo = _Uploads([_module_b()], rows={*sets, "b/y.go"}, written=["b/y.go"])
    repo.manifests = ["a/go.mod"]
    repo.modules = ["a/go.mod", "b/go.mod"]
    repo.row_commits = {**sets, "b/y.go": {E}}
    repo.revisions = {"a/go.mod": (C, "blob")}
    assert not (await _run(monkeypatch, repo)).errors
    assert sorted(probes) == sorted({E, CHANGED, C, FORK})
    assert repo.writes == [("marks", {"scip_stale:go:a/five.go": C}), ("scip_commit_go", C)]


def _manifest_reads(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, set[str]]]:
    """A mirror that holds every commit, none of which contains another, and whose blob of
    each path is the same at every commit; the revisions and paths each blob read asks for."""
    from server.code.app.index import gitrepo

    reads: list[dict[str, set[str]]] = []

    async def mirror(org: str, ns: str, commit: str) -> str:
        return "mirror.git"

    async def missing(git_dir: str, shas: list[str], **kw: object) -> list[str]:
        return []

    async def not_contained(git_dir: str, shas: Any, tip: str) -> set[str]:
        return set(shas) - {tip}

    async def blobs(
        git_dir: str, wanted: dict[str, set[str]], *, follow: bool = False
    ) -> dict[str, dict[str, str]]:
        assert follow  # a link reads as the file it leads to
        reads.append({s: set(ps) for s, ps in wanted.items()})
        return {s: dict.fromkeys(ps, "same") for s, ps in wanted.items()}

    monkeypatch.setattr(scip_delta, "_mirror_for", mirror)
    monkeypatch.setattr(gitrepo, "missing_commits", missing)
    monkeypatch.setattr(gitrepo, "not_contained", not_contained)
    monkeypatch.setattr(gitrepo, "blob_ids_of", blobs)
    return reads


@pytest.mark.asyncio
async def test_a_manifest_check_reads_each_newest_build_for_the_files_beside_its_own_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4,000 modules each hold one file, whose newest build is a commit of its own, and the
    window changed every `go.mod`: the check reads each module's `go.mod` at its build and
    every one at the batch's commit, 8,000 names, not every build times every `go.mod`
    (16,004,000)."""
    reads = _manifest_reads(monkeypatch)
    builds = [f"{i + 1:040x}" for i in range(4000)]
    reach = {f"m{i}/f.go": (frozenset({f"m{i}/go.mod"}),) for i in range(4000)}
    rows = {f"m{i}/f.go": {builds[i]} for i in range(4000)}
    built = await scip_delta.built_against("o", "n", C, rows, reach)
    assert built == set(reach)
    (read,) = reads
    assert read[C] == {f"m{i}/go.mod" for i in range(4000)}
    assert all(read[builds[i]] == {f"m{i}/go.mod"} for i in range(4000))
    assert sum(map(len, read.values())) == 8000


@pytest.mark.asyncio
async def test_a_manifest_check_past_its_bound_leaves_the_files_of_the_builds_it_did_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Below one workspace each of 10 modules' files is reached by the 10 `go.mod` files
    the window changed, and each file's newest build is a commit of its own. With room for
    25 names, the check reads the 10 at the batch's commit and those of the first build,
    and not the rest: only that build's file is one it can show read them as the batch's
    commit holds them, and every other file is marked."""
    reads = _manifest_reads(monkeypatch)
    monkeypatch.setattr(scip_delta, "_BUILT_NAMES", 25)
    manifests = frozenset(f"m{i}/go.mod" for i in range(10))
    builds = [f"{i + 1:040x}" for i in range(10)]
    reach = {f"m{i}/f.go": (manifests,) for i in range(10)}
    rows = {f"m{i}/f.go": {builds[i]} for i in range(10)}
    assert await scip_delta.built_against("o", "n", C, rows, reach) == {"m0/f.go"}
    assert reads == [{C: set(manifests), builds[0]: set(manifests)}]


@pytest.mark.asyncio
@pytest.mark.parametrize("newest", ["batch", "own"])
async def test_a_manifest_check_counts_the_batch_s_commit_against_its_bound_before_joining(
    monkeypatch: pytest.MonkeyPatch, newest: str
) -> None:
    """`m0/x.go` lies below a root workspace whose 11 modules' `go.mod` files the window
    changed, with room for 10 names. Whether the file's newest build is the batch's commit
    or one of its own, the 11 names the check would read at the batch's commit do not fit:
    it sends no read, and the file is not among those it shows built."""
    reads = _manifest_reads(monkeypatch)
    monkeypatch.setattr(scip_delta, "_BUILT_NAMES", 10)
    reach = {"m0/x.go": (frozenset(f"m{i}/go.mod" for i in range(11)),)}
    rows = {"m0/x.go": {C if newest == "batch" else "d" * 40}}
    assert await scip_delta.built_against("o", "n", C, rows, reach) == set()
    assert reads == []


@pytest.mark.asyncio
async def test_a_manifest_check_below_a_workspace_counts_each_build_s_names_before_joining_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dependency bump changes the `go.mod` of 2,048 modules below a root `go.work`, and
    each module's file has a newest build of its own: every file shares one set of the
    2,048 manifests (`_reaching`), and the check counts each build's names against
    `_BUILT_NAMES` before it joins them, so it reads the batch's commit and 47 builds,
    98,304 names, its peak memory a small part of what a copy of the set per module
    (4,194,304 entries) and every build's names joined before the bound would take."""
    import tracemalloc

    reads = _manifest_reads(monkeypatch)
    modules = {f"m{i:04}" for i in range(2048)}
    files = sorted(f"{m}/f.go" for m in modules)
    reach = scip_apply._reaching(files, [f"{m}/go.mod" for m in modules], modules, workspaces={""})
    assert len({id(hits) for hits in reach.values()}) == 1
    rows = {f: {f"{i + 1:040x}"} for i, f in enumerate(files)}
    tracemalloc.start()
    try:
        built = await scip_delta.built_against("o", "n", C, rows, reach)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    (read,) = reads
    assert sum(map(len, read.values())) == 98_304
    assert built == set(files[:47])
    assert peak < 64 * 2**20, peak


@pytest.mark.asyncio
async def test_a_manifest_check_keeps_a_workspace_s_shared_modules_apart_from_each_one_s_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same bump changes a `go.work` beside each of the 2,048 `go.mod` files, so each
    module is reached by every `go.mod` and its own `go.work`: each module's set holds the
    shared 2,048 apart from its one `go.work` (`_reaching`), not a copy of them per module
    (4,196,352 entries). The check charges the shared names once to the batch's commit,
    reads it and 47 builds, 98,398 names, and its peak memory, the reach's included, stays
    a small part of what the copies would take."""
    import tracemalloc

    reads = _manifest_reads(monkeypatch)
    modules = {f"m{i:04}" for i in range(2048)}
    files = sorted(f"{m}/f.go" for m in modules)
    manifests = [f"{m}/{name}" for m in modules for name in ("go.mod", "go.work")]
    rows = {f: {f"{i + 1:040x}"} for i, f in enumerate(files)}
    tracemalloc.start()
    try:
        reach = scip_apply._reaching(files, manifests, modules, workspaces={""})
        built = await scip_delta.built_against("o", "n", C, rows, reach)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 64 * 2**20, peak
    (read,) = reads
    assert sum(map(len, read.values())) == 98_398
    assert built == set(files[:47])
    shared = frozenset(manifests[::2])
    assert all(reach[f"{m}/f.go"] == (shared, frozenset({f"{m}/go.work"})) for m in modules)


@pytest.mark.asyncio
async def test_a_manifest_check_compares_a_shared_set_with_the_manifests_ahead_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fast tier wrote each of 2,048 `go.mod` files below a root `go.work` past the
    stamp, with bytes the batch's commit lacks (`uncovered_of`): no build read them, so no
    file they reach is asked about. Every file shares one set of the 2,048 manifests
    (`_reaching`), compared with those ahead once, stopping at the first it holds, not
    intersected with them once per file (4,194,304 entries)."""
    taken: list[str] = []

    class Shared(frozenset[str]):
        def isdisjoint(self, other: Any) -> bool:
            taken.append("isdisjoint")
            return super().isdisjoint(other)

        def __and__(self, other: Any) -> frozenset[str]:
            taken.append("&")
            return super().__and__(other)

        def intersection(self, *others: Any) -> frozenset[str]:
            taken.append("intersection")
            return super().intersection(*others)

    class Ahead(set[str]):
        def isdisjoint(self, other: Any) -> bool:
            taken.append("isdisjoint")
            return super().isdisjoint(other)

        def __and__(self, other: Any) -> set[str]:
            taken.append("&")
            return super().__and__(other)

        def intersection(self, *others: Any) -> set[str]:
            taken.append("intersection")
            return super().intersection(*others)

    modules = sorted(f"m{i:04}" for i in range(2048))
    manifests = [f"{m}/go.mod" for m in modules]
    files = [f"{m}/f.go" for m in modules]
    reached = scip_apply._reaching(files, manifests, set(modules), workspaces={""})
    ((built,),) = set(reached.values())  # one set every file shares, as `_reaching` keeps it
    one = Shared(built)
    reach = {path: (one,) for path in reached}
    monkeypatch.setattr(scip_delta, "uncovered_of", AsyncMock(return_value=Ahead(manifests)))
    repo = AsyncMock()
    assert await scip_apply._built_at(repo, "o", "n", C, reach, manifests) == set()
    repo.scip_row_commits.assert_not_awaited()
    assert taken == ["isdisjoint"]


@pytest.mark.asyncio
async def test_a_manifest_check_asks_each_build_about_the_commits_beside_it_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each of 4,000 modules holds one file whose rows hold a base the builds share and a
    build of its own, which contains the base: each build is asked about the base alone
    and the base about every build, 8,000 pairs in 4,001 reads, not each commit about
    every other one (16,004,000). Past `_ANCESTRY_PAIRS` pairs the sets left have no
    newest build, and their files are not among those the check shows built."""
    from server.code.app.index import gitrepo

    _manifest_reads(monkeypatch)
    base = "b" * 40
    pairs: list[int] = []

    async def not_contained(git_dir: str, shas: Any, tip: str) -> set[str]:
        pairs.append(len(shas))
        return {s for s in shas if s != tip and (tip == base or s != base)}

    monkeypatch.setattr(gitrepo, "not_contained", not_contained)
    reach = {f"m{i}/f.go": (frozenset({f"m{i}/go.mod"}),) for i in range(4000)}
    rows = {f"m{i}/f.go": {base, f"{i + 1:040x}"} for i in range(4000)}
    assert await scip_delta.built_against("o", "n", C, rows, reach) == set(reach)
    assert (len(pairs), sum(pairs)) == (4001, 8000)
    pairs.clear()
    monkeypatch.setattr(scip_delta, "_ANCESTRY_PAIRS", 10)
    built = await scip_delta.built_against("o", "n", C, rows, reach)
    assert built == {f"m{i}/f.go" for i in range(5)}
    assert sum(pairs) == 10


@pytest.mark.asyncio
async def test_a_manifest_check_charges_each_set_the_pairs_it_adds_and_passes_over_a_large_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One file's rows hold 320 commits, its own 102,080 pairs past `_ANCESTRY_PAIRS`, and
    899 files each hold a base the builds share and a build of their own: the sets are
    taken smallest first, so each of the 899 has its newest build, and the large one, which
    cannot fit, is passed over. A set whose pairs the sets before it asked costs only the
    pairs it adds: with room for 12, `{a, b, c}` takes 6, and `{a, b, c, d}` the 6 of `d`
    and fits."""
    from server.code.app.index import gitrepo

    _manifest_reads(monkeypatch)
    order = [f"{i + 1:040x}" for i in range(2000)]  # each commit contains the ones before

    async def not_contained(git_dir: str, shas: Any, tip: str) -> set[str]:
        return {s for s in shas if order.index(s) > order.index(tip)}

    monkeypatch.setattr(gitrepo, "not_contained", not_contained)
    files = [f"m{i}/f.go" for i in range(900)]
    reach = {f: (frozenset({f.replace("f.go", "go.mod")}),) for f in files}
    rows = {f: {order[-1], order[320 + i]} for i, f in enumerate(files[1:])}
    rows[files[0]] = set(order[:320])  # first by its commits, last by its size
    assert await scip_delta.built_against("o", "n", C, rows, reach) == set(files[1:])
    monkeypatch.setattr(scip_delta, "_ANCESTRY_PAIRS", 12)
    a, b, c, d = order[:4]
    rows = {"m0/f.go": {a, b, c}, "m1/f.go": {a, b, c, d}}
    reach = {f: (frozenset({f"{f[:2]}/go.mod"}),) for f in rows}
    assert await scip_delta.built_against("o", "n", C, rows, reach) == set(rows)


def test_a_workspace_file_reaches_the_files_of_the_modules_in_its_directory_or_below() -> None:
    """The go command reads the first `go.work` it finds from a module's directory up, so
    `svc/go.work`, or its `go.work.sum`, reaches the files of `svc/m` and `svc/m/sub`, not
    `svc/x.go`, a file of the root module, whose build reads only a root `go.work`, nor
    `lib/l.go`; a root one reaches every file. Where no module layout is given, or its
    read stopped at its cap (`cut`), a workspace file reaches every file below its
    directory, as no layout shows which module holds one."""
    modules = {"", "svc/m", "svc/m/sub", "lib"}
    files = {"x.go", "svc/x.go", "svc/m/y.go", "svc/m/sub/z.go", "lib/l.go"}
    below = {"svc/m/y.go", "svc/m/sub/z.go"}

    def window(changed: list[str], layout: set[str] | None) -> set[str]:
        reach = scip_delta._reach("go", changed, modules=layout)
        return {p for p in files if scip_delta._under(p, reach)}

    for work in ("svc/go.work", "svc/go.work.sum"):
        assert window([work], modules) == below
        assert window([work], None) == below | {"svc/x.go"}
    assert window(["go.work"], modules) == window(["go.work"], None) == files
    assert window(["lib/go.mod"], modules) == {"lib/l.go"}
    assert scip_apply._reached_by(files, ["svc/go.work"], modules) == below
    assert scip_apply._reached_by(files, ["svc/go.work"], modules, cut=True) == below | {"svc/x.go"}
    assert scip_apply._reached_by(files, ["go.work"], modules) == files


def test_a_cut_layout_reads_a_go_sum_up_to_the_nearest_module_the_read_holds() -> None:
    """Where the read of the layout stopped at its cap, `z/go.mod` can be one it left out: a
    change of `z/go.sum` reaches `z/s.go` and `z/p/t.go`, below it with no module the read
    holds between them, and not `z/k/u.go`, of the module `z/k` the read holds, nor
    `y/v.go` or `main.go`. Read whole, the layout shows `z` is no module, and the change
    reaches none. The root's `go.sum` reaches the files of the root module either way."""
    modules = {"", "z/k", "y"}
    files = {"z/s.go", "z/p/t.go", "z/k/u.go", "y/v.go", "main.go"}
    reached = scip_apply._reached_by
    assert reached(files, ["z/go.sum"], modules, cut=True) == {"z/s.go", "z/p/t.go"}
    assert reached(files, ["z/go.sum"], modules) == set()
    root = {"main.go", "z/s.go", "z/p/t.go"}
    assert reached(files, ["go.sum"], modules, cut=True) == reached(files, ["go.sum"], modules)
    assert reached(files, ["go.sum"], modules) == root


def test_a_module_file_change_in_a_workspace_reaches_every_module_below_the_workspace() -> None:
    """In workspace mode the go command runs MVS over the requirements of every module the
    `go.work` uses and applies their `replace` directives workspace-wide, so a change to
    `ws/a/go.mod` alone can move the edges of `ws/b`. Below a `go.work` at `ws`, a known
    workspace or one the change set holds, such a change reaches the files of every module
    in `ws` or below it, and not `lib/l.go`, outside it; without a `go.work` above it, its
    own module's files alone. Where the module layout's read was cut, the workspace
    reaches every file below its directory, and where no workspace is known, the
    `go.mod` reaches its own module alone, as before."""
    modules = {"", "ws/a", "ws/b", "lib"}
    files = {"x.go", "ws/x.go", "ws/a/a.go", "ws/b/y.go", "lib/l.go"}
    own, workspace = {"ws/a/a.go"}, {"ws/a/a.go", "ws/b/y.go"}

    def window(changed: list[str], layout: set[str] | None, works: set[str] | None) -> set[str]:
        reach = scip_delta._reach("go", changed, modules=layout, workspaces=works)
        return {p for p in files if scip_delta._under(p, reach)}

    for manifest in ("ws/a/go.mod", "ws/a/go.sum"):
        assert window([manifest], modules, {"ws"}) == workspace
        assert window([manifest], modules, set()) == window([manifest], None, None) == own
        assert window([manifest], None, {"ws"}) == workspace | {"ws/x.go"}
    assert window(["ws/a/go.mod"], modules, {""}) == files
    reached = scip_apply._reached_by
    assert reached(files, ["ws/a/go.mod"], modules, workspaces={"ws"}) == workspace
    assert reached(files, ["ws/a/go.mod", "ws/go.work"], modules) == workspace
    assert reached(files, ["ws/a/go.mod"], modules) == own
    assert reached(files, ["ws/a/go.mod"], modules, workspaces={"ws"}, cut=True) == (
        workspace | {"ws/x.go"}
    )


def test_a_path_is_under_a_directory_its_own_directories_name() -> None:
    """`_under` walks a path's directories up against the set, so a namespace of 100,000
    files costs their depth however many module directories a workspace reaches: `a/b`
    holds `a/b/c.go` and not `a/bc/x.go` or itself, and the root holds every path."""
    under = scip_delta._under
    assert under("a/b/c.go", {"a/b"}) and under("a/b/c.go", {"a"}) and under("x.go", {""})
    assert not under("a/bc/x.go", {"a/b"}) and not under("a/b", {"a/b"})
    assert not under("x.go", {"x"}) and not under("a/b/c.go", set())


def test_the_files_of_a_module_share_the_manifests_that_reach_them() -> None:
    """A dependency bump changes the `go.mod` of 400 modules below a root `go.work`, each
    module of 25 files: each file is reached by all 400, and the files of every module
    below the workspace share one set of them, not one per module (400) or per file
    (10,000). Outside a workspace, the files of a module share one set of its own."""
    modules = {f"m{i:03}" for i in range(400)}
    files = [f"{m}/p{j % 3}/f{j}.go" for m in sorted(modules) for j in range(25)]
    manifests = [f"{m}/go.mod" for m in modules]
    reach = scip_apply._reaching(files, manifests, modules, workspaces={""})
    assert set(reach) == set(files)
    assert all(hits == (frozenset(manifests),) for hits in reach.values())
    assert len({id(hits) for hits in reach.values()}) == 1
    alone = scip_apply._reaching(files, manifests, modules)
    assert all(hits == (frozenset({f"{p.partition('/')[0]}/go.mod"}),) for p, hits in alone.items())
    assert len({id(hits) for hits in alone.values()}) == len(modules)


def test_a_module_file_change_outside_a_workspace_reaches_every_module_of_it() -> None:
    """A `go.work` can use a module outside its directory: `w/go.work` uses `./a` and
    `../b`, so a change to the `replace` in `b/go.mod` alone moves the dependency `w/a`
    builds against. Neither reach reads a `go.work`, so a `go.mod` or `go.sum` anywhere
    reaches the files of every module in each of the namespace's workspaces, beside its
    own module's, and not `lib/l.go`, of a module no `go.work` is above."""
    modules = {"w/a", "b", "lib"}
    files = {"w/a/x.go", "b/y.go", "lib/l.go"}
    reached = {"w/a/x.go", "b/y.go"}
    for manifest in ("b/go.mod", "b/go.sum"):
        reach = scip_delta._reach("go", [manifest], modules=modules, workspaces={"w"})
        assert {p for p in files if scip_delta._under(p, reach)} == reached
    assert scip_apply._reached_by(files, ["b/go.mod"], modules, workspaces={"w"}) == reached
    assert scip_apply._reached_by(files, ["b/go.mod"], modules) == {"b/y.go"}


@pytest.mark.asyncio
async def test_a_go_batch_marks_the_files_of_a_workspace_sibling_whose_go_mod_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fast tier wrote `ws/a/go.mod` again, below an unchanged `ws/go.work` that uses
    `./a` and `./b`: `ws/b/y.go` calls into a dependency whose version the workspace's MVS
    takes from `ws/a/go.mod`, so `b`'s batch marks it, and `ws/a/x.go`, and leaves
    `lib/l.go`, a module outside the workspace. The `go.work` files are read only for a
    changed `go.mod`."""
    rows = {"ws/a/x.go", "ws/b/y.go", "lib/l.go", "b/y.go"}
    repo = _Uploads([_module_b()], rows=rows, written=["b/y.go"])
    repo.manifests = ["ws/a/go.mod"]
    repo.modules = ["b/go.mod", "lib/go.mod", "ws/a/go.mod", "ws/b/go.mod"]
    repo.workspaces = ["ws/go.work"]
    assert not (await _run(monkeypatch, repo)).errors
    marks = {f"scip_stale:go:{p}": C for p in ("ws/a/x.go", "ws/b/y.go")}
    assert repo.writes == [("marks", marks), ("scip_commit_go", C)]
    assert sorted(set(repo.layout_reads)) == ["go.mod", "go.work"]


@pytest.mark.asyncio
async def test_a_go_batch_marks_the_files_of_a_workspace_that_uses_a_module_outside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`w/go.work` uses `./a` and `../b`, and the fast tier wrote `b/go.mod` again: the
    workspace's MVS reads the `replace` directives of `b/go.mod`, so `b`'s batch marks
    `w/a/x.go`, which it does not list, and leaves `lib/l.go`, of a module no `go.work`
    is above."""
    rows = {"w/a/x.go", "lib/l.go", "b/y.go"}
    repo = _Uploads([_module_b()], rows=rows, written=["b/y.go"])
    repo.manifests = ["b/go.mod"]
    repo.modules = ["b/go.mod", "lib/go.mod", "w/a/go.mod"]
    repo.workspaces = ["w/go.work"]
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [("marks", {"scip_stale:go:w/a/x.go": C}), ("scip_commit_go", C)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "marked"),
    [
        (None, set()),
        (("",), {"w/a/x.go", "lib/l.go"}),
        (("w/a/", "b/", "lib/"), {"w/a/x.go", "lib/l.go"}),
    ],
    ids=["uploads-only", "configured-whole-tree", "configured-scoped"],
)
async def test_a_go_batch_with_no_mirror_takes_a_configured_entry_s_layout_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entry: tuple[str, ...] | None,
    marked: set[str],
) -> None:
    """`w/go.work` uses `./a` and `../b`, and the fast tier wrote `b/go.mod` again. No
    mirror here holds the batch's commit. The fast tier reads a configured entry at its
    scope and through its denylist, an ignore file or `.gitattributes` among them, so its
    live files can lack a `go.work` the build reads: the layout counts as unknown, as a read
    past its cap does, and `b`'s batch marks every file it does not list, whatever the
    entry's `path_prefixes`. A namespace only uploads feed takes the fast tier's files,
    which hold no `go.work`, and marks nothing past `b`."""
    from server.code.domain.index import repos
    from tests.unit.code_fixtures import repo_config

    no_mirror = str(tmp_path / "mirror.git")  # none here
    cfg = None
    if entry is not None:
        cfg = repo_config(org="o", namespace="n", git_dir=no_mirror, path_prefixes=entry)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: cfg)
    rows = {"w/a/x.go", "lib/l.go", "b/y.go"}
    repo = _Uploads([_module_b()], rows=rows, written=[])
    repo.manifests = ["b/go.mod"]
    repo.modules = ["b/go.mod", "lib/go.mod", "w/a/go.mod"]
    assert not (await _run(monkeypatch, repo)).errors
    written = [("marks", {f"scip_stale:go:{p}": C for p in sorted(marked)})] if marked else []
    assert repo.writes == [*written, ("scip_commit_go", C)]


@pytest.mark.asyncio
async def test_a_go_batch_whose_layout_read_fails_waits_for_one_that_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror here holds the batch's commit, but the read of the module layout from its
    tree fails: the batch waits for a read that works (`OrderUnread`), its watermark
    unmoved and nothing marked, where the fast tier's files, read in its place, could lack
    a module or workspace its scope leaves out."""
    from server.code.app.index import gitrepo

    async def mirror(org: str, ns: str, commit: str) -> str:
        return "mirror.git"

    async def fails(*args: object) -> list[str]:
        raise gitrepo.GitError("git diff rc=128")

    monkeypatch.setattr(scip_delta, "_mirror_here", mirror)
    monkeypatch.setattr(scip_delta, "_tree_named", fails)
    repo = _Uploads([_module_b()], rows={"a/x.go", "b/y.go"}, written=[])
    repo.manifests = ["a/go.mod"]
    repo.modules = ["a/go.mod", "b/go.mod"]
    await _run(monkeypatch, repo)
    # the batch's own files, whose rows its apply may have written (`_keep_stale`)
    assert repo.writes == [("marks", {"scip_stale:go:b/y.go": C})]
    assert "b0 applied" not in repo.statuses


@pytest.mark.asyncio
async def test_a_go_link_counts_as_changed_where_what_it_leads_to_changed(
    tmp_path: Path,
) -> None:
    """`a/go.mod` is a link to `a/module.txt`: it counts as changed from `c1` to `c2`, whose
    edit of `module.txt` alone git reports, and not to `c3`, which changes another file, nor
    to `c4`, which retargets it to a file of the same bytes, as the go command reads the
    same `go.mod` there. One that leads out of the tree or to nothing counts in any window,
    as no read here shows what it leads to."""
    import subprocess

    wt = tmp_path / "m"
    (wt / "a").mkdir(parents=True)

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(wt), *args], check=True, capture_output=True)
        return done.stdout.decode().strip()

    def commit(message: str) -> str:
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    (wt / "a" / "module.txt").write_text("module a\n")
    (wt / "a" / "go.mod").symlink_to("module.txt")
    (wt / "a" / "x.go").write_text("package a\n")
    c1 = commit("c1")
    (wt / "a" / "module.txt").write_text("module a\n\nreplace dep => ../v2\n")
    c2 = commit("c2")
    (wt / "a" / "x.go").write_text("package a\n//\n")
    c3 = commit("c3")
    (wt / "a" / "copy.txt").write_text((wt / "a" / "module.txt").read_text())
    (wt / "a" / "go.mod").unlink()
    (wt / "a" / "go.mod").symlink_to("copy.txt")
    c4 = commit("c4")
    (wt / "b").mkdir()
    (wt / "b" / "go.mod").symlink_to("/outside.mod")
    (wt / "go.work").symlink_to("missing.work")
    c5 = commit("c5")
    (wt / "a" / "x.go").write_text("package a\n")
    c6 = commit("c6")
    git_dir = str(wt / ".git")

    async def changed(since: str, commit: str) -> set[str]:
        links = await scip_delta.input_links(git_dir, commit, "go")
        return await scip_delta._changed_links(git_dir, since, commit, links)

    assert await scip_delta.input_links(git_dir, c6, "go") == {"a/go.mod", "b/go.mod", "go.work"}
    assert await changed(c1, c2) == {"a/go.mod"}
    assert await changed(c2, c3) == set()
    assert await changed(c3, c4) == set()
    assert await changed(c5, c6) == {"b/go.mod", "go.work"}
    assert await changed(c6, c6) == set()


@pytest.mark.asyncio
async def test_a_go_link_read_that_fails_makes_the_batch_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror here holds the batch's commit, but its read of the links fails: the batch
    waits for a read that works (`OrderUnread`), as it does for the window's other reads."""
    from server.code.app.index import gitrepo
    from server.code.app.index.entry_lock import OrderUnread

    async def mirror(org: str, ns: str) -> str:
        return "mirror.git"

    async def fails(*args: object, **kw: object) -> list[str]:
        raise gitrepo.GitError("git cat-file rc=128")

    monkeypatch.setattr(scip_delta, "_mirror_dir", mirror)
    monkeypatch.setattr(gitrepo, "missing_commits", fails)
    with pytest.raises(OrderUnread):
        await scip_delta.go_links_changed("o", "n", E, C)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["probe", "rows", "no-mirror"])
async def test_a_deletion_whose_restoration_read_is_inconclusive_waits(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`web/app.ts`, deleted at `C`, holds a fast-tier row of a later commit. Where the
    mirror's probe for `C` or its read of the row's commit fails, the deletion waits for a
    read that works (`OrderUnread`) before it retires a row: retired, the file would read
    current with no row a later mark could find. Where no mirror here holds `C`, the
    deletion retires the rows."""
    from server.code.app.index import gitrepo
    from server.code.app.index.entry_lock import OrderUnread

    async def mirror(org: str, ns: str, commit: str) -> str:
        if read == "probe":
            raise gitrepo.GitTimedOut("git cat-file timed out")
        return "" if read == "no-mirror" else "mirror.git"

    async def fails(*args: object, **kw: object) -> set[str]:
        raise gitrepo.GitError("git rev-list rc=128")

    monkeypatch.setattr(scip_delta, "_mirror_here", mirror)
    monkeypatch.setattr(gitrepo, "not_contained", fails)
    repo = _Uploads([], rows={"web/app.ts"})
    repo.revisions = {"web/app.ts": (LATER, "blob")}
    restored = scip_delta._restored(repo, "o", "n", "typescript", C, {"web/app.ts"})  # type: ignore[arg-type]
    if read == "no-mirror":
        assert await restored == set()
    else:
        with pytest.raises(OrderUnread):
            await restored


class _Behind(_Uploads):
    """`_Uploads` whose Go watermark holds `E`, a commit before the batches'."""

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any] | None:
        entry = await super().get_state_entry(org, ns, key)
        return {**entry, "value": E} if entry and key == "scip_commit_go" else entry


@pytest.mark.asyncio
async def test_a_go_batch_whose_window_diff_fails_waits_with_its_watermark_unmoved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watermark holds `E`, a mirror here holds it and the batch's commit, and the
    diff of the window between fails: `b`'s batch waits for a read that works, its
    watermark unmoved and only its own files marked (`_keep_stale`), as a `go.mod` the
    window changed can reach a file of another module that the move would vouch for."""
    from server.code.app.index import gitrepo

    async def mirror(org: str, ns: str) -> str:
        return "mirror.git"

    async def missing(git_dir: str, shas: list[str], **kw: object) -> list[str]:
        return []

    async def not_later(git_dir: str, commit: str, other: str) -> bool:
        return False

    async def no_links(*args: object, **kw: object) -> list[tuple[str, str, str, str]]:
        return []

    async def fails(*args: object, **kw: object) -> list[str]:
        raise gitrepo.GitError("git diff rc=128")

    monkeypatch.setattr(scip_delta, "_mirror_dir", mirror)
    monkeypatch.setattr(gitrepo, "missing_commits", missing)
    monkeypatch.setattr(gitrepo, "is_ancestor", not_later)
    monkeypatch.setattr(gitrepo, "diff_raw", no_links)  # the links read, which works
    monkeypatch.setattr(gitrepo, "diff_name_only", fails)
    repo = _Behind([_module_b()], rows={"w/a/x.go", "b/y.go"}, written=[])
    repo.modules = ["b/go.mod", "w/a/go.mod"]
    repo.workspaces = ["w/go.work"]
    await _run(monkeypatch, repo)
    assert repo.writes == [("marks", {"scip_stale:go:b/y.go": C})]
    assert "b0 applied" not in repo.statuses


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror_here", ["behind", "lost"])
async def test_a_go_batch_marks_every_file_it_does_not_list_where_the_window_is_unknown(
    monkeypatch: pytest.MonkeyPatch, mirror_here: str
) -> None:
    """The window from `E`, the watermark's commit, deletes the root's `go.work`, which no
    live row names, and changes `b/y.go` alone. The entry's mirror here has not fetched
    the batch's commit yet (`behind`), or holds it but lost `E` after the branch was
    rewritten (`lost`): the window is unknown, so `b`'s batch marks each Go file with
    compiler rows it does not list, `a/x.go`, which the deleted workspace's `replace`
    reached, and `c/z.go`, but not another tier's `web/app.ts`, reads no layout, and
    moves."""
    from server.code.app.index import gitrepo

    async def mirror(org: str, ns: str) -> str:
        return "mirror.git"

    async def lacks(git_dir: str, shas: list[str], **kw: object) -> list[str]:
        return [sha for sha in shas if sha == (C if mirror_here == "behind" else E)]

    async def not_later(git_dir: str, commit: str, other: str) -> bool:
        return False

    monkeypatch.setattr(scip_delta, "_mirror_dir", mirror)
    monkeypatch.setattr(gitrepo, "missing_commits", lacks)
    monkeypatch.setattr(gitrepo, "is_ancestor", not_later)
    repo = _Behind([_module_b()], rows={"a/x.go", "b/y.go", "c/z.go", "web/app.ts"}, written=[])
    repo.modules = ["a/go.mod", "b/go.mod"]
    await _run(monkeypatch, repo)
    marked = {k for kind, marks in repo.writes if kind == "marks" for k in marks}
    assert marked == {"scip_stale:go:a/x.go", "scip_stale:go:c/z.go"}
    assert not repo.layout_reads
    assert "b0 applied" in repo.statuses


@pytest.mark.asyncio
async def test_a_go_window_no_mirror_here_holds_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deployment mirrors the entry, and this host has no mirror of it: the window is
    unknown (None). Where no entry mirrors the namespace, nothing is read."""

    async def not_here(org: str, ns: str) -> str:
        return ""

    async def unmirrored(org: str, ns: str) -> None:
        return None

    monkeypatch.setattr(scip_delta, "_mirror_dir", not_here)
    assert await scip_delta.window_files_named("o", "n", E, C, ("go.mod",)) is None
    monkeypatch.setattr(scip_delta, "_mirror_dir", unmirrored)
    assert await scip_delta.window_files_named("o", "n", E, C, ("go.mod",)) == []


@pytest.mark.asyncio
async def test_a_go_window_read_that_fails_makes_the_batch_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror here holds both ends of the window from the watermark's commit to the
    batch's, but its diff fails: the batch waits for a read that works (`OrderUnread`), as
    a failure read as no window would mark none of the files a `go.mod` it changed
    reaches, and the move would vouch for them."""
    from server.code.app.index import gitrepo
    from server.code.app.index.entry_lock import OrderUnread

    async def mirror(org: str, ns: str) -> str:
        return "mirror.git"

    async def missing(git_dir: str, shas: list[str], **kw: object) -> list[str]:
        return []

    async def fails(*args: object, **kw: object) -> list[str]:
        raise gitrepo.GitError("git diff rc=128")

    monkeypatch.setattr(scip_delta, "_mirror_dir", mirror)
    monkeypatch.setattr(gitrepo, "missing_commits", missing)
    monkeypatch.setattr(gitrepo, "diff_name_only", fails)
    with pytest.raises(OrderUnread):
        await scip_delta.window_files_named("o", "n", E, C, ("go.mod",))


@pytest.mark.asyncio
async def test_a_go_batch_reads_each_file_s_module_once_however_many_go_mod_files_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dependency bump changes the `go.mod` of 300 modules, and the namespace holds 3,000
    Go files with compiler rows: each file's module is found once
    (`scip_go_delta._nearest`), and the manifests that reach it are looked up through its
    directories, so the work is the files' depth, not the files times the manifests."""
    from server.code.workers import scip_go_delta

    calls = 0
    nearest = scip_go_delta._nearest

    def counted(path: str, dirs: set[str]) -> str | None:
        nonlocal calls
        calls += 1
        return nearest(path, dirs)

    monkeypatch.setattr(scip_go_delta, "_nearest", counted)
    modules = [f"m{i:03}" for i in range(300)]
    rows = {f"{m}/f{j}.go" for m in modules for j in range(10)}
    repo = _Uploads([_module_b()], rows={*rows, "b/y.go"}, written=["b/y.go"])
    repo.manifests = [f"{m}/go.mod" for m in modules]
    repo.modules = ["b/go.mod", *repo.manifests]
    assert not (await _run(monkeypatch, repo)).errors
    assert calls == len(rows)
    marked = {k for key, page in repo.writes if key == "marks" for k in page}
    assert marked == {f"scip_stale:go:{p}" for p in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", [False, True], ids=["layout-read", "layout-cut"])
async def test_a_go_batch_marks_no_file_of_a_module_above_a_changed_go_work(
    monkeypatch: pytest.MonkeyPatch, cut: bool
) -> None:
    """The fast tier wrote `svc/go.work` again, the workspace of `svc/m`: `b`'s batch marks
    `svc/m/y.go`, which it does not list, and leaves `svc/x.go`, a file of the root module,
    whose build does not read that workspace. Where the namespace holds more `go.mod` files
    than the read of its layout returns, the read does not show which module holds
    `svc/x.go`, and the batch marks it too."""
    repo = _Uploads([_module_b()], rows={"svc/x.go", "svc/m/y.go", "b/y.go"}, written=["b/y.go"])
    repo.manifests = ["svc/go.work"]
    repo.modules = ["go.mod", "svc/m/go.mod"]
    if cut:
        repo.modules += [f"z/{i:04}/go.mod" for i in range(4000)]
    assert not (await _run(monkeypatch, repo)).errors
    marked = ["svc/m/y.go", *(["svc/x.go"] if cut else [])]
    marks = {f"scip_stale:go:{p}": C for p in sorted(marked)}
    assert repo.writes == [("marks", marks), ("scip_commit_go", C)]


@pytest.mark.asyncio
@pytest.mark.parametrize("root", [False, True], ids=["no-root-module", "root-module"])
@pytest.mark.parametrize("others", [3997, 3998], ids=["layout-read", "layout-cut"])
async def test_a_go_batch_marks_the_files_of_a_module_whose_go_sum_alone_its_window_changed(
    monkeypatch: pytest.MonkeyPatch, others: int, root: bool
) -> None:
    """The window from the watermark's commit changes `b/y.go` and `z/go.sum`, with no
    workspace, and the upload sends `b`'s batch alone. `z/s.go`, which the batch does not
    list, is marked: the checksums of its module moved, of which the fast tier keeps no
    row, so only the window names them. Where the namespace holds more `go.mod` files than
    the read of its layout returns, `z/go.mod` among those left out, the read does not show
    that `z` is a module, and each directory from the file's own up to the nearest module
    the read holds can be its module's: the batch marks it too. `m0000/f.go`, of a module
    the read holds, is not marked, nor is `main.go` of the root module."""

    async def window(org: str, ns: str, held: str, commit: str, names: Any) -> list[str]:
        assert (held, commit) == (E, C)
        return ["z/go.sum"]

    monkeypatch.setattr(scip_delta, "window_files_named", window)
    monkeypatch.setattr(scip_delta, "go_links_changed", AsyncMock(return_value=set()))
    rows = {"b/y.go", "z/s.go", "m0000/f.go", "main.go"}
    repo = _Behind([_module_b()], rows=rows, written=["b/y.go"])
    modules = ["b/go.mod", *(f"m{i:04}/go.mod" for i in range(others)), "z/go.mod"]
    repo.modules = ["go.mod" if root else "a/go.mod", *modules]  # 4,000 or 4,001
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [("marks", {"scip_stale:go:z/s.go": C}), ("scip_commit_go", C)]


@pytest.mark.asyncio
async def test_the_next_batch_of_a_pass_ends_the_mark_the_one_before_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upload's module batches apply in one pass: `a`'s marks `b/y.go`, and `b`'s
    apply right after it reads that mark to end it. `b`'s mark read sees the watermark
    `a`'s batch wrote, or it would mark `a/x.go`, which `a`'s batch applied."""
    module_a = ScipDelta(commit=C, files=[ScipFile(path="a/x.go", symbols=[_SYM])])
    repo = _Uploads(
        [module_a, _module_b()], rows={"a/x.go", "b/y.go"}, written=["a/x.go", "b/y.go"]
    )
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [
        ("marks", {"scip_stale:go:b/y.go": C}),
        ("scip_commit_go", C),
        ("marks", {"scip_stale:go:b/y.go": ""}),
        ("scip_commit_go", C),
    ]


# a commit past the batch's: a fast tier whose mirror is ahead wrote its rows
LATER = "d" * 40


def _ties(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mirror's answer (`_untied`): a row indexed at `LATER` holds bytes `C` lacks, one
    at `C` the bytes it built."""

    async def mirror(org: str, ns: str, commit: str) -> str:
        return "mirror.git"

    async def untied(git_dir: str, commit: str, revisions: dict) -> set[str]:
        assert commit == C
        return {p for p, (indexed, _) in revisions.items() if indexed == LATER}

    monkeypatch.setattr(scip_delta, "_mirror_for", mirror)
    monkeypatch.setattr(scip_delta, "_untied", untied)


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", [True, False], ids=["newer-than-watermark", "older"])
async def test_a_go_batch_of_an_older_commit_marks_a_file_it_holds_whose_row_is_later(
    monkeypatch: pytest.MonkeyPatch, newer: bool
) -> None:
    """The fast tier wrote `b/y.go` from a later commit before this batch of `C` applied:
    the batch's edges for it are `C`'s, so it is marked at `C` before the watermark
    moves, whether the row is newer than the watermark (the batch's own read) or older
    (the apply's check of the files it applied, after a build of the later commit)."""
    _ties(monkeypatch)
    repo = _Uploads([_module_b()], rows={"b/y.go"}, written=["b/y.go"] if newer else [])
    repo.revisions = {"b/y.go": (LATER, "blob")}
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes[-1] == ("scip_commit_go", C)
    marks = [rows for key, rows in repo.writes if key == "marks"]
    assert {"scip_stale:go:b/y.go": f"revision:{C}"} in marks
    assert repo.marks == {"scip_stale:go:b/y.go": f"revision:{C}"}


@pytest.mark.asyncio
async def test_a_go_batch_marks_in_its_fence_a_later_row_of_a_file_it_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b/y.go`'s later row lands after the batch's first read: the read in the fence
    ties it to `C` and marks it before the watermark moves."""
    _ties(monkeypatch)
    repo = _Uploads([_module_b()], rows={"b/y.go"}, written=[])
    repo.late = ["b/y.go"]
    repo.revisions = {"b/y.go": (LATER, "blob")}
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [
        ("marks", {"scip_stale:go:b/y.go": f"revision:{C}"}),
        ("scip_commit_go", C),
    ]
    assert repo.rowed_reads[-1] == (["b/y.go"], True)


@pytest.mark.asyncio
async def test_a_go_batch_leaves_a_file_it_holds_whose_row_is_its_commit_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ties(monkeypatch)
    repo = _Uploads([_module_b()], rows={"b/y.go"}, written=["b/y.go"])
    repo.revisions = {"b/y.go": (C, "blob")}
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [("scip_commit_go", C)]


@pytest.mark.asyncio
async def test_another_tiers_batch_marks_a_later_row_its_watermark_would_read_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TypeScript batch of `C` vouches for its tier's files whose rows are newer than its
    watermark: one the fast tier wrote from a later commit is marked before it moves."""
    _ties(monkeypatch)
    repo = _Uploads([ScipDelta(commit=C)], "scip-typescript", rows={"web/app.ts"})
    repo.revisions = {"web/app.ts": (LATER, "blob")}
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [
        ("marks", {"scip_stale:typescript:web/app.ts": f"revision:{C}"}),
        ("scip_commit_ts", C),
    ]


@pytest.mark.asyncio
async def test_a_go_batch_leaves_a_mark_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    repo.replicated = repo.marks = {"scip_stale:go:a/x.go": "d" * 40}
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [("scip_commit_go", C)]


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["scip-python", "scip-typescript", "scip_harness@ci"])
async def test_another_tiers_batch_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, producer: str
) -> None:
    """Those producers upload one batch for the tree, and a C++ or Python upload is a
    window: a file the fast tier wrote late is in no window, so no file is marked for its
    age. The batch still ties the rows newer than its watermark to its commit before the
    watermark moves (`mark_uncovered`), stamped before that read; here every such row is
    the batch's own. It takes and gives up the file-rows fence first, and reads and
    writes outside it."""
    repo = _Uploads([ScipDelta(commit=C)], producer, rows={"a/x.go"})
    assert not (await _run(monkeypatch, repo)).errors
    key = scip_apply.watermark_key_for(producer)
    assert [key for key, _ in repo.writes] == [key]
    # its own rows tied to its commit first, and stamped before that read
    assert repo.calls == [(f"read {key}", False), (key, False), ("batch applied", False)]
    (stamp,) = repo.stamps
    assert stamp is not None and stamp.microsecond == 0
    assert repo.fences == [[("o", "n")]]


@pytest.mark.asyncio
async def test_another_tiers_batch_stamps_the_watermark_with_the_second_before_its_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every file row stamped before the batch took the fence has landed once it gives it
    up, and one the fast tier inserts after is stamped after it (`insert_rows`), so the
    rows the batch does not read are newer than the watermark."""
    now = [datetime(2026, 12, 1, 12, 0, 5)]
    repo = _Uploads([ScipDelta(commit=C)], "scip-typescript", rows={"web/app.ts"})

    def clock() -> datetime:
        repo.calls.append(("clock", repo.fenced))
        now[0] += timedelta(seconds=3)
        return now[0]

    monkeypatch.setattr(scip_apply, "naive_utc_now_seconds", clock)
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.calls[:2] == [("clock", True), ("read scip_commit_ts", False)]
    assert repo.stamps == [datetime(2026, 12, 1, 12, 0, 6)]  # the second before the fence


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        FenceUnavailableError("a previous leased write is still settling", kind="busy"),
        LeaseUnavailable("the lease store did not answer"),
    ],
    ids=["busy", "no-lease-store"],
)
async def test_another_tiers_batch_that_cannot_take_its_fence_stays_pending(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    repo = _Uploads([ScipDelta(commit=C)], "scip-python", rows={"lib/run.py"})
    repo.refusals = [refusal]
    result = await _run(monkeypatch, repo)
    assert (result.batches_held, result.batches_applied, result.errors) == (1, 0, [])
    assert repo.writes == [] and repo.statuses == [] and repo.calls == []


def _move_lands_then_its_record_fails(
    monkeypatch: pytest.MonkeyPatch, repo: _Uploads, error: Exception
) -> None:
    """The batch's move lands, read back as it was written, and the write that records
    it applied then fails with `error`."""
    moved: dict[str, dict[str, Any]] = {}
    set_state, upsert, found = repo.set_state, repo.upsert_scip_batch, repo.get_state_entry

    async def move(org: str, ns: str, key: str, value: str, detail: str = "", **kw: Any) -> None:
        await set_state(org, ns, key, value, detail, **kw)
        moved[key] = {"value": value, "detail": detail}

    async def entry(org: str, ns: str, key: str) -> dict[str, Any]:
        return moved.get(key) or await found(org, ns, key)

    async def record(org: str, ns: str, batch_id: str, **kw: Any) -> None:
        if kw["status"] == "applied":
            raise error
        await upsert(org, ns, batch_id, **kw)

    monkeypatch.setattr(repo, "set_state", move)
    monkeypatch.setattr(repo, "get_state_entry", entry)
    monkeypatch.setattr(repo, "upsert_scip_batch", record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "batch",
    [
        *("held", "cut", "unmarked", "early", "landed", "retry", "unread", "expired"),
        *("moved", "failed", "unapplied"),
    ],
)
async def test_a_native_pass_builds_nothing_past_a_batch_whose_apply_began_and_move_waits(
    monkeypatch: pytest.MonkeyPatch, batch: str
) -> None:
    """A batch names itself under its tier's `applying_key` before its apply writes a row.
    While the key names it the batch stays pending, its rows lease given up, and a native
    pass of its tier that claims the rows applies, marks and moves nothing
    (`BatchPending`): its move found the file-rows fence held, its lease was lost at its
    first row, it failed and the marks that would keep its files stale did not land, it
    failed before it took the stamp its move reads from, or after its move landed, or a
    retry failed before its apply, the key unread then too. A batch whose move fails marks
    the files its delta names stale at its commit, gives the key up and is recorded
    failed. Once its parts expired no
    pass applies it again, and the claim clears the watermark and the key for a full run.
    The claim goes on once the batch moved or failed, and for a batch no apply began, as
    where the apply worker is off."""
    repo = _Uploads([_module_b()], rows={"b/y.go"})
    down = BackendUnavailableError("ClickHouse is unavailable")
    if batch in ("held", "expired", "moved", "retry", "unread"):
        repo.refusals = [FenceUnavailableError("still settling", kind="busy")]
    elif batch == "cut":
        lost = AsyncMock(side_effect=entry_lock.EntryLockLost("the rows lease was lost"))
        monkeypatch.setattr(scip_delta, "apply_delta", lost)
    elif batch in ("failed", "unmarked"):
        monkeypatch.setattr(scip_apply, "_publish", AsyncMock(side_effect=down))
        if batch == "unmarked":
            repo.set_states = AsyncMock(side_effect=TimeoutError("insert timed out"))  # type: ignore[method-assign]
    elif batch == "early":
        monkeypatch.setattr(scip_delta, "watermark_stamp", AsyncMock(side_effect=down))
    elif batch == "landed":
        _move_lands_then_its_record_fails(monkeypatch, repo, down)
    if batch != "unapplied":
        result = await _run(monkeypatch, repo)
        assert result.batches_failed == (batch in ("failed", "unmarked", "early", "landed"))
    if batch in ("retry", "unread"):  # held, then the next pass's read of its parts fails
        late = BackendTimeoutError("the statement ran out of time")
        with monkeypatch.context() as patch:
            patch.setattr(repo, "scip_parts", AsyncMock(side_effect=late))
            if batch == "unread":  # and so does the read of the key that names it
                patch.setattr(repo, "get_state", AsyncMock(side_effect=down))
            assert (await _run(monkeypatch, repo)).batches_failed == 1
    named = "" if batch in ("failed", "unapplied") else "b0"
    assert repo.applying == ({"scip_commit_go_applying": named} if batch != "unapplied" else {})
    assert repo.statuses == (["b0 failed"] if batch == "failed" else [])
    assert repo.marks == ({"scip_stale:go:b/y.go": C} if batch == "failed" else {})
    if batch == "expired":
        repo.payloads.clear()
        repo.rows_at = {"b/y.go": repo.clock + 1}  # its apply wrote the row after its key
    if batch == "moved":
        result = await _run(monkeypatch, repo)
        assert (result.batches_applied, repo.statuses) == (1, ["b0 applied"])
    waits = batch in ("held", "cut", "unmarked", "early", "landed", "retry", "unread", "expired")
    async with entry_lock.tier_rows("scip_commit_go", "o", "n"):
        claim = entry_lock.claim_tier_rows(repo, "o", "n")  # type: ignore[arg-type]
        with pytest.raises(entry_lock.BatchPending) if waits else contextlib.nullcontext():
            await claim
        with pytest.raises(entry_lock.EntryLockHeld):  # held to the end of the run either way
            async with entry_lock.batch_held("go", "o", "n"):
                pass
    if batch == "expired":  # its files marked, cleared for a full run, and the key with it
        assert repo.writes[-2:] == [("marks", {"scip_stale:go:b/y.go": C}), ("scip_commit_go", "")]
        assert repo.applying == {"scip_commit_go_applying": ""}


@pytest.mark.asyncio
async def test_a_later_batch_of_the_tier_waits_behind_one_whose_stale_marks_did_not_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first batch's move fails and the marks that would keep its files stale do not
    land: it stays pending, and the tier's next batch in the pass waits behind it, where it
    would take the tier's `applying_key` and leave the first batch's rows with no claim to
    wait for them."""
    repo = _Uploads([_module_b(), _module_b()], rows={"b/y.go"})
    down = BackendUnavailableError("ClickHouse is unavailable")
    monkeypatch.setattr(scip_apply, "_publish", publish := AsyncMock(side_effect=down))
    repo.set_states = AsyncMock(side_effect=TimeoutError("insert timed out"))  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    assert (result.batches_failed, result.batches_applied, repo.statuses) == (1, 0, [])
    assert repo.applying == {"scip_commit_go_applying": "b0"} and publish.await_count == 1


# the commit of a delayed upload, older than the watermark's
OLDER = "a" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["parts-expired", "record-expired", "mark-ended", "unmarked"])
async def test_a_later_batch_marks_the_rows_of_an_expired_one_the_key_names_before_it_moves(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """A delayed upload from an older commit applies `a.ts` and its move finds the fence
    held: the tier's `applying_key` names it, with its commit, and a retry keeps the
    version it named it at. Its parts expire, or its record, before a native pass runs,
    and the next upload changes only `other.ts`: no pass applies the first batch again,
    and the list of its files went with its parts. The later batch marks stale each file
    of the tier with a row written since the key named the first, from the servers' clock
    margin before, before it names itself: its move leaves `a.ts`, whose edges are the
    older commit's, reading stale, and `near.ts`, written within the margin, too; `old.ts`,
    written before, is not marked. A file whose mark the first batch ended, its rows
    unchanged, is marked first. Recorded applied, it gives the key up. When the marks do
    not land it stays pending, and the key names the first batch still."""
    older = ScipDelta(commit=OLDER, files=[ScipFile(path="a.ts", symbols=[_SYM])])
    later = ScipDelta(commit=C, files=[ScipFile(path="other.ts", symbols=[_SYM])])
    rows = {"a.ts", "near.ts", "old.ts", "other.ts"}
    repo = _Uploads([older, later], "typescript", rows=rows, written=[])
    repo.refusals = [FenceUnavailableError("still settling", kind="busy")] * 2
    for _ in range(2):  # held, and its retry held again
        first = await _run(monkeypatch, repo)
        assert (first.batches_held, first.batches_applied, repo.statuses) == (1, 0, [])
    named_at = repo.named_at["scip_commit_ts_applying"]
    assert (_commit_named(repo, "ts"), named_at) == (OLDER, 10**18 + _TEN_MINUTES)
    minute = 60 * 10**9
    repo.rows_at = {"a.ts": named_at + 5, "near.ts": named_at - minute, "old.ts": 1}
    del repo.payloads["b0"]  # the next poll finds the later batch alone
    if named == "record-expired":
        repo.gone.add("b0")
    elif named == "mark-ended":
        repo.marks_at = {"ended.ts": named_at + 5, "before.ts": 1}
    elif named == "unmarked":
        repo.set_states = AsyncMock(side_effect=TimeoutError("insert timed out"))  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    if named == "unmarked":
        assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
        assert repo.applying == {"scip_commit_ts_applying": "b0"} and repo.writes == []
        return
    marks = {"scip_stale:typescript:a.ts": OLDER, "scip_stale:typescript:near.ts": OLDER}
    ended = [("marks", {"scip_stale:typescript:ended.ts": OLDER})] if named == "mark-ended" else []
    assert repo.writes == [*ended, ("marks", marks), ("scip_commit_ts", C)]
    assert repo.applying == {"scip_commit_ts_applying": ""} and repo.statuses == ["b1 applied"]


@pytest.mark.asyncio
async def test_a_batch_ahead_of_the_one_the_key_names_marks_its_rows_and_both_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b0`, of several parts, was uploaded before `b1`, of one: `b1` completes first,
    names itself under the tier's `applying_key`, and a held fence stops its move. Once
    `b0` completes the poll puts it first. It marks the files `b1` wrote stale, names
    itself and moves; `b1` then applies again, its delta ends the mark of the file it
    lists, and it moves: neither waits for the other's parts to expire."""
    ahead = ScipDelta(commit=C, files=[ScipFile(path="b.ts", symbols=[_SYM])])
    named = ScipDelta(commit=C, files=[ScipFile(path="c.ts", symbols=[_SYM])])
    repo = _Uploads([ahead, named], "typescript", rows={"b.ts", "c.ts"}, written=[])
    parts = repo.payloads.pop("b0")  # its last part has not arrived
    repo.refusals = [FenceUnavailableError("still settling", kind="busy")]
    first = await _run(monkeypatch, repo)
    assert (first.batches_held, repo.applying) == (1, {"scip_commit_ts_applying": "b1"})
    repo.rows_at = {"c.ts": repo.named_at["scip_commit_ts_applying"] + 1}
    repo.payloads = {"b0": parts, **repo.payloads}
    result = await _run(monkeypatch, repo)
    assert (result.batches_applied, result.batches_held, result.errors) == (2, 0, [])
    assert repo.statuses == ["b0 applied", "b1 applied"]
    assert repo.writes[0] == ("marks", {"scip_stale:typescript:c.ts": C})
    assert repo.marks == {"scip_stale:typescript:c.ts": ""}  # `b1`'s apply ended it
    assert repo.applying == {"scip_commit_ts_applying": ""}


@pytest.mark.asyncio
async def test_a_batch_that_names_itself_again_after_a_later_one_dates_its_rows_from_its_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b1`, from an older commit, applies `a.ts`, and a held fence stops its move. `b0`,
    uploaded first and complete only now, comes first in the poll: it marks `a.ts`, moves
    and gives the key up. `b1` then names itself again, ten minutes on: its apply writes
    no new row for `a.ts`, whose rows are its own, ends the mark, and a held fence stops
    its move again. Once its parts expired the next upload marks the files with rows
    written since `b1` was uploaded, which the key holds beside its ID, so `a.ts` stays
    stale though its rows precede the key's latest version."""
    ahead = ScipDelta(commit=C, files=[ScipFile(path="b.ts", symbols=[_SYM])])
    late = ScipDelta(commit=OLDER, files=[ScipFile(path="a.ts", symbols=[_SYM])])
    repo = _Uploads([ahead, late], "typescript", rows={"a.ts", "b.ts"}, written=[])
    repo.uploaded = {"b1": datetime(2001, 9, 9, 1, 46, 40)}  # 10**18 ns, before its key
    parts = repo.payloads.pop("b0")  # its last part has not arrived
    busy = FenceUnavailableError("still settling", kind="busy")
    repo.refusals = [busy, None, busy]
    await _run(monkeypatch, repo)
    first = repo.named_at["scip_commit_ts_applying"]
    repo.rows_at = {"a.ts": first + 1}
    repo.payloads = {"b0": parts, **repo.payloads}
    second = await _run(monkeypatch, repo)
    assert (second.batches_applied, second.batches_held, repo.statuses) == (1, 1, ["b0 applied"])
    assert repo.applying == {"scip_commit_ts_applying": "b1"}
    assert repo.named_at["scip_commit_ts_applying"] - first > 60 * 10**9  # past the margin
    assert repo.marks == {"scip_stale:typescript:a.ts": ""}  # its own apply ended it
    repo.payloads = {
        "b2": ScipDelta(commit=C, files=[ScipFile(path="b.ts", symbols=[_SYM])]).model_dump_json()
    }
    repo.commits["b2"] = C
    assert (await _run(monkeypatch, repo)).batches_applied == 1
    assert repo.marks["scip_stale:typescript:a.ts"] == OLDER


@pytest.mark.asyncio
async def test_an_applied_batch_whose_record_expired_leaves_no_later_build_a_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch gives its tier's `applying_key` up once it is recorded applied: 30 days
    on, when its record is gone, a native pass's claim and the next upload find no batch
    whose move is owed. Neither marks the file it wrote, and the claim keeps the
    watermark."""
    repo = _Uploads(
        [ScipDelta(commit=C, files=[ScipFile(path="a.ts", symbols=[_SYM])])],
        "typescript",
        rows={"a.ts"},
        written=[],
    )
    assert (await _run(monkeypatch, repo)).batches_applied == 1
    assert repo.applying == {"scip_commit_ts_applying": ""}
    repo.gone.add("b0")
    repo.rows_at = {"a.ts": repo.clock + 1}
    repo.payloads, repo.commits = (
        {
            "b1": ScipDelta(
                commit=C, files=[ScipFile(path="b.ts", symbols=[_SYM])]
            ).model_dump_json()
        },
        {"b1": C},
    )
    async with entry_lock.tier_rows("scip_commit_ts", "o", "n"):
        await entry_lock.claim_tier_rows(repo, "o", "n")  # type: ignore[arg-type]
    assert (await _run(monkeypatch, repo)).batches_applied == 1
    assert repo.writes == [("scip_commit_ts", C), ("scip_commit_ts", C)] and repo.marks == {}


@pytest.mark.asyncio
async def test_a_go_batch_stamps_the_watermark_with_the_second_before_its_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fast tier stamps a Go row it inserts after the batch took the fence in that
    second or later (`insert_rows`), so the row reads newer than the watermark, however
    long the reads and the marks in the fence take."""
    now = [datetime(2026, 12, 1, 12, 0, 5)]
    repo = _Uploads([_module_b()], rows={"a/x.go"})

    def clock() -> datetime:
        repo.calls.append(("clock", repo.fenced))
        return now[0]

    monkeypatch.setattr(scip_apply, "naive_utc_now_seconds", clock)
    read = repo.paths_written_after

    async def slow_read(*args: Any, **kw: Any) -> list[str]:
        now[0] += timedelta(seconds=3)
        return await read(*args, **kw)

    repo.paths_written_after = slow_read  # type: ignore[method-assign]
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes[-1] == ("scip_commit_go", C)
    # the fence taken in 12:00:08: a host whose clock is up to a second behind stamps a
    # row it inserts after the fence 12:00:07 or later
    assert repo.stamps == [datetime(2026, 12, 1, 12, 0, 6)]
    assert [c for c in repo.calls if c[0] in ("clock", "read")] == [
        ("clock", True),  # the fence first taken and given up, in 12:00:05
        ("read", False),
        ("clock", True),
        ("read", True),
    ]
    # the read in the fence, of the rows inserted after 12:00:05 by a clock a second behind
    assert repo.pages == [("", None), ("", datetime(2026, 12, 1, 12, 0, 3))]


@pytest.mark.asyncio
async def test_a_go_batch_marks_in_its_fence_a_row_that_landed_after_its_first_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first read runs outside the fence, so a Go row can land after it; its insert
    took the fence after the batch first gave it up, and so stamped it after that. The
    read in the fence returns only those rows, and the watermark moves only after it."""
    repo = _Uploads([_module_b()], rows={"a/x.go", "a/late.go"}, written=["a/x.go"])
    repo.late = ["a/late.go"]
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.rowed_reads == [(["a/x.go"], False), (["a/late.go"], True)]
    assert repo.writes == [
        ("marks", {"scip_stale:go:a/x.go": C}),
        ("marks", {"scip_stale:go:a/late.go": C}),
        ("scip_commit_go", C),
    ]
    in_fence = repo.calls[repo.calls.index(("read", True)) :]
    assert all(held for _, held in in_fence) and ("scip_commit_go", True) in in_fence


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        FenceUnavailableError("a previous leased write is still settling", kind="busy"),
        LeaseUnavailable("the lease store did not answer"),
    ],
)
@pytest.mark.parametrize("take", [0, 1], ids=["before-its-reads", "for-its-watermark"])
async def test_a_go_batch_that_cannot_take_its_fence_stays_pending_and_holds_back_the_next(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception, take: int
) -> None:
    """A fast-tier insert the server has not answered keeps the fence until it can no
    longer land. The batch neither fails nor moves the watermark, and the namespace's
    later batch waits behind it: applied first, it would let the older one move the
    watermark back past it on the next pass."""
    later = ScipDelta(commit="d" * 40, files=[ScipFile(path="b/y.go")])
    repo = _Uploads([_module_b(), later], rows={"a/x.go"})
    repo.refusals = [*[None] * take, refusal]
    result = await _run(monkeypatch, repo)
    assert not result.errors
    assert (result.batches_applied, result.batches_failed, result.batches_held) == (0, 0, 1)
    assert repo.statuses == []
    assert ("scip_commit_go", C) not in repo.writes


_OVERRUN = BackendUnavailableError(
    "the fenced write exceeded its deadline; retry shortly", operation="leased_write"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "held"),
    [(_OVERRUN, True), (BackendUnavailableError("ClickHouse is unavailable"), False)],
    ids=["fence-deadline", "clickhouse"],
)
async def test_a_go_batch_whose_work_overruns_its_fence_stays_pending(
    monkeypatch: pytest.MonkeyPatch, error: Exception, held: bool
) -> None:
    """At its deadline the fence cuts the work it admitted, here the read of the rows
    stamped since the batch first took it, and raises. The batch stays pending, as for a
    busy fence, and the next pass applies it again; another failure fails it."""
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    read = repo.paths_written_after

    async def cut(*a: Any, since: datetime | None = None, **kw: Any) -> list[str]:
        if since is not None:
            raise error
        return await read(*a, since=since, **kw)

    repo.paths_written_after = cut  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    assert (result.batches_held, result.batches_failed) == ((1, 0) if held else (0, 1))
    assert repo.statuses == ([] if held else ["b0 failed"])
    assert ("scip_commit_go", C) not in repo.writes


_LATE = LateSendError("rmt carry: a write to code_index_state reached the server too late")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cut", "error", "moved"),
    [("watermark", _OVERRUN, False), ("watermark", _LATE, False), ("applied", _OVERRUN, True)],
    ids=["watermark-deadline", "watermark-late-send", "applied-record-deadline"],
)
async def test_a_go_batch_whose_last_writes_the_fence_cuts_stays_pending(
    monkeypatch: pytest.MonkeyPatch, cut: str, error: Exception, moved: bool
) -> None:
    """The fence's deadline cuts the watermark's write, or refuses it for starting past
    the fence's send deadline, or cuts the record of the batch applied after the
    watermark moved. The batch never reads applied with its watermark unmoved: it stays
    pending, and the next pass applies it again."""
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    set_state, upsert = repo.set_state, repo.upsert_scip_batch

    async def cut_watermark(org: str, ns: str, key: str, *a: Any, **kw: Any) -> None:
        if cut == "watermark" and key == "scip_commit_go":
            raise error
        await set_state(org, ns, key, *a, **kw)

    async def cut_applied(org: str, ns: str, batch_id: str, **kw: Any) -> None:
        if cut == "applied" and kw["status"] == "applied":
            raise error
        await upsert(org, ns, batch_id, **kw)

    repo.set_state = cut_watermark  # type: ignore[method-assign]
    repo.upsert_scip_batch = cut_applied  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    assert (result.batches_held, result.batches_failed) == (1, 0)
    assert repo.statuses == []
    assert (("scip_commit_go", C) in repo.writes) == moved


@pytest.mark.asyncio
async def test_a_failed_mark_leaves_the_batch_pending_and_keeps_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch's marks do not land, and nor do the ones that would keep its files stale
    once it failed (`_keep_stale`): it stays pending with its watermark unmoved, so a
    native pass's claim waits for it and the next pass applies it again."""
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    repo.set_states = AsyncMock(side_effect=TimeoutError("insert timed out"))  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    assert result.batches_failed == 1 and "BatchUnmarked" in result.errors[0]
    assert repo.statuses == [] and repo.writes == []


@pytest.mark.asyncio
async def test_a_held_go_batch_holds_back_no_other_tiers_batch_the_pass_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only `scip_commit_go` can move back past a held Go batch: the namespace's C++
    batch the pass read behind it applies in the same pass. A batch past the pass's
    per-namespace limit waits for a later pass, held batches ahead of it or not."""
    repo = _Uploads([_module_b(), ScipDelta(commit=C)], rows={"a/x.go"})
    repo.producers = ["go", "scip-clang"]
    repo.refusals = [FenceUnavailableError("busy", kind="busy")]
    result = await _run(monkeypatch, repo)
    assert (result.batches_applied, result.batches_held) == (1, 1)
    assert repo.statuses == ["b1 applied"]
    assert repo.writes[-1] == ("scip_commit", C)


@pytest.mark.asyncio
async def test_a_go_batch_reads_the_files_to_mark_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first upload, or one after the watermark was cleared, finds every live Go file
    newer than it: the batch reads them in path order, each page past the last path of
    the one before, and marks the files of each page before it reads the next."""
    written = [f"a/{i}.go" for i in range(5)]
    repo = _Uploads([_module_b()], rows={*written, "b/y.go"}, written=[*written, "b/y.go"])
    monkeypatch.setattr(scip_apply, "MARKS_PAGE", 2)
    assert not (await _run(monkeypatch, repo)).errors
    # a full page may be the last: the read past it finds nothing
    assert [after for after, since in repo.pages if since is None] == [
        "",
        "a/1.go",
        "a/3.go",
        "b/y.go",
    ]
    assert repo.writes == [
        ("marks", {"scip_stale:go:a/0.go": C, "scip_stale:go:a/1.go": C}),
        ("marks", {"scip_stale:go:a/2.go": C, "scip_stale:go:a/3.go": C}),
        ("marks", {"scip_stale:go:a/4.go": C}),  # its page also holds the batch's b/y.go
        ("scip_commit_go", C),
    ]
    # the marks in force are read for the files each page would mark, not for every file
    assert [r for r in repo.mark_reads if r is not None] == [
        ["a/0.go", "a/1.go"],
        ["a/2.go", "a/3.go"],
        ["a/4.go"],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["go", "scip-clang"])
async def test_a_batch_stays_pending_while_a_native_pass_of_its_tier_writes_the_entry(
    monkeypatch: pytest.MonkeyPatch, producer: str
) -> None:
    """A native pass of the batch's tier applied to the entry and has not ended its run
    (`entry_lock.tier_rows`): the batch applies nothing and moves no watermark, and the
    namespace's next batch of the tier waits behind it."""
    repo = _Uploads([_module_b(), _module_b()], producer, rows={"a/x.go", "b/y.go"})
    async with entry_lock.tier_rows(watermark_key_for(producer), "o", "n"):
        await entry_lock.claim_tier_rows(repo, "o", "n")  # type: ignore[arg-type]
        result = await _run(monkeypatch, repo)
    assert (result.batches_applied, result.batches_held, result.errors) == (0, 1, [])
    assert scip_delta._apply_files.await_count == 0  # type: ignore[attr-defined]
    assert repo.writes == [] and repo.statuses == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "store", ["memory", pytest.param("lease store", marks=pytest.mark.rows_lease)]
)
async def test_a_batch_holds_its_tier_from_its_apply_through_its_move(
    monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    """A native pass that applied between the batch's apply and its move would leave its
    older compiler rows under the batch's watermark: a pass's first apply waits at both,
    and goes on once the batch is done. The pass runs in a context of its own and, with
    the lease store, holds the rows only through its lock table, as on another host."""
    from tests.unit.claims_fake import FakeLockTable

    table = FakeLockTable()
    if store == "lease store":
        monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    monkeypatch.setattr(entry_lock, "_POLL_S", 0.01)
    repo = _Uploads([_module_b()], rows={"b/y.go"})
    native: list[asyncio.Future[None]] = []

    def native_pass_applies() -> None:
        async def run() -> None:
            async with entry_lock.tier_rows("scip_commit_go", "o", "n"):
                await entry_lock.claim_tier_rows(repo, "o", "n")  # type: ignore[arg-type]

        native.append(asyncio.create_task(run(), context=contextvars.Context()))

    async def applied(*_: Any, **__: Any) -> None:
        native_pass_applies()
        await asyncio.sleep(0.05)
        assert not native[-1].done()

    set_state = repo.set_state

    async def moved(org: str, ns: str, key: str, value: str, *a: Any, **kw: Any) -> None:
        if key == "scip_commit_go":
            native_pass_applies()
            await asyncio.sleep(0.05)
            assert not native[-1].done()
        await set_state(org, ns, key, value, *a, **kw)

    monkeypatch.setattr(repo, "set_state", moved)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(scip_delta, "_apply_files", applied)
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    assert result.batches_applied == 1 and len(native) == 2
    await asyncio.wait_for(asyncio.gather(*native), timeout=1)
    if store == "lease store":  # each took the rows as a holder of its own, then gave them up
        takes = {p["me"] for sql, p in table.statements if sql.startswith("INSERT")}
        assert len(takes) == 3 and table.keys == {}


@pytest.mark.asyncio
async def test_a_native_pass_that_read_its_watermark_before_a_batch_published_applies_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native pass read the watermark, then a batch of its tier applied and moved it
    while the pass built, one whose files' bytes the pass's build holds too (an alias of an
    unchanged caller moved). The pass's apply would put its older edges back under the
    batch's watermark, with no mark, as the bytes tie: it finds the batch's row and applies
    nothing."""
    from server.code.app.index import compiler_tier
    from tests.unit.code_fixtures import repo_config

    repo = _Uploads([_module_b()], rows={"b/y.go"})
    moves: list[str] = []
    set_state, state_entry = repo.set_state, repo.get_state_entry

    async def moved(org: str, ns: str, key: str, value: str, *a: Any, **kw: Any) -> None:
        moves.append(key)
        await set_state(org, ns, key, value, *a, **kw)

    async def entry(org: str, ns: str, key: str) -> dict[str, Any] | None:
        if key.endswith("_applying"):
            return await state_entry(org, ns, key)
        return {"value": C, "detail": "", "updated_at": FOUND_AT, "version": 1 + moves.count(key)}

    monkeypatch.setattr(repo, "set_state", moved)
    monkeypatch.setattr(repo, "get_state_entry", entry)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(scip_delta, "_apply_files", files := AsyncMock())
    async with entry_lock.tier_rows("scip_commit_go", "o", "n"):
        cfg = repo_config(org="o", namespace="n")
        await compiler_tier.read_watermark(repo, cfg, "scip_commit_go")  # type: ignore[arg-type]
        result = scip_apply.CodeScipApplyResult()
        # while the pass builds, in a task of its own, outside the pass's claim
        await asyncio.create_task(scip_apply._run(result), context=contextvars.Context())
        assert result.batches_applied == 1
        # named before its apply, and the name given up once it is recorded applied
        assert moves == ["scip_commit_go_applying", "scip_commit_go", "scip_commit_go_applying"]
        assert files.await_count == 1
        with pytest.raises(entry_lock.BuildSuperseded):
            await scip_delta.apply_delta(repo, "o", "n", _module_b(), tier="go")  # type: ignore[arg-type]
    assert files.await_count == 1  # the pass applied nothing


@pytest.mark.asyncio
async def test_a_native_pass_s_apply_claims_its_tiers_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """`apply_delta` in a native pass's run takes the claim (`entry_lock.tier_rows`)."""
    repo = _Uploads([], rows={"b/y.go"})
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    async with entry_lock.tier_rows("scip_commit_go", "o", "n"):
        await scip_delta.apply_delta(repo, "o", "n", _module_b(), tier="go")  # type: ignore[arg-type]
        with pytest.raises(entry_lock.EntryLockHeld):
            async with entry_lock.batch_held("go", "o", "n"):
                pass


@pytest.mark.asyncio
async def test_an_abbreviated_commit_is_spelled_out_or_waits_for_a_mirror_read_that_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delta's commit and base take the full ids the mirror here holds, and one it lacks
    stays as the upload spelled it. A read of the mirror that fails says nothing of either,
    so the batch waits (`OrderUnread`). A delta that names both whole reads no mirror."""
    from server.code.app.index import gitrepo, scip_delta
    from server.code.app.index.scip_delta import OrderUnread, ScipDelta

    answer: Any = ("/mirror", ["a" * 40, ""])

    async def here(_org: str, _ns: str, *commits: str) -> Any:
        assert commits == ("a" * 12, "b" * 12)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(scip_delta, "_commits_here", here)
    delta = ScipDelta(commit="a" * 12, base="b" * 12)
    await scip_delta.spell_out("o", "n", delta)
    assert (delta.commit, delta.base) == ("a" * 40, "b" * 12)
    answer = gitrepo.GitError("git cat-file timed out")
    with pytest.raises(OrderUnread):
        await scip_delta.spell_out("o", "n", ScipDelta(commit="a" * 12, base="b" * 12))
    whole = ScipDelta(commit="a" * 40, base="b" * 40)
    await scip_delta.spell_out("o", "n", whole)
    assert (whole.commit, whole.base) == ("a" * 40, "b" * 40)


def test_a_move_is_its_batch_s_by_either_spelling_of_the_commit() -> None:
    """An attempt named its batch under the tier's key by a 12-character id, and a later one,
    whose mirror fetched the commit, moved the watermark to the full id: the move is that
    batch's, so a key whose give-up failed reads no file stale. Other parts, another batch
    and another commit are not its own."""
    detail = moved_detail("batch", "parts")
    for value, commit in (("a" * 40, "a" * 12), ("a" * 12, "a" * 40), ("a" * 40, "a" * 40)):
        entry = {"value": value, "detail": detail}
        assert moved_by(entry, commit, "batch", "parts")
        assert not moved_by(entry, commit, "batch", "others")
        assert not moved_by(entry, commit, "another", "parts")
        assert not moved_by(entry, "b" * 12, "batch", "parts")
    assert not moved_by({"value": "", "detail": detail}, "a" * 40, "batch", "parts")
