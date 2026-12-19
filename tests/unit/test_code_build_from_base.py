"""The build from a base: what the copy refuses and what it leaves behind.

Each test here belongs to one finding of the fix round on the branch built from a base:
the base's states the copy must not take rows from, the tombstone the heal leaves when a
path's tries are spent, the discard a give-up leaves, the paths the edge pass picks, the
entry leases the copy holds, and the rows it does not copy.
"""

from __future__ import annotations

import contextlib
import importlib
import json
from typing import Any

import pytest

from server.code.app.index import seed, seed_access, seed_state
from tests.unit.code_fixtures import repo_config
from tests.unit.head_rows import head_rows

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _same_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The readers of the two namespaces are compared in the tests that say so."""

    async def same(base: Any, cfg: Any) -> str:
        return ""

    monkeypatch.setattr(seed, "access_refusal", same)


_ORG = "o"


def _cfg(ns: str = "code-feat") -> Any:
    return repo_config(org=_ORG, namespace=ns, path_prefixes=("src/",))


def _hold(phase: str, ns: str = "code-feat", **body: Any) -> Any:
    """The seed document of `ns`, as a build left it in `phase`; the control state."""
    from server.core.control_state import control_state

    fake = control_state()
    fake.seed(_ORG, ns, phase=phase, **body)
    return fake


def _doc(ns: str = "code-feat") -> dict[str, Any]:
    """The seed document of `ns` as it stands, empty when it has none."""
    from server.core.control_state import control_state

    return control_state().doc(_ORG, ns)


class _Repo:
    """The state rows by namespace, and what it was asked to write."""

    def __init__(self, state: dict[str, dict[str, Any]] | None = None) -> None:
        self.state: dict[str, dict[str, Any]] = state or {}
        self.written: list[tuple[str, str, str, str]] = []
        self.discarded: list[str] = []
        self.discarded_marks: list[int | None] = []

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return self.state.get(ns, {})

    async def get_state(self, org: str, ns: str, key: str) -> str:
        row = self.state.get(ns, {}).get(key) or {}
        return str(row.get("value") or "")

    async def get_state_row(self, org: str, ns: str, key: str) -> tuple[str, int]:
        row = self.state.get(ns, {}).get(key) or {}
        return (str(row.get("value") or ""), int(row.get("version") or 0))

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.written.append((ns, key, value, detail))
        prior = self.state.setdefault(ns, {})
        version = 1 + max(
            (int(r.get("version") or 0) for r in prior.values() if isinstance(r, dict)),
            default=0,
        )
        prior[key] = {"value": value, "detail": detail, "version": version}

    async def rewrite_state(self, *args: Any, **kwargs: Any) -> None:
        await self.set_state(*args, **kwargs)

    async def seed_discard(self, org: str, ns: str, *, max_version: int | None = None) -> None:
        self.discarded.append(ns)
        self.discarded_marks.append(max_version)

    async def clear_state_if(
        self,
        org: str,
        ns: str,
        key: str,
        expect: str,
        expect_version: int | None = None,
        expect_detail: str | None = None,
    ) -> None:
        """The conditional clear: the empty value lands only while the row reads `expect`
        (and, when pinned, still carries the version and detail the caller wrote)."""
        await self.set_state_if(
            org,
            ns,
            key,
            expect,
            "",
            expect_version=expect_version,
            expect_detail=expect_detail,
        )

    async def next_state_version(self, org: str, ns: str, key: str) -> int:
        """The version a conditional write of `key` would take: what `set_state` gives."""
        return 1 + max(
            (
                int(r.get("version") or 0)
                for r in self.state.get(ns, {}).values()
                if isinstance(r, dict)
            ),
            default=0,
        )

    async def set_state_if(
        self,
        org: str,
        ns: str,
        key: str,
        expect: str,
        value: str,
        detail: str = "",
        expect_version: int | None = None,
        expect_detail: str | None = None,
        at_version: int | None = None,
    ) -> bool:
        """The conditional write: the row moves only while it still reads `expect`
        (and, when pinned, still carries the version and detail the caller read). With
        `at_version` the write names its own version and refuses once a newer row has
        landed above it."""
        row = self.state.get(ns, {}).get(key) or {}
        if str(row.get("value") or "") != expect:
            return False
        if expect_version is not None and int(row.get("version") or 0) != expect_version:
            return False
        if expect_detail is not None and str(row.get("detail") or "") != expect_detail:
            return False
        if at_version is not None:
            newest = max(
                (
                    int(r.get("version") or 0)
                    for r in self.state.get(ns, {}).values()
                    if isinstance(r, dict)
                ),
                default=0,
            )
            if at_version <= newest:
                return False
            self.written.append((ns, key, value, detail))
            self.state.setdefault(ns, {})[key] = {
                "value": value,
                "detail": detail,
                "version": at_version,
            }
            return True
        await self.set_state(org, ns, key, value, detail)
        return True

    async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
        return []

    async def seed_orphan_paths(self, org: str, ns: str) -> list[str]:
        return []

    async def seed_retire_chunks(self, org: str, ns: str, paths: list[str], **kw: Any) -> int:
        return 0

    async def seed_write_mark(self, org: str, ns: str) -> tuple[int, ...]:
        return (
            max(
                (
                    int(r.get("version") or 0)
                    for rows in self.state.values()
                    for r in rows.values()
                    if isinstance(r, dict)
                ),
                default=0,
            ),
        )

    async def file_identities(self, org: str, ns: str) -> dict[str, Any]:
        return {}

    async def file_versions(self, org: str, ns: str) -> dict[str, int]:
        return {}


async def test_a_base_between_its_commits_slices_is_refused() -> None:
    """`pass_stream` holds `commit_slice` from a commit's first slice write to its
    `git_head`; a copy taken then takes one commit's rows under another commit's head."""
    base, target = _cfg("code-main"), _cfg()
    repo = _Repo(
        {
            "code-main": {
                "git_head": {"value": "a" * 40},
                "commit_slice": {"value": "a" * 40 + "..b" * 1 + "c" * 39 + ":3"},
            }
        }
    )
    assert await seed.base_refusal(repo, base, target) == seed.MID_COMMIT


async def test_a_commit_slice_left_after_the_head_moved_is_not_a_commit_under_way() -> None:
    """A pass writes `git_head` and clears `commit_slice` after it; one that stopped between
    the two leaves a cursor whose base is not the head. It proves no commit is being
    written, so the base is a candidate (`branch_diff._published_heads` reads it the same
    way); a cursor on the head is."""
    base, target = _cfg("code-main"), _cfg()
    head, old = "b" * 40, "a" * 40
    stale = _Repo(
        {"code-main": {"git_head": {"value": head}, "commit_slice": {"value": f"{old}..{head}:1"}}}
    )
    live = _Repo(
        {
            "code-main": {
                "git_head": {"value": head},
                "commit_slice": {"value": f"{head}..{'c' * 40}:1"},
            }
        }
    )
    assert await seed.base_refusal(stale, base, target) == ""
    assert await seed.base_refusal(live, base, target) == seed.MID_COMMIT


async def test_a_copy_from_a_base_mid_commit_waits_for_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The base publishes its head at the end of its commit, so the branch waits
    (`busy`) instead of giving up on the base and building in full."""
    mod = importlib.import_module("server.code.app.index.entry_lock")
    erasing = importlib.import_module("server.code.app.index.erasing")

    @contextlib.asynccontextmanager
    async def _no_lock(org: str, ns: str, *, wait: bool):
        yield None

    async def _not_erasing(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(mod, "entry_lock", _no_lock)
    monkeypatch.setattr(erasing, "being_erased", _not_erasing)
    _hold(seed.COPY, base="code-main")
    base, target = _cfg("code-main"), _cfg()
    repo = _Repo(
        {
            "code-main": {
                "git_head": {"value": "a" * 40},
                "commit_slice": {"value": "a" * 40 + "..b" * 1 + "c" * 39 + ":3"},
            }
        }
    )
    assert await seed.copy(repo, target, base) == "busy"
    # An earlier try's rows are not left live under a branch that waits.
    assert repo.discarded == ["code-feat"]


async def test_choosing_a_base_mid_commit_waits_for_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The only candidate is mid-commit, which its next pass ends: the branch keeps choosing
    instead of settling for the full build, and a base that has no index still gives up."""
    repos = importlib.import_module("server.code.domain.index.repos")
    gitrepo = importlib.import_module("server.code.app.index.gitrepo")
    denylist = importlib.import_module("server.code.app.index.denylist")
    base, target = _cfg("code-main"), _cfg()

    async def _tree(git_dir: str, head: str) -> dict[str, str]:
        return {"a.py": "1"}

    async def _rules(*_: Any) -> Any:
        return ()

    class _Empty(_Repo):
        async def seed_target_rows(self, org: str, ns: str) -> int:
            return 0

    gave_up: list[str] = []

    async def _give_up(repo: Any, cfg: Any, why: str, **kw: Any) -> None:
        gave_up.append(why)

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: base)
    monkeypatch.setattr(gitrepo, "ls_tree_blobs", _tree)
    monkeypatch.setattr(denylist, "load_denylist", _rules)
    monkeypatch.setattr(seed, "_give_up", _give_up)
    settled = {"git_head": {"value": "a" * 40}}
    busy = _Empty(
        {
            "code-main": {
                **settled,
                "commit_slice": {"value": "a" * 40 + "..b" * 1 + "c" * 39 + ":3"},
            }
        }
    )
    detail = {"candidates": ["code-main"]}
    chosen = await seed._choose(busy, target, "b" * 40, detail)
    assert gave_up == []
    assert chosen == seed.WAITING
    assert await seed._choose(_Empty({"code-main": {}}), target, "b" * 40, detail) is None
    assert gave_up == ["code-main: it has no index yet"]


class _HealRepo(_Repo):
    """The manifest's live paths, tombstoned here, and the heal's batches."""

    def __init__(self, live: list[str]) -> None:
        super().__init__({})
        self.live = set(live)
        self.tombstoned: list[str] = []
        self.retired: list[tuple[str, bool]] = []
        self.owed: list[list[str]] = []
        self.attempted: list[str] = []
        self.chunk_retires: list[list[str]] = []

    async def seed_retire_chunks(self, org: str, ns: str, paths: list[str], **kw: Any) -> int:
        self.chunk_retires.append(list(paths))
        return 0


async def _heal_world(
    monkeypatch: pytest.MonkeyPatch, repo: _HealRepo, *, failing: set[str] | None = None
) -> None:
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")
    _hold(seed.HEAL, base="code-main", copy_mark=100)

    async def find_stale_paths(
        repo_: Any, git_dir: str, org: str, ns: str, head: str, *, unindexable: Any, **_kw: Any
    ) -> Any:
        stale = [p for p in sorted(repo.live) if p not in repo.tombstoned and p not in unindexable]
        missing = {
            p: "b" * 40 for p in sorted(repo.tombstoned) if p in repo.live and p not in unindexable
        }
        return reconcile.ReconcileResult(
            head=head, stale=stale, missing=missing, gone=[], tree_ok=True
        )

    async def heal_batch(
        repo_: Any, cfg: Any, head: str, paths: Any, owed: Any, result: Any, stop_after: Any
    ) -> tuple[list[str], dict[str, str]]:
        stale, missing, _gone = paths
        if stale:
            repo.attempted.extend(stale)  # attempted: what the ingest did with them
            for path in stale:
                if path in (failing or set()):
                    # The batch retires a failed file's payload in the call that wrote it.
                    await tombstone_file(repo_, cfg.org, cfg.namespace, path=path, keep_row=True)
            return list(stale), {}, 0
        if missing:
            return [], dict(missing), 0  # the backfill refused them
        return [], {}, 0

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **_kw: Any
    ) -> None:
        repo.retired.append((path, keep_row))
        repo.tombstoned.append(path)

    async def owe_dependents(repo_: Any, cfg: Any, owed: Any, paths: Any) -> None:
        repo.owed.append(list(paths))

    async def scope(cfg: Any, head: str) -> Any:
        return lambda path: True

    async def no_owed(repo_: Any, cfg: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(reconcile, "find_stale_paths", find_stale_paths)
    monkeypatch.setattr(reconcile, "owe_dependents", owe_dependents)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(seed, "_heal_batch", heal_batch)
    monkeypatch.setattr(seed, "_scope", scope)
    monkeypatch.setattr(seed, "_owed_record", no_owed)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())


async def test_a_crash_before_the_watermark_leaves_no_seed_armed() -> None:
    """The clear runs before `git_head` is written. Written first, a crash between the two
    left a namespace whose rows were built in full with the seed armed: the next ingest
    of every file it touches would read the base's namespace and re-chunk it (rule 4)."""
    from server.code.app.index import bootstrap

    class _Crashing(_Repo):
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            return (4, 4)

        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == "git_head":
                raise RuntimeError("the process died here")
            await super().set_state(org, ns, key, value, detail)

    _hold(
        seed.HEAL,
        base="code-main",
        carried_from="code-main",
        chunk_id_seed="code-main",
        copy_mark=41,
    )
    repo = _Crashing()
    with pytest.raises(RuntimeError, match="died here"):
        await bootstrap.finish_first_index(repo, _ORG, "code-feat", "c" * 40, total=3)
    assert _doc() == {"phase": "done", "base": "code-main", "at": _doc()["at"]}


async def test_a_finish_stopped_before_its_stamps_replays_without_writing_a_head(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A finish stopped before its stamps and embedding stage leaves no watermark, so a
    refresh does not mark the seed done; the next pass replays the unfinished work and
    writes the head last."""
    from server.code.app.index import bootstrap, id_seed

    head = "c" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=head)

    class _Finishing(_StateRepo):
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            return (4, 4)

    repo = _Finishing()
    real_stamps = bootstrap.record_backfill_stamps
    calls = {"n": 0}

    async def stamps(repo_: Any, org: str, ns: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("stopped before the stamps")
        await real_stamps(repo_, org, ns)

    monkeypatch.setattr(bootstrap, "record_backfill_stamps", stamps)
    with pytest.raises(RuntimeError, match="stopped before the stamps"):
        await bootstrap.finish_first_index(repo, _ORG, "code-feat", head, 4, seeded=True)
    assert "git_head" not in repo.state.get("code-feat", {})

    id_seed.reset()
    await id_seed.refresh(repo)
    assert _doc()["phase"] == seed.FINISH, "a refresh has no head to complete the finish at"

    monkeypatch.setattr(bootstrap, "record_backfill_stamps", real_stamps)
    await seed._finish(repo, _cfg(), head, "code-main")
    assert repo.state["code-feat"]["git_head"]["value"] == head
    assert repo.state["code-feat"]["extractor_stamp"]["value"]
    assert repo.state["code-feat"][bootstrap.STAGE_KEY]["value"] in ("ready", "embedding")
    assert _doc()["phase"] == seed_state.DONE
    id_seed.reset()


@pytest.mark.parametrize("stopped", ("stamps", "stage", "head"))
async def test_a_finish_stopped_before_its_later_writes_keeps_the_last_slice_cursor(
    monkeypatch: pytest.MonkeyPatch, stopped: str
) -> None:
    """The slice cursor is blanked only after the stamps, the stage and the watermark are
    written: a failure in any of them leaves the last slice's cursor, so the next pass
    retries the finish instead of treating the non-numeric cursor as zero and indexing
    every file again."""
    from server.code.app.index import bootstrap

    class _Stopping(_FinishRepo):
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            if stopped == "stage":
                raise RuntimeError(f"stopped at {stopped}")
            return await super().chunk_embed_coverage(org, ns)

        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if stopped == "head" and key == "git_head":
                raise RuntimeError(f"stopped at {stopped}")
            await super().set_state(org, ns, key, value, detail)

    if stopped == "stamps":

        async def stamps(*_a: Any, **_kw: Any) -> None:
            raise RuntimeError(f"stopped at {stopped}")

        monkeypatch.setattr(bootstrap, "record_backfill_stamps", stamps)

    repo = _Stopping({"code-feat": {bootstrap.CURSOR_KEY: {"value": "3"}}})
    with pytest.raises(RuntimeError, match=f"stopped at {stopped}"):
        await bootstrap.finish_first_index(repo, _ORG, "code-feat", "c" * 40, total=3)
    assert await repo.get_state(_ORG, "code-feat", bootstrap.CURSOR_KEY) == "3"
    assert "git_head" not in repo.state.get("code-feat", {})


async def test_a_rewind_during_the_finish_clears_its_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poller records FINISH for H1, writes the watermark, and a concurrent refresh
    rewinds the document to HEAL for H2 and clears the watermark. The completion must not
    accept that HEAL: it would publish a partial H2 index at H1. The finish stops, and the
    head it wrote is cleared — readers keep waiting on the newer build."""
    from server.code.app.index import bootstrap, seed_state

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})

    async def rewinding_finish(repo_: Any, org: str, ns: str, head: str, *_a: Any, **_k: Any):
        # the watermark of this finish lands, then the rewind takes the document
        await repo_.set_state(org, ns, "git_head", h1, detail="seeded")
        await seed_state.advance(org, ns, seed.HEAL, expect=(seed.FINISH,), head=h2)
        await repo_.set_state(org, ns, "git_head", "")
        return ("indexing", 0)

    monkeypatch.setattr(bootstrap, "finish_first_index", rewinding_finish)
    with pytest.raises(seed_state.SeedMoved, match="ended before it could complete"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert _doc()["phase"] == seed.HEAL, "the rewind keeps the document: readers wait"
    assert repo.state["code-feat"]["git_head"]["value"] == "", "the finish undid its own head"


async def test_a_give_up_resumed_after_a_second_pass_finished_a_build_stops() -> None:
    """A second pass can resume GIVING_UP, discard, settle and finish a full build while
    the first pass is paused after reserving the discard. Resuming the first pass must
    not clear the new head or tombstone the completed build: the reservation recheck
    stops it before the watermark and the discard."""
    head2 = "e" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo()
    state = {"second": False}

    async def second_pass() -> None:
        # the second pass resumes the reservation: discard, settle, finish a full build
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await repo.set_state(_ORG, "code-feat", "git_head", head2, detail="bootstrap")

    async def blank(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        await _Repo.set_state(repo, org, ns, key, value, detail)
        if key == "backfill_cursor:index" and not state["second"]:
            state["second"] = True
            await second_pass()

    repo.set_state = blank  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == [], "the first pass discards nothing a second pass ended"
    assert repo.state["code-feat"]["git_head"]["value"] == head2, "the new head stands"
    assert _doc()["phase"] == "done" and _doc().get("full") == "the base is no longer an index here"


async def test_a_delayed_finish_does_not_publish_over_a_completed_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause H1 after the reservation check, let a refresh finish H2 through DONE, then
    resume H1 at `finish_first_index`. The ownership recheck inside the publication stops
    it before the watermark: H1 writes no head over H2's and never accepts H2's DONE as
    its own success."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})

    async def delayed_finish(repo_: Any, org: str, ns: str, head: str, *_a: Any, **kw: Any):
        # the finish begins, the stamps write pauses it, and a refresh completes
        # another pass's full build at H2 through DONE while it is paused
        if hold := kw.get("hold_ownership"):
            await hold()
        doc = await seed_state.read(org, ns)
        await seed_state.advance(org, ns, seed.HEAL, expect=(seed.FINISH,), head=h2)
        await seed_state.advance(org, ns, seed.FINISH, expect=(seed.HEAL,), head=h2)
        await repo_.set_state(org, ns, "git_head", h2, detail="bootstrap")
        await seed_state.complete(org, ns, built_from=str(doc.body.get("base") or ""))
        # H1 resumes at the watermark write: the publication's recheck runs again
        if hold := kw.get("hold_ownership"):
            await hold()
        await repo_.set_state(org, ns, "git_head", head, detail="seeded")
        return ("ready", 0)

    monkeypatch.setattr(bootstrap, "finish_first_index", delayed_finish)
    with pytest.raises(seed_state.SeedMoved, match="rewound before it published"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    body = _doc()
    assert body["phase"] == seed_state.DONE, "the completed build keeps its document"
    assert body.get("built_from") == "code-main", "the delayed finish did not move the document"
    assert repo.state["code-feat"]["git_head"]["value"] == h2, "H2's watermark stands"
    assert not [w for w in repo.written if w[1] == "git_head" and w[2] == h1]


async def test_a_finish_after_the_watermark_refuses_another_finishs_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pause lands after the watermark: the completion's generation check refuses the
    DONE another finish wrote, and the delayed finish undoes only its own head — a newer
    finish's head is not its to clear."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})

    async def late_finish(repo_: Any, org: str, ns: str, head: str, *_a: Any, **kw: Any):
        if hold := kw.get("hold_ownership"):
            await hold()
        await repo_.set_state(org, ns, "git_head", head, detail="seeded")
        _, head_version = await repo_.get_state_row(org, ns, "git_head")
        # the completion pauses; another pass rewinds, finishes in full and completes
        await seed_state.advance(org, ns, seed.HEAL, expect=(seed.FINISH,), head=h2)
        await seed_state.advance(org, ns, seed.FINISH, expect=(seed.HEAL,), head=h2)
        await seed_state.complete(org, ns, built_from="code-main")
        return ("ready", head_version)

    monkeypatch.setattr(bootstrap, "finish_first_index", late_finish)
    with pytest.raises(seed_state.SeedMoved, match="ended before it could complete"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert _doc()["phase"] == seed_state.DONE, "the other finish's document stands"
    assert await repo.get_state(_ORG, "code-feat", "git_head") == "", (
        "the delayed finish undid its head"
    )


async def test_a_give_up_paused_in_the_watermark_read_keeps_the_new_head() -> None:
    """Pause the old discard inside `get_state`, after the reservation check. A second
    pass settles and finishes a full build meanwhile; returning the read to the old
    discard must not clear the newly published head nor discard its rows: the ownership
    recheck between the watermark read and its clear stops the discard."""
    head1, head2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo({"code-feat": {"git_head": {"value": head1, "detail": "seeded"}}})
    state = {"second": False}

    async def reading_get_state_row(org: str, ns: str, key: str) -> tuple[str, int]:
        row = await _Repo.get_state_row(repo, org, ns, key)
        if key == "git_head" and not state["second"]:
            state["second"] = True
            # the second pass settles this reservation and finishes a full build
            await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
            await repo.set_state(_ORG, "code-feat", "git_head", head2, detail="bootstrap")
        return row

    repo.get_state_row = reading_get_state_row  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == [], "the old discard takes no rows of the new build"
    assert repo.state["code-feat"]["git_head"]["value"] == head2, "the new head stands"
    assert _doc()["phase"] == "done"


async def test_a_give_up_paused_at_the_watermark_write_keeps_the_new_rows() -> None:
    """The pause lands inside the watermark clear itself: the clear lands, the second
    pass publishes, and the recheck before `seed_discard` stops the old discard from
    tombstoning the new build's rows — the whole discard is serialized with publication."""
    head1, head2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo({"code-feat": {"git_head": {"value": head1, "detail": "seeded"}}})
    state = {"second": False}

    import inspect

    if "clear_state_if" in inspect.getsource(seed._clear_watermark):
        # the CAS shape: the pause lands inside the conditional clear's write
        original = repo.clear_state_if

        async def writing_clear(
            org: str,
            ns: str,
            key: str,
            expect: str,
            expect_version: int | None = None,
            expect_detail: str | None = None,
        ) -> None:
            await original(org, ns, key, expect, expect_version, expect_detail)
            if key == "git_head" and not state["second"]:
                state["second"] = True
                await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
                await repo.set_state(_ORG, "code-feat", "git_head", head2, detail="bootstrap")

        repo.clear_state_if = writing_clear  # type: ignore[method-assign]
    else:
        # the check-then-write shape: the pause lands inside the clear's plain write
        original = repo.set_state

        async def writing_set_state(
            org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            await original(org, ns, key, value, detail)
            if key == "git_head" and not state["second"]:
                state["second"] = True
                await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
                await repo.set_state(_ORG, "code-feat", "git_head", head2, detail="bootstrap")

        repo.set_state = writing_set_state  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == [], "the old discard takes no rows of the new build"
    assert repo.state["code-feat"]["git_head"]["value"] == head2, "the new head stands"
    assert _doc()["phase"] == "done"


async def test_a_rewind_paused_at_its_clear_keeps_a_finished_builds_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rewind's watermark clear is another watermark read of the same class: pause it
    after the read, let a refresh settle the rewind and a full build finish meanwhile, and
    the resume must leave the new head. The clear rechecks the rewind it wrote, so the
    pass stops as partial and heals nothing over the finished build."""
    from server.code.app.index import id_seed

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _Repo({"code-feat": {"git_head": {"value": h1, "detail": "seeded"}}})
    state = {"settled": False}

    async def reading_get_state_row(org: str, ns: str, key: str) -> tuple[str, int]:
        row = await _Repo.get_state_row(repo, org, ns, key)
        if key == "git_head" and not state["settled"]:
            state["settled"] = True
            # the reader's refresh settles this rewind and a full build finishes at H2
            await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
            await repo.set_state(_ORG, "code-feat", "git_head", h2, detail="bootstrap")
        return row

    repo.get_state_row = reading_get_state_row  # type: ignore[method-assign]

    async def no_heal(*_a: Any, **_k: Any) -> int:
        raise AssertionError("the stopped rewind must not heal over the finished build")

    monkeypatch.setattr(seed, "_heal_phase", no_heal)
    id_seed.reset()
    out = await seed.build_step(_cfg(), repo, h2, result=None)
    assert out is not None and out.get("partial"), "the rewind stopped as a moved build"
    assert repo.state["code-feat"]["git_head"]["value"] == h2, "the finished build keeps its head"
    assert _doc()["phase"] == "done"
    id_seed.reset()


async def test_a_give_up_paused_at_its_drop_does_not_end_a_new_build() -> None:
    """Pause the old give-up inside `_drop_carried`, its last await before the
    settlement. A second pass settles this reservation and starts a full build during
    the pause; the resumed give-up must not settle that build's document to `done` —
    the settlement rechecks the reservation and keeps the generation the recheck read."""
    head1 = "c" * 40
    _hold(seed.HEAL, base="code-main", carried_from="code-main")
    repo = _Repo({"code-feat": {"git_head": {"value": head1, "detail": "seeded"}}})
    state = {"second": False}
    original = seed._drop_carried

    async def dropping_drop(repo_arg: Any, cfg_arg: Any, **kw: Any) -> None:
        if not state["second"]:
            state["second"] = True
            # the second pass settles this reservation and starts a full build
            await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
            await seed_state.advance(
                _ORG, "code-feat", seed.HEAL, expect=("done",), head="e" * 40, base="code-main"
            )
        await original(repo_arg, cfg_arg, **kw)

    seed._drop_carried = dropping_drop  # type: ignore[assignment]
    try:
        with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
            await seed._give_up(repo, _cfg(), "a full build is under way")
    finally:
        seed._drop_carried = original  # type: ignore[assignment]
    assert _doc()["phase"] == seed.HEAL, "the new build's document is not the old give-up's to end"
    assert _doc().get("phase") != "done", "the new build is not settled by the old give-up"


async def test_a_finish_undo_undoes_only_its_own_head_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The undo pins the version of the row THIS finish wrote (review round, thread
    4955603093, overturning the value-only undo): a later build that re-publishes the
    same head value wrote a newer row, and that row is not this finish's to clear —
    the same-value republish stands and its readers keep their watermark. The rewound
    document that settled meanwhile was never the undo's to touch."""
    from server.code.app.index import bootstrap

    h1 = "c" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})
    state = {"second": False}

    async def rewinding_finish(repo_: Any, org: str, ns: str, head: str, *_a: Any, **_k: Any):
        await repo_.set_state(org, ns, "git_head", h1, detail="seeded")
        await seed_state.advance(org, ns, seed.HEAL, expect=(seed.FINISH,), head=h1)
        return ("indexing", 0)

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # a newer build of the SAME head finishes: document settles, head re-published
        await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
        await repo.set_state(_ORG, "code-feat", "git_head", h1, detail="bootstrap")

    original = repo.clear_state_if

    async def clearing_clear(
        org: str,
        ns: str,
        key: str,
        expect: str,
        expect_version: int | None = None,
        expect_detail: str | None = None,
    ) -> None:
        if key == "git_head":
            await second_pass()
        await original(org, ns, key, expect, expect_version, expect_detail)

    repo.clear_state_if = clearing_clear  # type: ignore[method-assign]
    monkeypatch.setattr(bootstrap, "finish_first_index", rewinding_finish)
    with pytest.raises(seed_state.SeedMoved, match="ended before it could complete"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == h1, (
        "the re-published row is newer than the one this finish wrote: the undo's "
        "version pin leaves it standing"
    )
    assert _doc()["phase"] == seed_state.DONE, "the settled document is not the undo's to touch"


async def test_a_give_up_drop_clears_no_rows_of_a_new_build() -> None:
    """QA D5: pause the old give-up inside `_carry`'s first state-row write. A second
    pass settles this reservation, starts a full build and carries from the base again;
    the resumed drop must clear none of the new build's rows and clear no marker from
    its document: every write of the drop rechecks ownership and is a compare-and-set
    on the row it read, and the marker clear is pinned to the document the recheck read."""
    import inspect

    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main", carried_from="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "git_head": {"value": h1, "detail": "seeded"},
                "dependents_pending": {"value": '["a.rb"]'},
                "extractor_stamp:py": {"value": "v1"},
            }
        }
    )
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # the second pass settles this reservation and starts a full build, carrying again
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await seed_state.advance(
            _ORG, "code-feat", seed.HEAL, expect=("done",), head=h2, base="code-main"
        )
        await seed_state.note(_ORG, "code-feat", carried_from="code-main")
        await repo.set_state(_ORG, "code-feat", "dependents_pending", '["new.rb"]')

    if "hold_ownership" in inspect.getsource(seed._carry):
        original = repo.set_state_if

        async def dropping_write(
            org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
        ) -> bool:
            if key == "dependents_pending":
                await second_pass()  # the new row lands while this clear is in flight
            return await original(org, ns, key, expect, value, detail, **kw)

        repo.set_state_if = dropping_write  # type: ignore[method-assign]
    else:  # the unowned write: the pause lands inside the drop's first row write
        original = repo.set_state

        async def dropping_set_state(
            org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == "dependents_pending":
                await second_pass()
            await original(org, ns, key, value, detail)

        repo.set_state = dropping_set_state  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="lost the row it read"):
        await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert await repo.get_state(_ORG, "code-feat", "dependents_pending") == '["new.rb"]', (
        "the old drop clears no row of the new build"
    )
    assert await repo.get_state(_ORG, "code-feat", "extractor_stamp:py") == "v1"
    assert _doc()["phase"] == seed.HEAL
    assert _doc().get("carried_from") == "code-main", "the new build keeps its carried marker"


async def test_a_give_up_marker_clear_survives_a_note_that_only_moves_the_revision() -> None:
    """Guard (green before and after the reordering fix): a note that only moves the
    revision (same epoch, still `giving_up` — the recheck passes it) while the drop is
    paused at its last row write leaves the marker clear pinned to a stale generation,
    so the note writes nothing — and the give-up's own settle, which ends the document
    with no carried state, must still take the marker with it. The pin may lose a write
    to a document that moved; it must never leave the ended build holding a marker."""
    h1 = "c" * 40
    _hold(seed.HEAL, base="code-main", carried_from="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "git_head": {"value": h1, "detail": "seeded"},
                "dependents_pending": {"value": '["a.rb"]'},
            }
        }
    )
    state = {"moved": False}
    original = repo.set_state_if

    async def noting_write(
        org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
    ) -> bool:
        if key == "dependents_pending" and not state["moved"]:
            state["moved"] = True
            # a second pass notes a verdict: same epoch, still giving_up, newer revision
            await seed_state.note(_ORG, "code-feat", payload_empty={"a.rb": True})
        return await original(org, ns, key, expect, value, detail, **kw)

    repo.set_state_if = noting_write  # type: ignore[method-assign]
    await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert await repo.get_state(_ORG, "code-feat", "dependents_pending") == ""
    assert _doc().get("carried_from") in ("", None), (
        "the marker clear is pinned to the last recheck's generation, not the drop's start"
    )


async def test_a_give_up_drop_rechecks_ownership_after_reading_a_row() -> None:
    """The recheck must run between the row read and its compare-and-set, not before the
    read: pause the give-up inside the read of the row it is about to clear, let a second
    pass settle the reservation and carry a new build's row, and the resumed write must
    find the reservation gone — not clear the new row by matching its freshly read value."""
    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main", carried_from="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "git_head": {"value": h1, "detail": "seeded"},
                "dependents_pending": {"value": '["a.rb"]'},
            }
        }
    )
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await seed_state.advance(
            _ORG, "code-feat", seed.HEAL, expect=("done",), head=h2, base="code-main"
        )
        await seed_state.note(_ORG, "code-feat", carried_from="code-main")
        await repo.set_state(_ORG, "code-feat", "dependents_pending", '["new.rb"]')

    original = repo.get_state_row

    async def pausing_read(org: str, ns: str, key: str) -> tuple[str, int]:
        row = await original(org, ns, key)
        if key == "dependents_pending":
            await second_pass()  # the row is read; the reservation ends during the pause
        return row

    repo.get_state_row = pausing_read  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert await repo.get_state(_ORG, "code-feat", "dependents_pending") == '["new.rb"]', (
        "the stale drop clears no row of the resumed build"
    )
    assert _doc().get("carried_from") == "code-main"


async def test_a_same_value_row_survives_the_give_ups_drop() -> None:
    """QA D6: the drop's compare-and-set pins the row's VERSION, not only its value. A
    resumed build from the same base legitimately carries the same values; pause the
    stale drop inside its CAS — the row the resumed build just wrote has a newer version
    than the row this pass read, and a value match alone is not ownership."""
    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main", carried_from="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "git_head": {"value": h1, "detail": "seeded"},
                "dependents_pending": {"value": '["a.rb"]'},
            }
        }
    )
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await seed_state.advance(
            _ORG, "code-feat", seed.HEAL, expect=("done",), head=h2, base="code-main"
        )
        await seed_state.note(_ORG, "code-feat", carried_from="code-main")
        await repo.set_state(_ORG, "code-feat", "dependents_pending", '["a.rb"]')

    original = repo.set_state_if

    async def pausing_write(
        org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
    ) -> bool:
        if key == "dependents_pending":
            await second_pass()  # the same value lands while this CAS is in flight
        return await original(org, ns, key, expect, value, detail, **kw)

    repo.set_state_if = pausing_write  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="lost the row it read"):
        await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert await repo.get_state(_ORG, "code-feat", "dependents_pending") == '["a.rb"]', (
        "a same-value row the resumed build carried stands"
    )


async def test_a_same_value_cursor_survives_the_give_ups_blank() -> None:
    """QA D6, the cursor arm: a resumed build that re-enters at the same progress writes
    the same cursor value; the give-up's blank must not match it by value alone."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "git_head": {"value": h1, "detail": "seeded"},
                bootstrap.CURSOR_KEY: {"value": "slice:3"},
            }
        }
    )
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await seed_state.advance(
            _ORG, "code-feat", seed.HEAL, expect=("done",), head=h2, base="code-main"
        )
        await repo.set_state(_ORG, "code-feat", bootstrap.CURSOR_KEY, "slice:3")

    original = repo.set_state_if

    async def pausing_write(
        org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
    ) -> bool:
        if key == bootstrap.CURSOR_KEY:
            await second_pass()  # the same progress value lands while the blank waits
        return await original(org, ns, key, expect, value, detail, **kw)

    repo.set_state_if = pausing_write  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="lost the cursor it read"):
        await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert await repo.get_state(_ORG, "code-feat", bootstrap.CURSOR_KEY) == "slice:3", (
        "the resumed build's cursor stands at its own progress"
    )


async def test_a_finish_blanks_only_the_cursor_it_read() -> None:
    """QA D7: the head CAS landing does not make the slice cursor the finish's to blank.
    Pause inside the blank's CAS; a second pass rewinds (clearing the head), settles and
    writes its own cursor; the resumed blank is refused — the new build's cursor stands."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)

    class _Publishing(_StateRepo):
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            return (4, 4)

    repo = _Publishing({"code-feat": {bootstrap.CURSOR_KEY: {"value": "slice:3"}}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # the crash-recovery shape: a rewind clears the head, the new build re-enters
        await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.FINISH,), head=h2)
        await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
        await repo.clear_state_if(_ORG, "code-feat", "git_head", h1)
        await repo.set_state(_ORG, "code-feat", bootstrap.CURSOR_KEY, "slice:7")

    original = repo.set_state_if

    async def pausing_blank(
        org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
    ) -> bool:
        if key == bootstrap.CURSOR_KEY and value == "":
            await second_pass()  # the rewind and the new cursor land inside the blank
        return await original(org, ns, key, expect, value, detail, **kw)

    repo.set_state_if = pausing_blank  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="lost the cursor it read"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", bootstrap.CURSOR_KEY) == "slice:7", (
        "a landed head CAS blanks no other build's cursor"
    )
    assert await repo.get_state(_ORG, "code-feat", "git_head") == "", "the rewind stands"


async def test_a_leftover_discard_is_bounded_too() -> None:
    """QA R18 defect A: the CHOOSE-leftover give-up has no `copy_mark`, so the bound
    `copy_mark or None` discarded UNBOUNDED — a resumed give-up and a full build
    published between two tables still had its rows tombstoned by the old poller
    (thread 4955603083 survived for this arm). The leftover discard is bounded to the
    newest row that existed under the ownership recheck, never to None."""
    _hold(seed.CHOOSE, base="code-main")
    repo = _StateRepo({"code-feat": {"git_head": {"value": "c" * 40, "detail": "seeded"}}})
    await seed._give_up(repo, _cfg(), "the base left rows behind", leftover=True)
    assert repo.discarded_marks and repo.discarded_marks[0] is not None, (
        "a leftover give-up has no copy mark, but its discard still has a ceiling:"
        " the newest row that existed when ownership was last checked"
    )


async def test_a_finish_refuses_a_foreign_observed_document() -> None:
    """QA R18 defect B: the finish's first read is itself a pause window. H1 suspended
    inside `seed_state.read` returns H2's DEPENDENTS document (the rewind kept the
    epoch, the rev is newer); the generation pin matches that read's own generation and
    accepts it, and H1 replaces H2's build. The observed document must be provably this
    finish's own: its phase and head, not only its generation."""
    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.DEPENDENTS, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})
    state = {"second": True}

    async def second_pass() -> None:
        if not state["second"]:
            return
        state["second"] = False
        await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.DEPENDENTS,), head=h2)
        await seed_state.advance(_ORG, "code-feat", seed.EDGES, expect=(seed.HEAL,), head=h2)
        await seed_state.advance(_ORG, "code-feat", seed.DEPENDENTS, expect=(seed.EDGES,), head=h2)

    original = seed_state.read

    async def pausing_read(org: str, ns: str) -> Any:
        # the read itself pauses: it returns the document another build left standing
        await second_pass()
        return await original(org, ns)

    seed_state.read = pausing_read  # type: ignore[assignment]
    try:
        with pytest.raises(seed_state.SeedMoved, match="another build"):
            await seed._finish(repo, _cfg(), h1, "code-main")
    finally:
        seed_state.read = original  # type: ignore[assignment]
    doc = _doc()
    assert doc["phase"] == seed.DEPENDENTS and doc["head"] == h2, (
        "H2's reservation stands; the foreign finish published nothing over it"
    )


async def test_a_finish_undo_clears_no_same_detail_republish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QA R18 defect C: the undo pins the version the PUBLICATION returned — the version
    its own conditional write used — not a read after the publication returned. A
    same-head, SAME-detail `seeded` republish inside the pause before the completion
    lands a newer row: `expect_detail="seeded"` alone refuses only the `bootstrap`
    republish, so the pin must be the finish's own write version."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})
    state = {"second": False}

    async def publishing_finish(
        repo_: Any, org: str, ns: str, head: str, *_a: Any, **_k: Any
    ) -> tuple[str, int]:
        # the publication's own conditional write lands; then this pass pauses INSIDE
        # the publication, before any read of the row — the window defect C names
        await repo_.set_state_if(org, ns, "git_head", "", head, detail="seeded")
        landed, head_version = await repo_.get_state_row(org, ns, "git_head")
        if not state["second"]:
            state["second"] = True
            # a rewind clears the head, a full build finishes and republishes H1
            # itself, under the SAME `seeded` detail (the same-detail variant)
            await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.FINISH,), head=h2)
            await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
            await repo.clear_state_if(_ORG, "code-feat", "git_head", h1)
            await repo.set_state(_ORG, "code-feat", "git_head", h1, detail="seeded")
        return ("indexing", head_version)

    monkeypatch.setattr(bootstrap, "finish_first_index", publishing_finish)
    with pytest.raises(seed_state.SeedMoved, match="ended before it could complete"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == h1, (
        "the republish landed above the version this finish's write used: it stands"
    )
    assert _doc()["phase"] == seed_state.DONE


async def test_a_heal_retires_a_copied_row_the_head_tree_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review round's heal scenario: ten unchanged rows recorded their blob,
    a copied `src/legacy.py` recorded none, and its indexed commit cannot be diffed.
    The tree read SUCCEEDS and lists only the ten. The heal must retire the absent
    path — never treat the empty diff result as nothing owed and publish all eleven
    rows under the branch head."""
    import importlib
    from types import SimpleNamespace

    gitrepo = importlib.import_module("server.code.app.index.gitrepo")
    repos = importlib.import_module("server.code.domain.index.repos")
    embedder = importlib.import_module("server.embedding.embedder")
    head = "c" * 40
    tree = {f"src/f{i}.py": f"b{i}" for i in range(10)}
    rows = {p: (10, head, b) for p, b in tree.items()}
    rows["src/legacy.py"] = (10, "g" * 40, "")  # no blob, a commit Git cannot diff

    class _Rows(_Repo):
        async def file_identities(self, org: str, ns: str) -> list[tuple[str, str, str]]:
            return [(p, c, b) for p, (_v, c, b) in sorted(self.rows.items())]

        async def file_versions(self, org: str, ns: str) -> dict[str, int]:
            return {p: v for p, (v, _c, _b) in self.rows.items()}

    repo = _Rows({})
    repo.rows = rows
    repo.retired: list[tuple[str, bool]] = []
    _hold(seed.HEAL, base="code-main", copy_mark=100)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    async def ls_tree_blobs(git_dir: str, sha: str) -> dict[str, str]:
        return dict(tree)

    async def diff_files(git_dir: str, base: str, head_: str) -> list[Any]:
        raise RuntimeError("unknown commit")

    async def scope(cfg: Any, head_: str) -> Any:
        return lambda path: True

    async def no_owed(repo_: Any, cfg: Any) -> dict[str, Any]:
        return {}

    batches: list[list[str]] = []

    async def retiring_batch(
        repo_: Any, cfg_: Any, head_: str, paths: Any, owed_: Any, result_: Any, stop_: Any
    ) -> tuple[list[str], dict[str, str], int]:
        _stale, _missing, gone = paths
        batches.append(list(gone))
        for p in gone:  # the batch retires the gone paths' payloads
            rows.pop(p, None)
            repo.retired.append((p, False))
        raise seed_state.SeedMoved("stop the pass after the heal's batch")

    monkeypatch.setattr(gitrepo, "ls_tree_blobs", ls_tree_blobs)
    monkeypatch.setattr(gitrepo, "diff_files", diff_files)
    monkeypatch.setattr(seed, "_scope", scope)
    monkeypatch.setattr(seed, "_owed_record", no_owed)
    monkeypatch.setattr(seed, "_heal_batch", retiring_batch)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())

    progress = await seed.build_step(
        _cfg(),
        repo,
        head,
        result=SimpleNamespace(errors=[], new=[], updated=[], removed=[], skipped=0),
    )
    assert progress["partial"], "the pass stopped at the moved document"
    assert batches == [["src/legacy.py"]], (
        "a successful tree listing retires the copied row it lacks, failed diff or not"
    )
    assert repo.retired == [("src/legacy.py", False)], "the absent path's payload goes"
    assert all(key != "git_head" for (_ns, key, _v, _d) in repo.written), (
        "the branch never publishes a file the head tree no longer holds"
    )


async def test_a_seed_discard_tombstones_only_rows_the_copy_copied() -> None:
    """Thread 4955603083: pause the discard between two tables. A refresh resumes the
    give-up, settles it and publishes a full build; the poller then selects every live
    row of the NEXT table — including the new build's rows — and tombstones them. The
    discard is bounded to the copy's own rows: the version the copy landed at, recorded
    in the document the ownership recheck confirmed."""
    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main", copy_mark=7)
    repo = _StateRepo({"code-feat": {"git_head": {"value": h1, "detail": "seeded"}}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # the give-up resumes for the refresh: it settles, and a new build starts
        await seed._give_up(_StateRepo({}), _cfg(), "the base is no longer an index here")
        await seed_state.advance(
            _ORG, "code-feat", seed.HEAL, expect=(seed_state.DONE,), head=h2, base="code-main"
        )

    original = repo.seed_discard

    async def pausing_discard(org: str, ns: str, **kw: Any) -> int:
        await second_pass()  # the new build publishes while this discard is between tables
        return await original(org, ns, **kw)

    repo.seed_discard = pausing_discard  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert repo.discarded_marks == [7], (
        "the discard was bounded to the rows the copy copied, not the new build's"
    )


async def test_a_give_up_discards_its_own_heal_writes_above_the_copy_mark() -> None:
    """The review round's ceiling defect: with a copy mark of 7, HEAL wrote a file at version 8; the
    base went and the target became an empty tree. The discard bounded to `copy_mark`
    alone left version 8 live, and the full build — visiting only paths in the new
    tree — reported ready with the old file still present. The ceiling is the newest
    row that existed before the ownership recheck: the build's own post-copy writes go
    with the copy, and rows a later publication writes stay above it."""
    h1 = "c" * 40
    _hold(seed.HEAL, base="code-main", copy_mark=7)
    repo = _StateRepo({"code-feat": {"git_head": {"value": h1, "detail": "seeded"}}})

    async def marks(org: str, ns: str) -> tuple[int, ...]:
        # the copied tables hold rows to version 7; this build's own heal wrote at 8
        return (7, 8)

    repo.seed_write_mark = marks  # type: ignore[method-assign]
    await seed._give_up(repo, _cfg(), "the base is no longer an index here", expect=(seed.HEAL,))
    assert repo.discarded_marks == [8], (
        "the ceiling covers this build's own heal writes above the copy mark"
    )


async def test_a_finish_may_not_reserve_over_a_newer_builds_dependents_step() -> None:
    """Thread 4955603088: pause H1 at `file_identities`, before it reserves `finish`.
    A refresh rewinds to HEAL for H2 and reaches DEPENDENTS with H2's rows. H1 resumes:
    the reservation must refuse a document it never observed — accepting that phase
    would replace H2's build and publish its rows under H1."""
    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.DEPENDENTS, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # the branch moved: a rewind heals H2 and its dependents step runs on H2's rows
        await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.DEPENDENTS,), head=h2)
        await seed_state.advance(_ORG, "code-feat", seed.EDGES, expect=(seed.HEAL,), head=h2)
        await seed_state.advance(_ORG, "code-feat", seed.DEPENDENTS, expect=(seed.EDGES,), head=h2)

    original = repo.file_identities

    async def pausing_identities(org: str, ns: str) -> dict[str, Any]:
        await second_pass()  # H2's build reaches DEPENDENTS while H1 reads the identities
        return await original(org, ns)

    repo.file_identities = pausing_identities  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved):
        await seed._finish(repo, _cfg(), h1, "code-main")
    doc = _doc()
    assert doc["phase"] == seed.DEPENDENTS and doc["head"] == h2, (
        "the newer build's reservation stands; H1 published nothing over it"
    )


async def test_a_finish_undo_clears_no_later_publication_of_its_own_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thread 4955603093: after the rewind, a second pass republishes the SAME head H1
    (detail `bootstrap`). The delayed undo's clear pins the version AND the detail the
    original finish wrote, not only the commit: the later publication's row stands."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})
    state = {"second": False}

    async def rewinding_finish(repo_: Any, org: str, ns: str, head: str, *_a: Any, **_k: Any):
        # the publication lands H1's watermark, then this pass pauses inside the
        # completion — the window the review names
        await repo_.set_state(org, ns, "git_head", head, detail="seeded")
        if not state["second"]:
            state["second"] = True
            # a rewind clears the head, a full build finishes and republishes H1 itself
            await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.FINISH,), head=h2)
            await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
            await repo_.clear_state_if(_ORG, "code-feat", "git_head", h1)
            await repo_.set_state(_ORG, "code-feat", "git_head", h1, detail="bootstrap")
        return ("indexing", 0)

    monkeypatch.setattr(bootstrap, "finish_first_index", rewinding_finish)
    with pytest.raises(seed_state.SeedMoved, match="ended before it could complete"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == h1, (
        "the later publication of the same head survives the delayed undo"
    )
    assert _doc()["phase"] == seed_state.DONE


async def test_a_dropped_dependents_caller_takes_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thread 4955603098: the dependents step overflowed the queue and DROPPED a caller
    the EDGES pass will never revisit (its row is not newer than the copy mark, and the
    settled owed record no longer names it). The owed record must not be settled as if
    the step covered it: dropped work falls back to the full build, as a full queue does."""
    from types import SimpleNamespace

    import server.code.domain.index.repos as repos

    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    async def dropping_batch(
        repo_: Any, cfg_: Any, head_: str, paths: Any, owed_: Any, result_: Any, stop_: Any
    ) -> tuple[list[str], dict[str, str], int]:
        return ["src/a.py"], {}, 1  # the third caller was dropped

    monkeypatch.setattr(seed, "_heal_batch", dropping_batch)
    result = SimpleNamespace(errors=[], new=[], updated=[], removed=[], skipped=0)
    progress = await seed.build_step(_cfg(), repo, "c" * 40, result=result)
    assert progress is None, "dropped dependents work takes the full build"
    doc = _doc()
    assert doc["phase"] == seed_state.DONE and doc.get("full") == "the dependents queue is full", (
        "dropped dependents work falls back to the full build, like a full queue"
    )
    assert repo.discarded == ["code-feat"], "the copy goes with it"


async def test_a_truncated_history_scan_takes_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Threads 4958324352 and 4960389386: a capped commit walk visits only the commits
    inside `code_reconcile_max_commits`; the unchecked commits' paths were never compared,
    so a zero owed count was not nothing owed — the heal published copied rows under the
    new head. A truncated scan takes the full build before any batch or publication."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")

    repo = _HealRepo(["src/a.py", "src/legacy.py"])
    await _heal_world(monkeypatch, repo)

    async def truncated(*_a: Any, **_k: Any) -> Any:
        return reconcile.ReconcileResult(
            head="c" * 40, stale=[], missing={}, gone=[], tree_ok=True, truncated=True
        )

    batches: list[int] = []

    async def batch(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str], int]:
        batches.append(1)
        return [], {}, 0

    monkeypatch.setattr(reconcile, "find_stale_paths", truncated)
    monkeypatch.setattr(seed, "_heal_batch", batch)
    progress = await seed._heal_phase(repo, _cfg(), "c" * 40, {"base": "code-main"}, None, None)
    assert progress is None, "a truncated history scan takes the full build"
    assert batches == [], "no partial heal published over unchecked commits"
    assert _doc()["phase"] == seed_state.DONE and "truncated" in str(_doc().get("full") or "")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == "", "no head published"


async def test_a_stale_head_under_a_healing_build_is_repaired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor 4955597072: a rewind crashed between its advance to `heal` and its
    watermark clear. The next pass sees `heal` at the new head, skips the rewind, and
    would index under a head that still makes the branch readable while its rows are
    being healed. The pass repairs it: the stale head goes before any heal write."""
    from types import SimpleNamespace

    import server.code.domain.index.repos as repos

    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main", head=h2, copy_mark=5)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    repo = _StateRepo({"code-feat": {"git_head": {"value": h1, "detail": "seeded"}}})

    async def moving_heal(*_a: Any, **_k: Any) -> None:
        raise seed_state.SeedMoved("stop the pass after the repair")

    monkeypatch.setattr(seed, "_heal_phase", moving_heal)
    progress = await seed.build_step(
        _cfg(), repo, h2, result=SimpleNamespace(errors=[], new=[], updated=[], removed=[])
    )
    assert progress["partial"], "the pass stopped at the moved document"
    assert await repo.get_state(_ORG, "code-feat", "git_head") == "", (
        "a branch mid-heal is not readable at a stale head"
    )
    assert _doc()["phase"] == seed.HEAL, "the repair heals; it does not give up"


async def test_a_same_head_publication_drops_the_delayed_bootstrap_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor 4950952623: `build_step` returns None because the namespace reached `done`
    at the PLAN'S OWN head — another pass published exactly this head while the plan
    waited. The guard covers only a newer head today; the same-head fallthrough still
    runs `index_slice`, clears the inherited seed and rewrites copied chunks."""
    from types import SimpleNamespace

    import server.code.app.index.bootstrap as bootstrap
    import server.code.app.index.ingest_pass as ingest_pass

    head = "c" * 40
    _hold(seed_state.DONE, base="code-main", built_from="code-main", head=head)
    repo = _StateRepo({"code-feat": {"git_head": {"value": head, "detail": "seeded"}}})
    calls: list[str] = []

    async def slicing(*_a: Any, **_k: Any) -> dict[str, Any]:
        calls.append("slice")
        return {"done": 0, "total": 0, "stage": "indexing"}

    monkeypatch.setattr(bootstrap, "index_slice", slicing)
    plan = SimpleNamespace(cfg=_cfg(), repo=repo, head=head)
    await ingest_pass._bootstrap_leg(  # type: ignore[arg-type]
        plan,
        SimpleNamespace(new=[], updated=[], removed=[], skipped=0, errors=[]),  # type: ignore[arg-type]
        SimpleNamespace(stop_after=None),  # type: ignore[arg-type]
    )
    assert calls == [], "a published seeded branch is never rebuilt by a delayed plan"


async def test_a_give_up_cursor_clear_blanks_no_new_builds_cursor() -> None:
    """The sibling of the drop: the give-up's slice-cursor blank was a recheck then an
    unowned write. Pause inside the blank, let a second pass settle the reservation and
    start a full build that wrote its own cursor, and the resumed blank must move it
    not a row: the blank is a compare-and-set on the cursor the give-up read."""
    import inspect

    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "git_head": {"value": h1, "detail": "seeded"},
                bootstrap.CURSOR_KEY: {"value": "slice:3"},
            }
        }
    )
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await seed_state.advance(
            _ORG, "code-feat", seed.HEAL, expect=("done",), head=h2, base="code-main"
        )
        await repo.set_state(_ORG, "code-feat", bootstrap.CURSOR_KEY, "7")

    if "set_state_if" in inspect.getsource(seed._give_up):
        original = repo.set_state_if

        async def blanking_write(
            org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
        ) -> bool:
            if key == bootstrap.CURSOR_KEY:
                await second_pass()
            return await original(org, ns, key, expect, value, detail, **kw)

        repo.set_state_if = blanking_write  # type: ignore[method-assign]
        match = "lost the cursor it read"
    else:  # the recheck-then-write shape: the pause lands inside the blank
        original = repo.set_state

        async def blanking_set_state(
            org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == bootstrap.CURSOR_KEY and value == "":
                await second_pass()
            await original(org, ns, key, value, detail)

        repo.set_state = blanking_set_state  # type: ignore[method-assign]
        match = "ended the give-up"
    with pytest.raises(seed_state.SeedMoved, match=match):
        await seed._give_up(repo, _cfg(), "a full build is under way", expect=(seed.HEAL,))
    assert await repo.get_state(_ORG, "code-feat", bootstrap.CURSOR_KEY) == "7", (
        "the old give-up blanks no cursor of the resumed build"
    )


async def test_a_give_up_settles_only_the_document_its_recheck_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settlement's read is an await (QA D1): pause a second pass INSIDE it. The
    second pass settles this reservation and starts a full build during the read, so the
    read returns the new build's HEAL document; the settlement must stop, not pin to that
    unvalidated generation and end the new build mid-build."""
    head1 = "c" * 40
    _hold(seed.HEAL, base="code-main", carried_from="code-main")
    repo = _Repo({"code-feat": {"git_head": {"value": head1, "detail": "seeded"}}})
    state = {"armed": False, "second": False}
    original = seed_state.read
    real_remember = seed.id_seed.remember

    def arming_remember(org: str, ns: str, seed_value: Any) -> None:
        if ns == "code-feat" and seed_value == "":
            state["armed"] = True
        real_remember(org, ns, seed_value)

    async def reading_read(org: str, ns: str) -> Any:
        if state["armed"] and not state["second"]:
            state["armed"] = False
            state["second"] = True
            # the second pass settles this reservation and starts a full build
            await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
            await seed_state.advance(
                _ORG, "code-feat", seed.HEAL, expect=("done",), head="e" * 40, base="code-main"
            )
        return await original(org, ns)

    monkeypatch.setattr(seed.id_seed, "remember", arming_remember)
    monkeypatch.setattr(seed_state, "read", reading_read)
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way")
    assert _doc()["phase"] == seed.HEAL, "the new build's document is not the old give-up's to end"
    assert _doc().get("full") != "a full build is under way", "the old give-up ends no new build"


async def test_a_give_up_whose_clear_lands_after_a_same_sha_republication_keeps_it() -> None:
    """The review round's same-sha republish: the newer full build writes the SAME sha with detail
    `bootstrap`. The delayed clear still matches by value and the reader reads an empty
    `git_head` after the second build finished. The clear reads the version with the
    first head and pins it: a row rewritten with the same value is a newer row, and a
    value-only clear returns the newer build's watermark empty."""
    import inspect

    head = "c" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo({"code-feat": {"git_head": {"value": head, "detail": "seeded"}}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # the second pass settles this reservation and republishes the SAME head
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await repo.set_state(_ORG, "code-feat", "git_head", head, detail="bootstrap")

    if "clear_state_if" in inspect.getsource(seed._clear_watermark):
        # the CAS shape: the pause lands before the conditional clear applies
        original = repo.clear_state_if

        async def clearing_clear(
            org: str,
            ns: str,
            key: str,
            expect: str,
            expect_version: int | None = None,
            expect_detail: str | None = None,
        ) -> None:
            if key == "git_head":
                await second_pass()
            await original(org, ns, key, expect, expect_version, expect_detail)

        repo.clear_state_if = clearing_clear  # type: ignore[method-assign]
    else:
        # the check-then-write shape: the pause lands inside the clear's plain write
        original = repo.set_state

        async def clearing_set_state(
            org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == "git_head" and value == "":
                await second_pass()
            await original(org, ns, key, value, detail)

        repo.set_state = clearing_set_state  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == head, (
        "the re-published row carries the same value at a newer version: the clear's "
        "version pin leaves the newer build's watermark standing"
    )
    assert repo.discarded == [], "the old discard takes no rows of the new build"


async def test_a_give_up_whose_clear_lands_after_a_new_head_keeps_the_new_head() -> None:
    """The watermark clear's own write is an await (QA D2): the second pass publishes a
    full build's head while the old clear is in flight. A check-then-write clear wipes
    that head; the clear must be a compare-and-delete on the head it read."""
    import inspect

    head1, head2 = "c" * 40, "e" * 40
    _hold(seed.HEAL, base="code-main")
    repo = _Repo({"code-feat": {"git_head": {"value": head1, "detail": "seeded"}}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # the second pass settles this reservation and publishes a full build's head
        await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")
        await repo.set_state(_ORG, "code-feat", "git_head", head2, detail="bootstrap")

    if "clear_state_if" in inspect.getsource(seed._clear_watermark):
        # the CAS shape: the pause lands before the conditional clear applies
        original = repo.clear_state_if

        async def clearing_clear(
            org: str,
            ns: str,
            key: str,
            expect: str,
            expect_version: int | None = None,
            expect_detail: str | None = None,
        ) -> None:
            if key == "git_head":
                await second_pass()
            await original(org, ns, key, expect, expect_version, expect_detail)

        repo.clear_state_if = clearing_clear  # type: ignore[method-assign]
    else:
        # the check-then-write shape: the pause lands inside the clear's plain write
        original = repo.set_state

        async def clearing_set_state(
            org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == "git_head" and value == "":
                await second_pass()
            await original(org, ns, key, value, detail)

        repo.set_state = clearing_set_state  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="ended the give-up"):
        await seed._give_up(repo, _cfg(), "a full build is under way")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == head2, "the new head stands"
    assert repo.discarded == [], "the old discard takes no rows of the new build"


async def test_a_lost_publication_cas_blanks_no_another_builds_cursor() -> None:
    """The watermark CAS reports whether the publication landed. A finish whose CAS lost
    (a newer build published during the write) is no owner of the slice cursor: the
    newer build's pass is mid-flight and its cursor is its own to blank at its own
    finish. The cursor blank follows the CAS's answer, never its attempt."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)

    class _Publishing(_StateRepo):
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            return (4, 4)

    repo = _Publishing({"code-feat": {}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # a newer build rewinds, publishes its head, and its bootstrap pass is mid-flight
        await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.FINISH,), head=h2)
        await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
        await repo.set_state(_ORG, "code-feat", "git_head", h2, detail="bootstrap")
        await repo.set_state(_ORG, "code-feat", bootstrap.CURSOR_KEY, "7")

    original = repo.set_state_if

    async def pausing_write(
        org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
    ) -> bool:
        if key == "git_head":
            await second_pass()
        return await original(org, ns, key, expect, value, detail, **kw)

    repo.set_state_if = pausing_write  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="published over this finish"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == h2, "the newer head stands"
    assert await repo.get_state(_ORG, "code-feat", bootstrap.CURSOR_KEY) == "7", (
        "a finish whose CAS lost blanks no other build's slice cursor"
    )


async def test_a_finish_publishes_over_a_cleared_watermark() -> None:
    """N1 (r10): a rewind cleared the watermark — the row is GONE, not empty. The
    publication's conditional write reads a missing row as the empty value, exactly as
    `get_state` does: a finish that resumes after that clear publishes its head, it does
    not silently publish nothing and leave a done document headless."""
    from server.code.app.index import bootstrap

    head = "c" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=head)

    class _Publishing(_StateRepo):
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            return (4, 4)

    async def holding() -> None:  # ownership stands: the document is still this finish's
        return None

    repo = _Publishing({"code-feat": {}})  # the rewind cleared `git_head`: no row at all
    stage, _head_version = await bootstrap.finish_first_index(
        repo, _ORG, "code-feat", head, 4, seeded=True, hold_ownership=holding
    )
    assert stage == "ready"
    assert await repo.get_state(_ORG, "code-feat", "git_head") == head, (
        "a missing row reads as the empty value: the write lands over the cleared watermark"
    )


async def test_a_finish_head_write_lands_only_over_the_head_it_read() -> None:
    """QA D4: the finish's watermark write was an unconditional write after its last
    ownership recheck. Pause inside the write, let a newer build rewind the document,
    settle and publish its head, and the delayed write must not land over it: the
    publication's write is a conditional write on the head the publication read under
    ownership. The completion CAS then stops the stale finish and the undo leaves the
    newer head standing."""
    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)

    class _Publishing(_StateRepo):  # the rewind cleared the watermark
        async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
            return (4, 4)

    repo = _Publishing({"code-feat": {}})
    state = {"second": False}

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # a newer build rewinds the document, settles and publishes its head
        await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.FINISH,), head=h2)
        await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
        await repo.set_state(_ORG, "code-feat", "git_head", h2, detail="bootstrap")

    import inspect

    if "set_state_if" in inspect.getsource(bootstrap.finish_first_index):
        # the CAS shape: the pause lands before the conditional write applies
        original = repo.set_state_if

        async def pausing_write(
            org: str, ns: str, key: str, expect: str, value: str, detail: str = "", **kw: Any
        ) -> bool:
            if key == "git_head":
                await second_pass()  # the newer head lands while this write is in flight
            return await original(org, ns, key, expect, value, detail, **kw)

        repo.set_state_if = pausing_write  # type: ignore[method-assign]
    else:  # the unconditional write: the pause lands before it applies
        original = repo.set_state

        async def pausing_set_state(
            org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == "git_head":
                await second_pass()
            await original(org, ns, key, value, detail)

        repo.set_state = pausing_set_state  # type: ignore[method-assign]
    with pytest.raises(seed_state.SeedMoved, match="published over this finish"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == h2, (
        "the delayed finish writes no head over the newer build's publication"
    )
    assert _doc()["phase"] == seed_state.DONE, "the newer build's document stands"


async def test_a_finish_undo_keeps_a_head_published_after_its_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The finish's undo reads the head it wrote, then clears it (QA D3): pause inside
    the clear, let a newer build settle the rewound document and publish its head, and
    the undo must clear only the head it wrote — a compare-and-delete, not a
    read-then-write."""
    import inspect

    from server.code.app.index import bootstrap

    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _StateRepo({"code-feat": {}})
    state = {"second": False}

    async def rewinding_finish(repo_: Any, org: str, ns: str, head: str, *_a: Any, **_k: Any):
        # the watermark of this finish lands, then a rewind takes the document
        await repo_.set_state(org, ns, "git_head", h1, detail="seeded")
        await seed_state.advance(org, ns, seed.HEAL, expect=(seed.FINISH,), head=h2)
        return ("indexing", 0)

    async def second_pass() -> None:
        if state["second"]:
            return
        state["second"] = True
        # a newer build finishes: the rewound document settles and its head publishes
        await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
        await repo.set_state(_ORG, "code-feat", "git_head", h2, detail="bootstrap")

    if "clear_state_if" in inspect.getsource(seed._finish):
        # the CAS shape: the pause lands before the conditional clear applies
        original = repo.clear_state_if

        async def clearing_clear(
            org: str,
            ns: str,
            key: str,
            expect: str,
            expect_version: int | None = None,
            expect_detail: str | None = None,
        ) -> None:
            if key == "git_head":
                await second_pass()
            await original(org, ns, key, expect, expect_version, expect_detail)

        repo.clear_state_if = clearing_clear  # type: ignore[method-assign]
    else:
        # the read-then-write shape: the pause lands after the undo's read
        original = repo.get_state

        async def reading_get_state(org: str, ns: str, key: str) -> str:
            value = await original(org, ns, key)
            if key == "git_head" and value == h1:
                await second_pass()
            return value

        repo.get_state = reading_get_state  # type: ignore[method-assign]
    monkeypatch.setattr(bootstrap, "finish_first_index", rewinding_finish)
    with pytest.raises(seed_state.SeedMoved, match="ended before it could complete"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert await repo.get_state(_ORG, "code-feat", "git_head") == h2, (
        "the newer build keeps its head"
    )
    assert _doc()["phase"] == seed_state.DONE, "the newer build's document stands"


async def test_a_restart_with_mixed_chunk_versions_retires_only_the_empty_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edit retains one copied chunk, writes a new chunk, and degrades on edge
    extraction; a second file's ingest wrote nothing. The batch records both verdicts and
    retires only the empty file. On resuming HEAL, `seed_error_payloads` selects the whole
    path because one chunk predates the copy mark — the restart must consult the recorded
    verdicts: the degraded file keeps its payload and its current manifest row, and only
    the no-payload file's callers are owed."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")

    retired: list[tuple[str, bool]] = []
    owed: list[list[str]] = []

    async def owe(repo_: Any, cfg: Any, owed_: Any, paths: Any) -> None:
        owed.append(list(paths))

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        stats = [
            type(
                "S",
                (),
                {
                    "path": "src/mixed.rb",
                    "error": "edges: boom",
                    "chunks_new": 1,
                    "chunks_kept": 1,
                    "chunks_moved": 0,
                    "symbols_new": 0,
                    "symbols_moved": 0,
                },
            )(),
            type(
                "S",
                (),
                {
                    "path": "src/empty.rb",
                    "error": "chunk: boom",
                    "chunks_new": 0,
                    "chunks_kept": 0,
                    "chunks_moved": 0,
                    "symbols_new": 0,
                    "symbols_moved": 0,
                },
            )(),
        ]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **_kw: Any
    ) -> None:
        retired.append((path, keep_row))

    async def resolved(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())

    _hold(seed.HEAL, base="code-main", copy_mark=100)
    await seed._heal_batch(
        _HealRepo(["src/mixed.rb", "src/empty.rb"]),
        _cfg(),
        "c" * 40,
        (["src/mixed.rb", "src/empty.rb"], {}, []),
        {},
        None,
        None,
    )
    assert retired == [("src/empty.rb", True)], "only the no-payload file is retired"

    # the restart: the mixed file's copied chunk still sits at or below the mark, so the
    # store names both paths; the recorded verdicts retire only the empty one
    retired.clear()
    owed.clear()

    class _RestartRepo(_Repo):
        async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
            return ["src/empty.rb", "src/mixed.rb"]

    await seed._retire_error_payloads(_RestartRepo({}), _cfg(), {}, "c" * 40)
    assert retired == [("src/empty.rb", True)], "the degraded payload of the mixed file stands"
    assert owed == [["src/empty.rb"]], "the kept file's callers are not re-resolved"
    assert _doc()["phase"] == seed.HEAL, "the manifest stays current for the kept file"
    assert _doc()[seed._PAYLOAD_EMPTY] == {"src/mixed.rb": 0, "src/empty.rb": 1}


def _stat(path: str, error: str, *, new: int = 0, kept: int = 0) -> Any:
    return type(
        "S",
        (),
        {
            "path": path,
            "error": error,
            "chunks_new": new,
            "chunks_kept": kept,
            "chunks_moved": 0,
            "symbols_new": 0,
            "symbols_moved": 0,
        },
    )()


async def _resume_unrecorded(
    monkeypatch: pytest.MonkeyPatch,
    stats: list[Any],
    paths: list[str],
    *,
    owed: int = 0,
    tries: dict[str, int] | None = None,
    attempted: int | None = None,
) -> tuple[list[tuple[str, bool]], list[list[str]]]:
    """Resume HEAL on `paths` carrying an error row above the mark and no recorded
    verdict, the ingest again answering `stats`; returns what was retired and the ingests."""
    import importlib

    ingest = importlib.import_module("server.code.app.index.ingest")
    reconcile = importlib.import_module("server.code.app.index.reconcile")
    embedder = importlib.import_module("server.embedding.embedder")
    retired: list[tuple[str, bool]] = []
    ingested: list[list[str]] = []

    async def owe(*_a: Any, **_k: Any) -> None:
        return None

    async def heal(repo_: Any, cfg: Any, head: str, paths_: list[str], **_kw: Any) -> Any:
        ingested.append(list(paths_))
        n = len(paths_) if attempted is None else attempted
        return reconcile.HealResult(attempted=n, file_stats=stats)

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **_kw: Any
    ) -> None:
        retired.append((path, keep_row))

    class _CrashedRepo(_Repo):
        async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
            return paths

    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    _hold(seed.HEAL, base="code-main", copy_mark=100)
    left = await seed._retire_error_payloads(_CrashedRepo({}), _cfg(), {}, "c" * 40, tries=tries)
    assert left == owed
    return retired, ingested


async def test_a_restart_without_a_recorded_verdict_ingests_again_and_retires_the_empty_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that died between the error row and the record left no verdict: a missing
    verdict is not a negative one. The resume ingests the path again, records what that
    ingest produced and retires only on an empty payload — the crash this cleanup exists
    for still closes for a file that wrote nothing."""
    retired, ingested = await _resume_unrecorded(
        monkeypatch, [_stat("src/empty.rb", "chunk: boom")], ["src/empty.rb"]
    )
    assert ingested == [["src/empty.rb"]]
    assert retired == [("src/empty.rb", True)]
    assert _doc()[seed._PAYLOAD_EMPTY] == {"src/empty.rb": 1}


async def test_a_stop_before_the_first_round_charges_no_attempt_to_any_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4987298930: `stop_after` expired before the first round, twice. `heal`
    breaks before counting that round (`attempted` 0, no stats), so no path was tried: each
    pass leaves the path owed and uncharged, the second does not spend it, and nothing is
    retired without a retry."""
    tries: dict[str, int] = {}
    for _ in range(2):
        retired, ingested = await _resume_unrecorded(
            monkeypatch, [], ["src/a.rb", "src/b.rb"], owed=2, tries=tries, attempted=0
        )
        assert retired == [] and ingested == [["src/a.rb", "src/b.rb"]]
    assert tries == {}
    assert _doc().get(seed._PAYLOAD_EMPTY, {}) == {}


async def test_only_the_paths_a_partial_heal_reached_are_charged_a_failed_try(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heal reached the first path and returned no stats for it (it raised); the second
    was never reached. Only the first is charged, the second stays owed uncharged."""
    tries: dict[str, int] = {}
    retired, _ = await _resume_unrecorded(
        monkeypatch, [], ["src/a.rb", "src/b.rb"], owed=2, tries=tries, attempted=1
    )
    assert retired == [] and tries == {"src/a.rb": 1}


async def test_a_restart_without_a_recorded_verdict_keeps_the_degraded_file_s_new_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4975310246: the batch had classified mixed.rb as degraded (it wrote a new
    chunk) and empty.rb as empty, and the call stopped before either verdict landed. The
    resume must not retire both with `keep_row=True`: mixed.rb's new chunk and current
    manifest row stand, and only the file the second ingest leaves empty goes."""
    retired, ingested = await _resume_unrecorded(
        monkeypatch,
        [
            _stat("src/mixed.rb", "edges: boom", new=0, kept=2),
            _stat("src/empty.rb", "chunk: boom"),
        ],
        ["src/empty.rb", "src/mixed.rb"],
    )
    assert ingested == [["src/empty.rb", "src/mixed.rb"]]
    assert retired == [("src/empty.rb", True)], "the degraded payload of the mixed file stands"
    assert _doc()[seed._PAYLOAD_EMPTY] == {"src/mixed.rb": 0, "src/empty.rb": 1}


async def test_a_restart_whose_second_ingest_is_clean_retires_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ingest that left an error row succeeds the second time: the row is clean, the
    payload is the branch's own, and no verdict or retirement is owed."""
    retired, _ingested = await _resume_unrecorded(
        monkeypatch, [_stat("src/flaky.rb", "", new=1)], ["src/flaky.rb"]
    )
    assert retired == []
    assert seed._PAYLOAD_EMPTY not in _doc()


async def test_payload_verdicts_outlive_a_rewind_and_leave_with_the_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A degraded-only batch records its per-file verdict and retires nothing; the verdict
    survives the rewind `advance` keeps `_STABLE` facts across, and the settle drops it
    with the copy mark so the next build starts with no inherited verdict."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")

    retired: list[tuple[str, bool]] = []

    async def owe(repo_: Any, cfg: Any, owed_: Any, paths: Any) -> None:
        return None

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        stats = [
            type(
                "S",
                (),
                {
                    "path": "src/mixed.rb",
                    "error": "edges: boom",
                    "chunks_new": 1,
                    "chunks_kept": 1,
                    "chunks_moved": 0,
                    "symbols_new": 0,
                    "symbols_moved": 0,
                },
            )()
        ]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **_kw: Any
    ) -> None:
        retired.append((path, keep_row))

    async def resolved(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())

    _hold(seed.HEAL, base="code-main", copy_mark=100)
    await seed._heal_batch(
        _HealRepo(["src/mixed.rb"]),
        _cfg(),
        "c" * 40,
        (["src/mixed.rb"], {}, []),
        {},
        None,
        None,
    )
    assert retired == [], "a degraded file keeps its payload"
    assert _doc()["payload_empty"] == {"src/mixed.rb": 0}

    await seed_state.advance(_ORG, "code-feat", seed.HEAL, expect=(seed.HEAL,), head="d" * 40)
    assert _doc()["payload_empty"] == {"src/mixed.rb": 0}, "the verdict outlives the head"

    await seed_state.settle(_ORG, "code-feat", full="a full build is under way")
    assert "payload_empty" not in _doc(), "the settle drops the verdict with the copy mark"

    await seed_state.advance(
        _ORG,
        "code-feat",
        seed.HEAL,
        expect=("done",),
        head="e" * 40,
        base="code-main",
        copy_mark=100,
    )

    class _RestartRepo(_Repo):
        async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
            return ["src/mixed.rb"]

    ingested: list[list[str]] = []

    async def heal_again(repo_: Any, cfg: Any, head: str, paths_: list[str], **_kw: Any) -> Any:
        ingested.append(list(paths_))
        return reconcile.HealResult(attempted=len(paths_), file_stats=[])

    monkeypatch.setattr(reconcile, "heal", heal_again)
    await seed._retire_error_payloads(_RestartRepo({}), _cfg(), {}, "c" * 40)
    assert ingested == [["src/mixed.rb"]], "the next build decides an unrecorded verdict afresh"
    assert retired == []


async def test_a_finish_rewound_before_its_publication_starts_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rewind that lands between the `finish` reservation and the publication's first
    ownership recheck stops the finish before `finish_first_index` writes anything: no
    extractor stamps, no stage, no watermark."""
    h1, h2 = "c" * 40, "d" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=h1)
    repo = _FinishRepo({"code-feat": {}})

    real_read = seed_state.read
    state = {"reads": 0}

    async def reading_read(org: str, ns: str) -> Any:
        state["reads"] += 1
        if state["reads"] == 3:
            # the rewind moves the document between the reservation and the publication
            await seed_state.advance(org, ns, seed.HEAL, expect=(seed.FINISH,), head=h2)
        return await real_read(org, ns)

    monkeypatch.setattr(seed_state, "read", reading_read)
    with pytest.raises(seed_state.SeedMoved, match="rewound before it published"):
        await seed._finish(repo, _cfg(), h1, "code-main")
    assert _doc()["phase"] == seed.HEAL
    assert repo.state.get("code-feat", {}) == {}, "the publication wrote nothing"


async def test_a_resumed_step_binds_the_seed_another_process_chose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process reads CHOOSE when loading entries, waits while another copies the base
    and stops in HEAL, then resumes on the HEAL document. Only the chooser remembered the
    seed locally; the step must bind `chunk_id_seed` from the current document before
    healing, so unchanged chunks keep their identifiers across processes."""
    from server.code.app.index import id_seed

    head = "c" * 40
    _hold(seed.HEAL, base="code-main", chunk_id_seed="code-main", head=head, copy_mark=100)
    id_seed.reset()  # this process never saw the chooser's remember

    async def stop(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("the heal stops here")

    async def allowed(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(seed, "_heal_phase", stop)
    monkeypatch.setattr(seed, "_barred", allowed)
    with pytest.raises(RuntimeError, match="stops here"):
        await seed.build_step(_cfg(), _Repo(), head, result=None)
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_a_degraded_heal_error_keeps_the_payload_it_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nonempty error can mean only parsing or edge extraction degraded: the Ruby
    parser fallback writes usable line chunks, and edge extraction can fail after chunks
    and symbols were written. Such a file keeps its payload, as a full build leaves it;
    only a file that wrote no payload loses the copy's chunks."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")

    retired: list[tuple[str, bool]] = []

    async def owe(*_a: Any, **_k: Any) -> None:
        return None

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        stats = [
            type("S", (), {"path": "src/a.rb", "error": "edges: boom", "chunks_new": 3})(),
            type("S", (), {"path": "src/b.rb", "error": "chunk: boom", "chunks_new": 0})(),
        ]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **_kw: Any
    ) -> None:
        retired.append((path, keep_row))

    async def resolved(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())

    _hold(seed.HEAL, base="code-main", copy_mark=100)
    tried, _refused, _dropped = await seed._heal_batch(
        _HealRepo(["src/a.rb", "src/b.rb"]),
        _cfg(),
        "c" * 40,
        (["src/a.rb", "src/b.rb"], {}, []),
        {},
        None,
        None,
    )
    assert tried == ["src/a.rb", "src/b.rb"]
    assert retired == [("src/b.rb", True)], "only the file that wrote no payload is retired"


@pytest.mark.seeding_read
async def test_a_seeded_rewind_clears_the_watermark_and_readers_wait(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A seeded finish wrote `git_head` before the document was done; a branch that moved
    rewinds to heal and clears the watermark, so readers do not see re-healed rows."""
    import importlib

    from server.code.app import common

    repos = importlib.import_module("server.code.domain.index.repos")
    store = importlib.import_module("server.code.store.index")
    head = "c" * 40
    _hold(seed.FINISH, base="code-main", head="a" * 40)
    repo = _Repo({"code-feat": {"git_head": {"value": "b" * 40}}})

    async def keep_in_heal(*_a: Any, **_kw: Any) -> int:
        return 1

    class _Gate:
        async def state_rows_for_keys(
            self, keys: list[str], pairs: list[tuple[str, str]] | None = None
        ) -> tuple[dict[str, dict[Any, Any]], int]:
            return head_rows(
                {
                    (o, n): {
                        k: (
                            str((repo.state.get(n, {}).get(k) or {}).get("value") or ""),
                            str((repo.state.get(n, {}).get(k) or {}).get("detail") or ""),
                        )
                        for k in keys
                    }
                    for o, n in pairs or []
                },
                keys,
            )

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_heal_phase", keep_in_heal)
    monkeypatch.setattr(store, "CodeRepo", lambda *a, **kw: _Gate())
    out = await seed.build_step(_cfg(), repo, head, result=None)
    assert out is not None and _doc()["phase"] == seed.HEAL
    assert await repo.get_state(_ORG, "code-feat", "git_head") == ""
    assert await common.seeding(_ORG, "code-feat") is True


async def test_a_finish_that_gives_up_clears_its_watermark(seed_control: Any) -> None:
    """A barred base at `finish` gives the branch up: the seeded finish's watermark goes
    with the discarded copy so readers do not keep seeing the branch."""
    _hold(seed.FINISH, base="code-main", head="a" * 40)
    repo = _Repo({"code-feat": {"git_head": {"value": "a" * 40}}})
    await seed._give_up(repo, _cfg(), "the base is being erased", expect=(seed.FINISH,))
    assert repo.discarded == ["code-feat"]
    assert await repo.get_state(_ORG, "code-feat", "git_head") == ""


async def test_a_file_the_heal_cannot_index_does_not_abandon_the_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ingest` writes the target's blob, the target's commit and the error on a row whose
    chunks failed: the reconcile reads the file as current, so the spent-path tombstone
    never fires and the copy's payload for it would publish under the branch's head. That
    file's payload is retired where the batch is written; the copy the other files carry
    is sound and stays, which is what the seed is for."""
    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo, failing={"src/a.py"})
    owed = await seed._heal_phase(repo, _cfg(), "c" * 40, {"base": "code-main"}, None, None)
    assert owed == 0
    assert repo.discarded == [], "one file's error does not throw the copy away"
    assert repo.retired == [("src/a.py", True)], "its payload goes, the error row stands"


async def test_a_spent_path_is_tombstoned_once_and_its_callers_are_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired path reads as missing on every pass, so a tombstone keyed on `missing`
    alone runs on each round — and the callers of the symbols it dropped are never
    re-resolved unless the dependents step is owed first."""
    head = "c" * 40
    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo)
    detail = {"base": "code-main", "tries": {"src/a.py": seed._HEAL_TRIES - 1}}
    assert await seed._heal_phase(repo, _cfg(), head, detail, None, None) == 0
    assert repo.retired == [("src/a.py", False)]
    assert repo.chunk_retires == [["src/a.py"]], "every model's chunks go with the file"
    assert repo.owed == [["src/a.py"]]
    # A second call reads the detail the first one wrote, and retires nothing again.
    again = _doc()
    assert await seed._heal_phase(repo, _cfg(), head, again, None, None) == 0
    assert repo.tombstoned == ["src/a.py"]


async def test_an_ignore_rule_added_between_two_calls_retires_the_copied_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reconcile judges scope only for the paths a branch lacks, so a copied file a new
    ignore rule excludes would stay searchable at the published head."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    repo = _HealRepo(["src/a.py", "src/b.py"])
    await _heal_world(monkeypatch, repo)
    taken = {"src/a.py", "src/b.py"}

    async def find_stale_paths(repo_: Any, git_dir: str, org: str, ns: str, head: str, **_kw: Any):
        live = {p for p in repo.live if p not in repo.tombstoned}
        return reconcile.ReconcileResult(head=head, indexed=live, tree_ok=True)

    async def heal_batch(
        repo_: Any, cfg: Any, head: str, paths: Any, owed: Any, result: Any, stop_after: Any
    ) -> tuple[list[str], dict[str, str]]:
        for p in paths[2]:
            repo.owed.append([p])
            repo.tombstoned.append(p)
        return [], {}, 0

    async def scope(cfg: Any, head: str) -> Any:
        return lambda path: path in taken

    monkeypatch.setattr(reconcile, "find_stale_paths", find_stale_paths)
    monkeypatch.setattr(seed, "_heal_batch", heal_batch)
    monkeypatch.setattr(seed, "_scope", scope)
    head = "c" * 40
    assert await seed._heal_phase(repo, _cfg(), head, {"base": "code-main"}, None, None) == 0
    assert repo.tombstoned == []
    taken.discard("src/b.py")  # an ignore rule lands between the two calls
    await seed._heal_phase(repo, _cfg(), head, {"base": "code-main"}, None, None)
    assert repo.tombstoned == ["src/b.py"]
    assert repo.owed == [["src/b.py"]]


async def test_a_stale_path_past_its_tries_is_tombstoned_not_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The base's rows for a path the heal could not re-index would be published under
    the branch's head; a full build leaves the path out, so the build does too."""
    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo)
    owed = await seed._heal_phase(
        repo,
        _cfg(),
        "c" * 40,
        {"base": "code-main", "tries": {"src/a.py": seed._HEAL_TRIES - 1}},
        None,
        None,
    )
    assert repo.tombstoned == ["src/a.py"]
    assert owed == 0


async def test_a_moved_head_starts_the_heal_tries_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tries spent at the head the build healed at are no measure of the new head's
    files: the move clears them, and the path is healed again."""
    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo)
    head = "c" * 40
    await seed._heal_phase(
        repo,
        _cfg(),
        head,
        {"base": "code-main", "head": "d" * 40, "tries": {"src/a.py": seed._HEAL_TRIES}},
        None,
        None,
    )
    assert repo.attempted[0] == "src/a.py"  # healed again, its old head's tries not spent
    assert len(repo.attempted) == seed._HEAL_TRIES  # and tried afresh
    assert _doc()["head"] == head


async def test_a_failed_tree_listing_keeps_the_build_in_heal_until_it_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heal whose `ls-tree` fails has incomplete missing/gone measures, not zero work:
    the build stays in heal and the next call lists the head again and adds the file."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo)
    state = {"calls": 0, "added": False}

    async def find_stale(repo_: Any, git_dir: str, org: str, ns: str, head: str, **_kw: Any) -> Any:
        state["calls"] += 1
        if state["calls"] == 1:
            return reconcile.ReconcileResult(head=head, tree_ok=False)
        missing = {} if state["added"] else {"src/new.py": "b" * 40}
        return reconcile.ReconcileResult(head=head, missing=missing, tree_ok=True)

    async def heal_batch(
        repo_: Any, cfg: Any, head: str, paths: Any, owed: Any, result: Any, stop_after: Any
    ) -> tuple[list[str], dict[str, str]]:
        _stale, missing, _gone = paths
        if missing:
            repo.attempted.extend(missing)
            state["added"] = True
            return list(missing), {}, 0
        return [], {}, 0

    monkeypatch.setattr(reconcile, "find_stale_paths", find_stale)
    monkeypatch.setattr(seed, "_heal_batch", heal_batch)
    head = "c" * 40
    owed = await seed._heal_phase(repo, _cfg(), head, {"base": "code-main"}, None, None)
    assert owed > 0, "a failed listing is not zero work"
    assert _doc()["phase"] == seed.HEAL
    assert state["calls"] == 1

    owed = await seed._heal_phase(repo, _cfg(), head, _doc(), None, None)
    assert owed == 0
    assert repo.attempted == ["src/new.py"], "the listing recovered and the added file was healed"


async def test_the_heal_scope_takes_a_generated_file_the_full_build_declares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full build ingests every path under the prefixes, and a generated file refused
    by the built-in rules still has its declarations indexed (`declared`): the seeded
    build takes it too, a vendored or ignored file not."""
    from server.code.app.index import denylist as dl

    async def load(cfg: Any, head: str, show: Any) -> Any:
        return dl.Denylist(builtin=True)

    monkeypatch.setattr(dl, "load_denylist", load)
    in_scope = await seed._scope(_cfg(), "c" * 40)
    assert in_scope("src/types.generated.py")
    assert in_scope("src/a.py")
    assert not in_scope("src/node_modules/x.py")
    assert not in_scope("other/a.py")


async def test_a_give_up_after_the_copy_discards_what_the_copy_left() -> None:
    """Rows copied from the base stay live under the branch; a give-up hands it to the
    full build, whose manifest must not carry them. A full build resumes from the file
    cursor, so a discard that leaves the cursor at its mark tombstones files it will not
    index again: the cursor goes back with the rows."""
    repo = _Repo()
    _hold(seed.HEAL, base="code-main")
    await seed._give_up(repo, _cfg(), "the base is being erased")
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "backfill_cursor:index", "", "") in repo.written
    assert _doc()["phase"] == "done" and _doc()["full"] == "the base is being erased"


async def test_a_give_up_before_the_copy_discards_nothing() -> None:
    repo = _Repo()
    _hold(seed.CHOOSE, candidates=["code-main"])
    await seed._give_up(repo, _cfg(), "no base qualifies")
    assert repo.discarded == []
    assert not [w for w in repo.written if w[1] == "backfill_cursor:index"]
    assert _doc()["phase"] == "done" and "candidates" not in _doc()


async def test_a_give_up_after_a_sibling_started_its_slice_discards_the_copy() -> None:
    """This build copied the base's rows and another writer then started `index_slice` on
    the same namespace, walking only the branch's tree. The copied base rows stay live
    under the branch and never leave, and the full build publishes its manifest over them.
    The rows go with the cursor back before them, so the full build covers the files the
    discard removed."""
    _hold(seed.HEAL, base="code-main")
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "400"}}})
    await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "backfill_cursor:index", "", "") in repo.written


async def test_a_give_up_under_a_running_full_build_discards_and_resets_the_cursor() -> None:
    """`commit_slice` is the streaming pass's row for a commit it is writing, and a slice
    cursor is a full build's mark: neither makes the copied rows the branch's manifest.
    The build left `choose`, so what it copied goes, and the cursor goes back with it —
    the case the old guard skipped was exactly this one, and the base's files published
    under the branch's head."""
    _hold(seed.COPY, base="code-main")
    repo = _Repo(
        {
            "code-feat": {
                "commit_slice": {"value": "slice:4"},
                "backfill_cursor:index": {"value": "12"},
            }
        }
    )
    await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "backfill_cursor:index", "", "") in repo.written


class _StateRepo(_Repo):
    """The state rows read the way `state_rows_for_keys` reads them: every namespace's
    row for each key asked, with its value and detail, as one table."""

    async def state_rows_for_keys(
        self, keys: list[str], pairs: list[tuple[str, str]] | None = None
    ) -> tuple[dict[str, dict[Any, Any]], int]:
        table = {
            (_ORG, ns): {
                k: (
                    str((rows[k] or {}).get("value") or ""),
                    str((rows[k] or {}).get("detail") or ""),
                )
                for k in keys
                if k in rows
            }
            for ns, rows in self.state.items()
        }
        return head_rows(table, keys, pairs)


async def test_a_pass_keeps_the_seed_of_a_build_that_is_publishing() -> None:
    """`_finish` sets the phase to `finish` before `finish_first_index` writes the head, so
    a refresh between the head and the document's completion completes it and keeps the
    seed."""
    from server.code.app.index import id_seed

    head = "c" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=head)
    repo = _StateRepo({"code-feat": {"git_head": {"value": head, "detail": "seeded"}}})
    id_seed.reset()
    await id_seed.refresh(repo)

    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    assert _doc()["phase"] == "done" and _doc()["chunk_id_seed"] == "code-main"
    id_seed.reset()


async def test_the_heal_batch_returns_no_value_its_caller_never_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_heal_phase` reads the paths the batch took on and the missing ones ingest refused.
    The files whose ingest failed are the batch's own business: it owes their callers and
    retires their payload inside the call, and the list computed a second time at the
    return was read by nobody."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")

    retired: list[tuple[str, bool]] = []
    owed: list[list[str]] = []

    async def owe(repo_: Any, cfg: Any, owed_: Any, paths: Any) -> None:
        owed.append(list(paths))

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        stats = [type("S", (), {"path": p, "error": "chunk: too deep"})() for p in paths]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **_kw: Any
    ) -> None:
        retired.append((path, keep_row))

    async def resolved(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())

    _hold(seed.HEAL, base="code-main", copy_mark=100)
    tried, refused, _dropped = await seed._heal_batch(
        _HealRepo(["src/a.py"]), _cfg(), "c" * 40, (["src/a.py"], {}, []), {}, None, None
    )
    assert tried == ["src/a.py"]
    assert refused == {}
    assert retired == [("src/a.py", True)], "the failed file's payload goes in the batch"
    assert owed.count(["src/a.py"]) == 2, "its callers are owed before the write and the retire"


class _EdgeRepo(_Repo):
    """A branch whose manifest holds the copied rows at the base's head and the rows the
    heal wrote after them; the copy's mark is the version the copied rows landed at."""

    def __init__(self, rows: dict[str, tuple[int, str]], mark: int, head: str) -> None:
        super().__init__({"code-main": {"git_head": {"value": head}}})
        _hold(seed.EDGES, base="code-main", copy_mark=mark)
        self.rows = rows  # path -> (row version, indexed commit)
        self.head = head

    async def file_identities(self, org: str, ns: str) -> list[tuple[str, str, str]]:
        return [(p, c, "b" * 40) for p, (_v, c) in sorted(self.rows.items())]

    async def file_versions(self, org: str, ns: str) -> dict[str, int]:
        return {p: v for p, (v, _c) in self.rows.items()}


async def _edge_world(monkeypatch: pytest.MonkeyPatch, seen: list[str]) -> None:
    import importlib

    denylist = importlib.import_module("server.code.app.index.denylist")
    dependents = importlib.import_module("server.code.app.index.dependents")
    embedder = importlib.import_module("server.embedding.embedder")

    async def load_denylist(cfg: Any, head: str, show_file: Any) -> None:
        return None

    async def reextract_paths(repo_: Any, org: str, ns: str, paths: list[str], **_kw: Any) -> Any:
        seen.extend(paths)
        return dependents.DependentsResult()

    monkeypatch.setattr(denylist, "load_denylist", load_denylist)
    monkeypatch.setattr(dependents, "reextract_paths", reextract_paths)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())


async def test_the_edge_pass_covers_the_rows_written_after_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which rows owe the second pass is the copy's mark, not a commit: a file healed while
    the base was still behind carries the head of the heal, and one the base's own pass
    reached carries the branch head without the branch having written it."""
    head = "c" * 40
    repo = _EdgeRepo(
        {"src/copied.py": (100, head), "src/healed.py": (200, "d" * 40)}, mark=150, head=head
    )
    seen: list[str] = []
    await _edge_world(monkeypatch, seen)
    await seed._edges_phase(repo, _cfg(), head, {"base": "code-main"}, None)
    assert seen == ["src/healed.py"]


async def test_the_edge_pass_advances_past_a_failed_path_under_a_cut_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path that failed and a path the budget never reached are both retried, but only
    the second is where the pass resumes: resuming at a path that fails on sight every
    pass leaves the step never finishing."""
    import importlib

    dependents = importlib.import_module("server.code.app.index.dependents")
    head = "c" * 40
    repo = _EdgeRepo({"src/a.py": (200, head), "src/b.py": (200, head)}, mark=150, head=head)

    async def reextract_paths(repo_: Any, org: str, ns: str, paths: list[str], **_kw: Any) -> Any:
        # The budget stopped it on the second path, after the first failed.
        return dependents.DependentsResult(retry_paths=list(paths), failed_paths=[paths[0]])

    seen: list[str] = []
    await _edge_world(monkeypatch, seen)
    monkeypatch.setattr(dependents, "reextract_paths", reextract_paths)
    await seed._edges_phase(repo, _cfg(), head, {"base": "code-main"}, 0.0)
    assert _doc()["phase"] == seed.EDGES and _doc()["through"] == "src/a.py"


async def test_a_failed_edge_pass_path_is_queued_for_the_drain_and_the_reconcile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path whose edges-only refresh failed carries the head on its row, so the stale
    walk never sees it; nothing but the dependents queue would replay it, and the drain
    reads only what is queued."""
    import importlib

    dependents = importlib.import_module("server.code.app.index.dependents")
    head = "c" * 40
    repo = _EdgeRepo({"src/a.py": (200, head), "src/b.py": (200, head)}, mark=150, head=head)

    async def reextract_paths(repo_: Any, org: str, ns: str, paths: list[str], **_kw: Any) -> Any:
        return dependents.DependentsResult(failed_paths=[paths[0]])

    queued: list[list[str]] = []

    async def enqueue_pending(
        repo_: Any, org: str, ns: str, overflow: list[str], **_kw: Any
    ) -> tuple[int, int, int]:
        queued.append(list(overflow))
        return len(overflow), len(overflow), 0

    seen: list[str] = []
    await _edge_world(monkeypatch, seen)
    monkeypatch.setattr(dependents, "reextract_paths", reextract_paths)
    monkeypatch.setattr(dependents, "enqueue_pending", enqueue_pending)
    await seed._edges_phase(repo, _cfg(), head, {"base": "code-main"}, None)
    assert queued == [["src/a.py"]]


def _full_queue(repo: Any, paths: list[str]) -> None:
    """The branch's dependents queue holds `paths`."""
    from server.code.app.index import dependents

    repo.state.setdefault("code-feat", {})[dependents.PENDING_KEY] = {
        "value": str(len(paths)),
        "detail": json.dumps({"paths": paths, "dropped_total": 0}),
    }


async def _failing_edge_world(
    monkeypatch: pytest.MonkeyPatch, seen: list[str], failing: set[str]
) -> None:
    """An edge pass whose re-extraction fails on `failing`, with a queue that holds two."""
    import importlib

    from server.settings import settings

    dependents = importlib.import_module("server.code.app.index.dependents")
    await _edge_world(monkeypatch, seen)

    async def reextract_paths(repo_: Any, org: str, ns: str, paths: list[str], **_kw: Any) -> Any:
        seen.extend(paths)
        return dependents.DependentsResult(failed_paths=[p for p in paths if p in failing])

    monkeypatch.setattr(dependents, "reextract_paths", reextract_paths)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 2)
    monkeypatch.setattr(seed, "raised_dependents_cap", lambda: 10)


async def test_the_seed_takes_the_full_build_when_the_dependents_queue_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed path goes where the drain and the reconcile replay it from. With the queue
    full it has no place to go, and a cursor held at it would never move: the drain comes
    after this phase. The branch takes the full build, which loses no path; nothing stays
    held, the copied rows are discarded, and the queue is as it was."""
    repos = importlib.import_module("server.code.domain.index.repos")
    from server.code.app.index import dependents

    head = "c" * 40
    rows = {f"src/{c}.py": (200, head) for c in "abc"}
    repo = _EdgeRepo(rows, mark=150, head=head)
    _hold(seed.EDGES, base="code-main", copy_mark=150, head=head)
    queued = ["x/1.py", "x/2.py"]
    _full_queue(repo, queued)
    seen: list[str] = []
    await _failing_edge_world(monkeypatch, seen, {"src/b.py"})
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    assert await seed.build_step(_cfg(), repo, head, result=None) is None
    assert _doc()["phase"] == "done" and _doc()["full"] == "the dependents queue is full"
    assert repo.discarded == ["code-feat"]
    held = json.loads(repo.state["code-feat"][dependents.PENDING_KEY]["detail"])
    assert held["paths"] == queued and not held["dropped_total"]


async def test_the_edge_pass_queues_a_failed_path_the_queue_has_room_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Room in the queue is all the cursor waits for: the path is queued and the phase
    finishes past it."""
    from server.code.app.index import dependents

    head = "c" * 40
    repo = _EdgeRepo({f"src/{c}.py": (200, head) for c in "abc"}, mark=150, head=head)
    _full_queue(repo, ["x/1.py"])
    seen: list[str] = []
    await _failing_edge_world(monkeypatch, seen, {"src/b.py"})
    assert await seed._edges_phase(repo, _cfg(), head, {"base": "code-main"}, None) == 0
    held = json.loads(repo.state["code-feat"][dependents.PENDING_KEY]["detail"])
    assert held["paths"] == ["src/b.py", "x/1.py"]


async def test_the_queue_a_caller_waits_on_takes_what_fits_and_evicts_nothing() -> None:
    from server.code.app.index import dependents

    repo = _Repo({"code-feat": {}})
    _full_queue(repo, ["m.py"])
    queued, total, refused = await dependents.enqueue_pending_within_room(
        repo, _ORG, "code-feat", ["a.py", "z.py", "m.py"], head="c" * 40, pending_max=3
    )
    assert (queued, total, refused) == (2, 3, [])
    queued, total, refused = await dependents.enqueue_pending_within_room(
        repo, _ORG, "code-feat", ["b.py"], head="c" * 40, pending_max=3
    )
    assert (queued, total, refused) == (0, 3, ["b.py"])
    held = json.loads(repo.state["code-feat"][dependents.PENDING_KEY]["detail"])
    assert held["paths"] == ["a.py", "m.py", "z.py"] and not held["dropped_total"]


async def test_a_budget_that_expires_on_a_batch_boundary_runs_no_further_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `stop_after` that has passed when the batch ends leaves nothing of it untried: the
    pass stops at the batch's last path, and fetching the next batch spends the call on
    work it has no time to run."""
    head = "c" * 40
    repo = _EdgeRepo({f"src/{c}.py": (200, head) for c in "abc"}, mark=150, head=head)
    seen: list[str] = []
    await _edge_world(monkeypatch, seen)
    monkeypatch.setattr(seed, "raised_dependents_cap", lambda: 1)
    assert await seed._edges_phase(repo, _cfg(), head, {"base": "code-main"}, 0.0) == 2
    assert seen == ["src/a.py"]
    assert _doc()["through"] == "src/a.py"


async def test_the_copy_checks_both_entry_leases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The copy holds the branch's entry and the base's; the inner lock must not hide the
    outer lease, or a pass that lost the branch's lease writes the copy anyway."""
    import importlib

    mod = importlib.import_module("server.code.app.index.entry_lock")
    leases = importlib.import_module("server.core.leases")
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path))

    class _Lease:
        def __init__(self, name: str) -> None:
            self.name, self.holder, self.held = name, "holder", True

        @contextlib.asynccontextmanager
        async def renewed(self):
            yield self

    outer, inner = _Lease("scip_entry:o/code-feat"), _Lease("scip_entry:o/code-main")
    order: list[Any] = [outer, inner]

    async def take(name: str, **_kw: Any) -> Any:
        return order.pop(0)

    monkeypatch.setattr(leases, "take", take)
    async with mod.entry_lock("o", "code-feat", wait=False):
        async with mod.entry_lock("o", "code-main", wait=False):
            assert mod.current_holder() == "holder"
            mod.check_held()
            outer.held = False
            with pytest.raises(mod.EntryLockLost):
                mod.check_held()


async def test_a_drain_whose_budget_ran_out_returns_the_remaining_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass that runs out of time just before the drain is owed the queued paths, not
    zero work it can publish past: it stops in dependents for the next pass."""
    import importlib

    repos = importlib.import_module("server.code.domain.index.repos")
    reconcile = importlib.import_module("server.code.app.index.reconcile")
    dependents = importlib.import_module("server.code.app.index.dependents")
    head = "c" * 40
    _hold(seed.DEPENDENTS, base="code-main", head=head)
    repo = _Repo()
    finished: list[str] = []

    async def drain(*_a: Any, **_kw: Any) -> Any:
        return dependents.DrainResult(remaining=2, files=0)

    async def finish(*_a: Any, **_kw: Any) -> dict[str, Any]:
        finished.append("finish")
        return {"done": 0, "total": 0, "stage": "indexing"}

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(reconcile, "drain_dependents_pending", drain)
    monkeypatch.setattr(seed, "_finish", finish)
    out = await seed.build_step(_cfg(), repo, head, result=None, stop_after=0.0)
    assert out is not None and out.get("partial") is True
    assert finished == [], "the branch is not published past the queued dependents"
    assert _doc()["phase"] == seed.DEPENDENTS
    assert await seed._drain_phase(repo, _cfg(), head, "code-main", 0.0) == 2


async def test_the_copy_leaves_the_cards_to_the_branch_worker() -> None:
    """`code_summaries` holds a card per file and directory, written by the summary worker
    over the tree it reads: a copied card describes the base's tree and nothing heals it."""
    from server.code.store.index.seed_copy import seed_tables

    assert "loom.code_summaries" not in [t.table for t in seed_tables()]


async def test_the_copy_carries_the_contract_facets_with_the_test_facets() -> None:
    """`code_contract_facets` holds per-file rows keyed like `code_test_facets`: a branch
    built from a base serves the base's contract facts for the files it copied."""
    from server.code.store.index.seed_copy import seed_tables

    tables = [t.table for t in seed_tables()]
    assert "loom.code_test_facets" in tables
    assert "loom.code_contract_facets" in tables


async def test_the_copy_does_not_carry_the_bases_unindexable_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The map says which paths ingest refused at a blob of the base's tree, keyed by
    blob: the branch's heal measures its own, and the rows it would have excluded are the
    branch's to judge."""
    import importlib

    repos = importlib.import_module("server.code.domain.index.repos")
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    async def copy(repo: Any, cfg: Any, base: Any, **_kw: Any) -> str:
        return ""

    monkeypatch.setattr(seed, "copy", copy)
    _hold(seed.COPY, base="code-main")
    repo = _Repo(
        {
            "code-main": {
                "reconcile": {
                    "value": "2",
                    "detail": json.dumps({"unindexable": {"src/bin.dat": "b" * 40}}),
                }
            }
        }
    )
    await seed._copy_phase(repo, _cfg(), "code-main")
    assert _doc()["phase"] == "heal" and "unindexable" not in _doc()
    assert _doc()["copy_mark"] > 0, "the mark goes with the phase that follows the copy"


async def test_a_seed_read_that_fails_clears_nothing_and_does_not_fail_the_pass() -> None:
    from server.code.app.index import id_seed

    class _Down:
        async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
            raise RuntimeError("ch down")

    id_seed.reset()
    await id_seed.refresh(_Down())
    assert id_seed.seed_for(_ORG, "code-a") == "code-a"
    id_seed.reset()


async def test_a_seed_read_that_fails_after_it_began_keeps_the_seeds_loaded(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The map replaces the loaded one whole: a read that dies keeps every seed as it was,
    not a map cleared and half filled."""
    from server.code.app.index import id_seed

    class _Heads:
        async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
            return {key: {} for key in keys}, 0

    seed_control.seed("o", "code-a", phase="done", chunk_id_seed="base")
    seed_control.seed("o", "code-b", phase="done", chunk_id_seed="base2")
    id_seed.reset()
    await id_seed.refresh(_Heads())
    assert id_seed.seed_for("o", "code-a") == "base"

    async def down() -> Any:
        raise RuntimeError("keeper down")

    monkeypatch.setattr(seed_state, "read_all_versioned", down)
    await id_seed.refresh(_Heads())
    assert id_seed.seed_for("o", "code-a") == "base"
    assert id_seed.seed_for("o", "code-b") == "base2"
    id_seed.reset()


class _Seeds:
    """The seed rows as `CodeRepo.state_rows_for_keys` reads them; `down` fails the read."""

    down = True

    async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
        if _Seeds.down:
            raise RuntimeError("ch down")
        return {key: {} for key in keys}, 0


async def _pass(monkeypatch: pytest.MonkeyPatch, repo: Any = _Seeds) -> tuple[list[str], Any]:
    """One ingest pass over one entry, its seed rows read from `repo`; the list names the
    entries whose commits it ran."""
    from server.code.app.index import ingest_pass
    from server.code.app.index import pass_budget as ingest_budget
    from tests.unit.test_code_ingest_pass_budget import _cfg as entry
    from tests.unit.test_code_ingest_pass_budget import _Clock, _wire_run

    store = importlib.import_module("server.code.store.index")
    monkeypatch.setattr(store, "CodeRepo", repo)
    order = _wire_run(monkeypatch, [entry("code-feat")], {}, _Clock())
    result = ingest_budget.CodeIngestResult()
    await ingest_pass._run(result)
    return order, result


async def test_a_cold_process_whose_seed_read_failed_writes_no_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process that never read the seed rows does not know which entry holds one: written
    now, a copied entry's unchanged chunks get ids from the target's name and lose the
    ones they were copied with. The entry is cut, as a budget cut leaves it, and written
    by the first pass whose read succeeds."""
    from server.code.app.index import id_seed

    id_seed.reset()
    _Seeds.down = True
    order, result = await _pass(monkeypatch)
    assert order == [] and id_seed.unknown()
    assert result.partial and ("o", "code-feat") in result.unserved

    _Seeds.down = False
    order, result = await _pass(monkeypatch)
    assert order == ["commits:code-feat"] and not id_seed.unknown()
    assert not result.partial
    id_seed.reset()


async def test_a_process_that_loaded_the_seeds_keeps_writing_after_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loaded map stands: the failed read logs, and no entry is held back."""
    from server.code.app.index import id_seed

    id_seed.reset()
    _Seeds.down = False
    order, _ = await _pass(monkeypatch)
    assert order == ["commits:code-feat"]

    _Seeds.down = True
    order, result = await _pass(monkeypatch)
    assert order == ["commits:code-feat"] and not id_seed.unknown()
    assert not result.partial
    id_seed.reset()
    _Seeds.down = True


async def test_an_offer_records_only_the_candidates_it_offered(seed_control: Any) -> None:
    """`named` said whether the add named a base; nothing reads it, and the branch's own
    first step re-decides from the candidates it was offered."""
    await seed.offer(_ORG, "code-feat", ["code-main"])
    assert set(_doc()) == {"phase", "candidates", "epoch", "at"}
    assert _doc()["phase"] == "choose" and _doc()["candidates"] == ["code-main"]


async def test_the_rounds_reach_the_seed_through_one_import() -> None:
    from server.code.app.index import round_models

    assert round_models.seed_for is not None


_SEEDED = {"base": "code-main", "carried_from": "code-main", "chunk_id_seed": "code-main"}


class _FinishRepo(_Repo):
    """`git_head`'s finish writes the stage from the coverage it reads."""

    async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
        return (4, 4)


async def test_a_copied_seed_document_over_a_finished_head_is_settled_by_refresh(
    seed_control: Any,
) -> None:
    """A replica that does not read the seed finished the branch in full: the seed
    document left at `copy` with the base's inherited seed is settled by the refresh,
    its copied residue and inherited seed gone."""
    from server.code.app.index import id_seed

    _hold(
        seed.COPY,
        base="code-main",
        chunk_id_seed="code-main",
        carried_from="code-main",
        copy_mark=41,
    )
    repo = _StateRepo({"code-feat": {"git_head": {"value": "c" * 40}}})
    id_seed.reset()
    await id_seed.refresh(repo)
    doc = _doc()
    assert doc["phase"] == seed_state.DONE
    assert not ({"chunk_id_seed", "carried_from", "copy_mark"} & set(doc))
    assert id_seed.seed_for(_ORG, "code-feat") == "code-feat"
    id_seed.reset()


@pytest.mark.seeding_read
async def test_a_refresh_leaves_a_live_rewind_unsettled_and_readers_refused(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A branch whose head moved after its finish wrote `git_head` rewinds by moving the
    document to `heal` and only then clearing the watermark. A refresh in that window sees
    a `heal` document naming the moved head while the old `git_head` is still set: it must
    not settle the document as an N-1 full build (dropping `chunk_id_seed`), or the
    cleared watermark would leave a `done` document and `seeding` would allow reads."""
    import importlib

    from server.code.app import common
    from server.code.app.index import id_seed

    store = importlib.import_module("server.code.store.index")
    old_head, new_head = "a" * 40, "b" * 40
    _hold(
        seed.HEAL,
        base="code-main",
        chunk_id_seed="code-main",
        carried_from="code-main",
        copy_mark=41,
        head=new_head,
    )
    repo = _StateRepo({"code-feat": {"git_head": {"value": old_head}}})

    class _Gate:
        async def state_rows_for_keys(
            self, keys: list[str], pairs: list[tuple[str, str]] | None = None
        ) -> tuple[dict[str, dict[Any, Any]], int]:
            return head_rows(
                {
                    (o, n): {
                        k: (
                            str((repo.state.get(n, {}).get(k) or {}).get("value") or ""),
                            str((repo.state.get(n, {}).get(k) or {}).get("detail") or ""),
                        )
                        for k in keys
                    }
                    for o, n in pairs or []
                },
                keys,
            )

    monkeypatch.setattr(store, "CodeRepo", lambda *a, **kw: _Gate())
    id_seed.reset()
    await id_seed.refresh(repo)
    assert _doc()["phase"] == seed.HEAL
    assert _doc()["chunk_id_seed"] == "code-main"
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"

    await repo.set_state(_ORG, "code-feat", "git_head", "")
    assert await common.seeding(_ORG, "code-feat") is True
    id_seed.reset()


async def test_a_finish_that_is_not_the_seed_build_leaves_no_seed_state() -> None:
    """A build that is not the seed's finishing a seeded namespace writes `git_head` and
    would leave the phase and the base's seed armed; the next ingest of every file it
    touches would compute the base's ids against rows that build made under the namespace,
    and re-chunk each of them (rolling-upgrades rule 4). A finish that is not the seed's
    ends the document: the carried-from and the seed go — the process's map with them — and
    the base stays as the record."""
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")
    from server.code.app.index import id_seed

    target = _cfg()
    _hold(seed.COPY, **_SEEDED)
    repo = _FinishRepo()
    id_seed.reset()
    id_seed.remember(_ORG, target.namespace, "code-main")

    await bootstrap.finish_first_index(repo, _ORG, target.namespace, "b" * 40, 4)

    assert _doc() == {"phase": "done", "base": "code-main", "at": _doc()["at"]}
    assert id_seed.seed_for(_ORG, target.namespace) == target.namespace
    id_seed.reset()


async def test_a_finish_records_the_detail_of_the_build_that_wrote_the_head() -> None:
    """The seed's own finish writes `seeded` on `git_head`, a full build `bootstrap`."""
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")

    for seeded, expected in ((True, "seeded"), (False, "bootstrap")):
        target = _cfg()
        repo = _FinishRepo()
        await bootstrap.finish_first_index(repo, _ORG, target.namespace, "b" * 40, 4, seeded=seeded)
        assert repo.state[target.namespace]["git_head"]["detail"] == expected


async def test_a_seed_finish_keeps_its_own_bookkeeping() -> None:
    """The seed build's finish (`seeded`) writes the stage and leaves the document to
    `_finish`, the only place that knows the build was a seed's."""
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")
    from server.code.app.index import id_seed

    target = _cfg()
    _hold(seed.HEAL, **_SEEDED)
    repo = _FinishRepo()
    id_seed.reset()
    id_seed.remember(_ORG, target.namespace, "code-main")

    await bootstrap.finish_first_index(repo, _ORG, target.namespace, "b" * 40, 4, seeded=True)

    assert _doc()["phase"] == seed.HEAL and _doc()["chunk_id_seed"] == "code-main"
    assert id_seed.seed_for(_ORG, target.namespace) == "code-main"
    id_seed.reset()


def _reach(**kw: Any) -> seed_access.Reach:
    fields: dict[str, Any] = {
        "restricted": False,
        "org_readable": False,
        "join": 1,
        "grantees": frozenset({"ann"}),
    }
    fields.update(kw)
    return seed_access.Reach(**fields)


@pytest.mark.parametrize(
    ("branch", "named"),
    [
        ({"org_readable": True}, "readable by its org"),
        ({"join": 2}, "more open"),
        ({"grantees": frozenset({"ann", "bob"})}, "readers it has not"),
    ],
)
async def test_a_branch_with_a_reader_the_base_has_not_is_refused(
    monkeypatch: pytest.MonkeyPatch, branch: dict[str, Any], named: str
) -> None:
    async def reach(cfg: Any) -> seed_access.Reach:
        return _reach(**(branch if cfg.namespace == "code-feat" else {}))

    monkeypatch.setattr(seed_access, "reach", reach)
    monkeypatch.setattr(seed, "access_refusal", seed_access.access_refusal)
    base, target = _cfg("code-main"), _cfg()
    repo = _Repo({"code-main": {"git_head": {"value": "a" * 40}}})
    assert named in await seed.base_refusal(repo, base, target)


async def test_a_branch_no_wider_than_its_base_is_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def reach(cfg: Any) -> seed_access.Reach:
        return _reach(join=2) if cfg.namespace == "code-main" else _reach(join=0)

    monkeypatch.setattr(seed_access, "reach", reach)
    monkeypatch.setattr(seed, "access_refusal", seed_access.access_refusal)
    base, target = _cfg("code-main"), _cfg()
    repo = _Repo({"code-main": {"git_head": {"value": "a" * 40}}})
    assert await seed.base_refusal(repo, base, target) == ""


async def test_a_policy_change_between_two_calls_gives_the_build_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy was allowed when it was taken; the branch is opened to its org before
    the heal's next call, so what was copied is discarded and the full build takes over."""
    repos = importlib.import_module("server.code.domain.index.repos")

    async def wider(base: Any, cfg: Any) -> str:
        return "the branch is readable by its org and it is not"

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "access_refusal", wider)
    _hold("heal", base="code-main")
    repo = _Repo()
    out = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert out is None
    assert repo.discarded == ["code-feat"]
    assert _doc()["phase"] == "done"


async def _wider(base: Any, cfg: Any) -> str:
    return "the branch is readable by its org and it is not"


async def test_a_resume_at_finish_after_a_reader_was_added_gives_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cursor can resume at `finish`, the step that writes `git_head`: a branch that
    gained a reader the base lacks since the copy is not published; the copied rows go
    and the full build takes over."""
    repos = importlib.import_module("server.code.domain.index.repos")
    finished: list[str] = []

    async def finish(repo: Any, cfg: Any, head: str, base_ns: str) -> dict[str, Any]:
        finished.append(base_ns)
        return {}

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "access_refusal", _wider)
    monkeypatch.setattr(seed, "_finish", finish)
    _hold(seed.FINISH, base="code-main")
    repo = _Repo()
    out = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert out is None
    assert finished == []
    assert repo.discarded == ["code-feat"]
    assert not [w for w in repo.written if w[1] == "git_head"]
    assert _doc()["phase"] == "done"


async def test_readers_that_change_between_the_choice_and_the_copy_give_up_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `choose` call picks its base and copies in the same call; the readers are read
    after the choice, so a change since the base was judged stops the copy."""
    repos = importlib.import_module("server.code.domain.index.repos")
    copied: list[str] = []

    async def choose(repo: Any, cfg: Any, head: str, detail: dict[str, Any]) -> str:
        await seed_state.advance(
            cfg.org, cfg.namespace, seed.COPY, expect=(seed.CHOOSE,), base="code-main"
        )
        return "code-main"

    async def copy_phase(repo: Any, cfg: Any, base_ns: str) -> None:
        copied.append(base_ns)

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "access_refusal", _wider)
    monkeypatch.setattr(seed, "_choose", choose)
    monkeypatch.setattr(seed, "_copy_phase", copy_phase)
    _hold(seed.CHOOSE, candidates=["code-main"])
    repo = _Repo()
    out = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert out is None
    assert copied == []
    assert _doc()["phase"] == "done"


async def test_a_resume_at_finish_after_the_branch_moved_heals_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The finish cursor names the head the heal reconciled. A branch that moved between
    the heal and a resume at `finish` is healed again and published at the new head, not
    published at the new commit over the tree the old head left."""
    repos = importlib.import_module("server.code.domain.index.repos")
    healed: list[str] = []
    finished: list[str] = []

    async def heal(repo: Any, cfg: Any, head: str, *args: Any) -> int:
        healed.append(head)
        return 0

    async def edges(repo: Any, cfg: Any, head: str, *args: Any) -> int:
        return 0

    async def drain(repo: Any, cfg: Any, head: str, *args: Any) -> int:
        return 0

    async def finish(repo: Any, cfg: Any, head: str, base_ns: str) -> dict[str, Any]:
        finished.append(head)
        return {}

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_heal_phase", heal)
    monkeypatch.setattr(seed, "_edges_phase", edges)
    monkeypatch.setattr(seed, "_drain_phase", drain)
    monkeypatch.setattr(seed, "_finish", finish)
    _hold(seed.FINISH, base="code-main", head="a" * 40)
    repo = _Repo()

    await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert healed == ["b" * 40]
    assert finished == ["b" * 40]

    healed.clear()
    finished.clear()
    _hold(seed.FINISH, base="code-main", head="a" * 40)
    same = _Repo()
    await seed.build_step(_cfg(), same, "a" * 40, result=None)
    assert healed == [] and finished == ["a" * 40]


async def test_the_finish_phase_keeps_the_head_the_heal_reconciled(seed_control: Any) -> None:
    class _Files(_FinishRepo):
        async def file_identities(self, org: str, ns: str) -> dict[str, Any]:
            return {}

    _hold(seed.DEPENDENTS, base="code-main", carried_from="code-main", head="c" * 40)
    await seed._finish(_Files(), _cfg(), "c" * 40, "code-main")
    (intent,) = [w for w in seed_control.writes if w[2].get("phase") == seed.FINISH]
    assert intent[2]["head"] == "c" * 40 and intent[2]["base"] == "code-main"
    assert _doc()["phase"] == "done" and _doc()["built_from"] == "code-main"
    assert "carried_from" not in _doc(), "the completion releases the carried state"


class _Watched(_Repo):
    """What a reader of the namespace sees at the moment the copied rows are discarded: the
    gate's answer (`common.seeding`, read from the documents and the heads the way the
    transport reads them) and the document's phase."""

    def __init__(self, state: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(state)
        self.gated: list[bool] = []
        self.cursors: list[str] = []
        self.fail_after_discard = False
        store = importlib.import_module("server.code.store.index")
        repo = self

        class _Gate:
            async def state_rows_for_keys(
                self, keys: list[str], pairs: list[tuple[str, str]] | None = None
            ) -> tuple[dict[str, dict[Any, Any]], int]:
                return head_rows(
                    {
                        (o, n): {k: (await repo.get_state(o, n, k), "") for k in keys}
                        for o, n in pairs or []
                    },
                    keys,
                )

        monkeypatch.setattr(store, "CodeRepo", _Gate)

    async def seed_discard(self, org: str, ns: str, **kw: Any) -> None:
        from server.code.app import common

        self.gated.append(await common.seeding(org, ns))
        self.cursors.append(_doc(ns).get("phase", ""))
        await super().seed_discard(org, ns, **kw)
        if self.fail_after_discard:  # the next write of the give-up fails
            from server.core.control_state import control_state

            control_state().fail_writes = True


@pytest.mark.seeding_read
async def test_a_give_up_during_the_copy_keeps_the_namespace_refused_and_starts_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy finds the base no longer qualifies. The phase is `giving_up` while the rows
    go (the gate keeps refusing reads), the document ends last, and the call returns None, so
    the ingest pass starts the full build in the same call and not on the next."""
    repos = importlib.import_module("server.code.domain.index.repos")

    async def refused(repo: Any, cfg: Any, base: Any, **_kw: Any) -> str:
        return "the base is being erased"

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "copy", refused)
    _hold(seed.COPY, base="code-main")
    repo = _Watched({}, monkeypatch)
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert repo.discarded == ["code-feat"]
    assert repo.gated == [True]
    assert repo.cursors == ["giving_up"]
    assert _doc()["phase"] == "done" and "erased" in _doc()["full"]


async def test_a_give_up_that_stops_after_the_discard_is_run_again_by_the_next_call(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A write fails between the discard and the document's end. The phase stays at
    `giving_up`, not at the one it left: the next call runs the give-up again, discards
    again, and returns None for the full build, whatever the base and the readers say by
    then; a resume at the old phase would have walked the empty branch and published it."""
    repos = importlib.import_module("server.code.domain.index.repos")
    healed: list[str] = []

    async def heal(repo: Any, cfg: Any, head: str, *args: Any) -> int:
        healed.append(head)
        return 0

    async def refused(base: Any, cfg: Any) -> str:
        return "the base is being erased"

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_heal_phase", heal)
    monkeypatch.setattr(seed, "access_refusal", refused)
    _hold(seed.HEAL, base="code-main")
    repo = _Watched({}, monkeypatch)
    repo.fail_after_discard = True
    with pytest.raises(RuntimeError):
        await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    seed_control.fail_writes = False
    repo.fail_after_discard = False
    assert repo.discarded == ["code-feat"]
    assert _doc()["phase"] == "giving_up"

    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert healed == []
    assert repo.discarded == ["code-feat", "code-feat"]
    assert _doc()["phase"] == "done" and "erased" in _doc()["full"]
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert repo.discarded == ["code-feat", "code-feat"]


class _Leftover(_Watched):
    """A namespace with no head that still holds live rows: the index of an earlier name or
    a first index that never finished."""

    async def seed_target_rows(self, org: str, ns: str) -> int:
        return 7


@pytest.mark.seeding_read
async def test_a_branch_that_already_holds_rows_has_them_retired_behind_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The choice finds live rows under the branch and gives up. Paths the new tree does not
    cover would stay readable until a later reconcile, so the rows are discarded with the
    phase at `giving_up` (the gate refuses reads while they go), the document ends last, and
    the call returns None for the full build."""
    _hold(seed.CHOOSE, candidates=["code-main"])
    repo = _Leftover({}, monkeypatch)
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert repo.discarded == ["code-feat"]
    assert repo.gated == [True]
    assert repo.cursors == ["giving_up"]
    assert _doc()["phase"] == "done" and "already holds rows" in _doc()["full"]


class _Stopping(_FinishRepo):
    """A store whose `stop_at`-th write (counted from 1) fails once, as a replica that stops
    between two writes of one step."""

    def __init__(self, state: dict[str, dict[str, Any]], stop_at: int = 0) -> None:
        super().__init__(state)
        self.stop_at, self.calls = stop_at, 0

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.calls += 1
        if self.calls == self.stop_at:
            raise RuntimeError("stopped")
        await super().set_state(org, ns, key, value, detail)

    async def file_identities(self, org: str, ns: str) -> dict[str, Any]:
        return {"a.py": 1}


_INHERITED = {
    "dependents_pending": ("a.py", ""),
    "dependents_owed": ("1", "{}"),
    "backfill_edges_owed:index": ("5", ""),
    "extractor_stamp": ("3", ""),
}


def _inherited(repo: _Repo, ns: str = "code-feat") -> list[str]:
    """The base's owed state the namespace holds with content."""
    return [
        k
        for k, e in repo.state.get(ns, {}).items()
        if seed.carries(k) and (e.get("value") or e.get("detail"))
    ]


@pytest.mark.parametrize("stop_at", [2, 3, 4])
async def test_a_carry_that_stops_part_way_is_dropped_by_the_next_give_up(stop_at: int) -> None:
    """The document's `carried_from` is how `_drop_carried` finds what the copy handed over,
    so it is written before the first inherited row: a carry that stops after any row leaves
    the marker for the next give-up, which drops the rows, `dependents_pending` included,
    before the full build starts."""
    _hold(seed.COPY, base="code-main")
    repo = _Stopping({}, stop_at)
    with pytest.raises(RuntimeError, match="stopped"):
        await seed._carry(repo, _cfg(), "code-main", _INHERITED)
    assert _inherited(repo)
    assert _doc()["carried_from"] == "code-main"

    repo.stop_at = 0
    await seed._give_up(repo, _cfg(), "the base is no longer an index here")

    assert _inherited(repo) == []
    assert "carried_from" not in _doc()


async def test_a_finish_that_stops_keeps_the_carried_marker_for_a_give_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_finish` releases the marker in the completion, after the state is the namespace's
    own, not before: a resume at `finish` that gives up (the base no longer qualifies, or a
    reader was added) drops the base's owed state only while the marker is there. Every write
    of the finish, the completion included, is a stop point."""
    from server.code.app.index import seed_state

    def world() -> _Stopping:
        rows = {k: {"value": v, "detail": d} for k, (v, d) in _INHERITED.items()}
        _hold(
            seed.DEPENDENTS,
            base="code-main",
            carried_from="code-main",
            head="c" * 40,
            chunk_id_seed="code-main",
        )
        return _Stopping({"code-feat": rows})

    whole = world()
    await seed._finish(whole, _cfg(), "c" * 40, "code-main")
    assert "carried_from" not in _doc() and _doc()["phase"] == "done"

    async def completion_fails(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("stopped")

    for stop_at in range(0, whole.calls + 1):
        repo = world()
        repo.stop_at = stop_at
        with monkeypatch.context() as m:
            if stop_at == 0:  # every row lands, the document's completion does not
                m.setattr(seed_state, "complete", completion_fails)
            with pytest.raises(RuntimeError, match="stopped"):
                await seed._finish(repo, _cfg(), "c" * 40, "code-main")
        assert _doc()["carried_from"] == "code-main", stop_at

        repo.stop_at = -1
        await seed._give_up(repo, _cfg(), "the base is being erased")
        assert _inherited(repo) == [], stop_at


async def test_the_retire_of_a_deleted_file_covers_every_chunk_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy brings the chunk rows of every vector table, a second model's included, and
    `ingest.tombstone_file` retires the served model's rows of the default table alone: a
    file deleted on the branch has to leave every table the copy filled, or a search that
    names the second model reads it from there."""
    from server.code.store.index import CodeRepo
    from server.core.vectors import code_tables
    from server.settings import settings

    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"second": {"table": "loom.code_chunks_prefix", "dim": 2}}),
    )
    code_tables.reset()
    ran: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"n": 2}

        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            ran.append((sql, params))

    try:
        n = await CodeRepo(_Ch()).seed_retire_chunks(_ORG, "code-feat", ["src/old.py"])  # type: ignore[arg-type]
    finally:
        code_tables.reset()
    assert n == 4
    assert [sql.split()[2] for sql, _ in ran] == ["loom.code_chunks", "loom.code_chunks_prefix"]
    assert all("tombstoned_at" in sql and params["paths"] == ["src/old.py"] for sql, params in ran)


async def test_a_retire_that_stops_after_the_chunk_tables_resumes_from_the_live_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")
    events: list[Any] = []

    class _Repo:
        def __init__(self) -> None:
            self.chunks = {
                ("code_chunks", "src/a.py"): 1,
                ("code_chunks_prefix", "src/a.py"): 1,
            }
            self.manifest = {"src/a.py"}
            self.fail = True

        async def seed_retire_chunks(self, org: str, ns: str, paths: list[str], **kw: Any) -> int:
            events.append(("retire_chunks", list(paths), kw.get("max_version")))
            for k in list(self.chunks):
                if k[1] in paths:
                    del self.chunks[k]
            return 1

    repo = _Repo()

    async def tombstone_file(
        repo_: Any, org: str, ns: str, *, path: str, keep_row: bool = False, **kw: Any
    ) -> None:
        events.append(("tombstone_file", path, keep_row))
        if repo.fail:
            repo.fail = False
            raise RuntimeError("stopped before the manifest went")
        repo.manifest.discard(path)

    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    with pytest.raises(RuntimeError):
        await seed._retire_payload(repo, _cfg(), ["src/a.py"])
    assert repo.chunks == {}, "the other model's rows are gone before the manifest"
    assert "src/a.py" in repo.manifest, "the live manifest still names the path"
    assert events[0][0] == "retire_chunks" and events[1][0] == "tombstone_file"
    await seed._retire_payload(repo, _cfg(), ["src/a.py"])
    assert repo.manifest == set()


async def test_a_changed_file_heal_retires_copied_other_model_rows_and_keeps_fresh_served_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")
    from server.code.store.index.seed_copy import served_chunk_tables
    from server.core.vectors import code_tables
    from server.settings import settings

    events: list[Any] = []
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "second": {"table": "loom.code_chunks_second", "dim": 4},
                "prefix:2:text-embedding-3-large": {
                    "table": "loom.code_chunks_prefix",
                    "dim": 2,
                },
            }
        ),
    )
    code_tables.reset()

    class _Repo:
        def __init__(self) -> None:
            self.rows = {
                ("loom.code_chunks", "src/a.py", 50, "unchanged"): False,
                ("loom.code_chunks", "src/a.py", 200, "changed"): False,
                ("loom.code_chunks_prefix", "src/a.py", 50, "unchanged"): False,
                ("loom.code_chunks_second", "src/a.py", 50, "unchanged"): False,
            }

        async def seed_retire_chunks(
            self,
            org: str,
            ns: str,
            paths: list[str],
            *,
            max_version: int | None = None,
            include_served: bool = True,
            served_model: str = "",
        ) -> int:
            events.append(("retire", list(paths), max_version, include_served))
            kept = served_chunk_tables(served_model) if include_served is False else set()
            for k, _tombstoned in list(self.rows.items()):
                table, path, v, _chunk = k
                if table in kept:
                    continue
                if path in paths and (max_version is None or v <= max_version):
                    self.rows[k] = True
            return 1

    repo = _Repo()

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **kw: Any) -> Any:
        events.append(("heal", list(paths)))
        for p in paths:
            repo.rows[("loom.code_chunks", p, 200, "changed")] = False
        stats = [type("S", (), {"path": p, "error": ""})() for p in paths]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def owe(*a: Any, **k: Any) -> None:
        return None

    async def resolved(*a: Any, **k: Any) -> None:
        return None

    async def tombstone_file(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(
        embedder,
        "get_embedder",
        lambda: type("E", (), {"model_name": "text-embedding-3-large"})(),
    )
    _hold(seed.HEAL, base="code-main", copy_mark=100)
    try:
        await seed._heal_batch(repo, _cfg(), "c" * 40, (["src/a.py"], {}, []), {}, None, None)
    finally:
        code_tables.reset()
    assert events == [("retire", ["src/a.py"], 100, False), ("heal", ["src/a.py"])]
    assert repo.rows[("loom.code_chunks", "src/a.py", 200, "changed")] is False
    assert repo.rows[("loom.code_chunks", "src/a.py", 50, "unchanged")] is False, (
        "the unchanged reused served chunk stays"
    )
    assert repo.rows[("loom.code_chunks_prefix", "src/a.py", 50, "unchanged")] is False, (
        "the unchanged twin row survives"
    )
    assert repo.rows[("loom.code_chunks_second", "src/a.py", 50, "unchanged")] is True, (
        "the other model's copied row is gone"
    )


async def test_the_retire_that_leaves_the_served_model_out_also_leaves_its_prefix_twins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`include_served=False` retires other models only: the served table and its
    configured prefix twins (mirrors of the served-label rows) stay for the reconcile."""
    import importlib

    from server.code.store.index import CodeRepo
    from server.code.store.index.seed_copy import chunk_tables
    from server.core.vectors import code_tables
    from server.settings import settings

    embedder = importlib.import_module("server.embedding.embedder")
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "second": {"table": "loom.code_chunks_second", "dim": 4},
                "prefix:2:text-embedding-3-large": {
                    "table": "loom.code_chunks_prefix",
                    "dim": 2,
                },
            }
        ),
    )
    monkeypatch.setattr(
        embedder,
        "get_embedder",
        lambda: type("E", (), {"model_name": "text-embedding-3-large"})(),
    )
    code_tables.reset()
    ran: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"n": 1}

        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            ran.append((sql, params))

    try:
        await CodeRepo(_Ch()).seed_retire_chunks(
            _ORG,
            "code-feat",
            ["src/a.py"],
            max_version=7,
            include_served=False,
            served_model="text-embedding-3-large",
        )
    finally:
        code_tables.reset()
    assert chunk_tables() == [
        "loom.code_chunks",
        "loom.code_chunks_second",
        "loom.code_chunks_prefix",
    ]
    assert [sql.split()[2] for sql, _ in ran] == ["loom.code_chunks", "loom.code_chunks_second"]
    assert "embedding_model != {served_model:String}" in ran[0][0]


async def test_other_model_rows_are_retired_before_the_heal_can_move_the_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other-model retirement runs before `reconcile.heal` writes the file row, so a
    crash in the heal (a lost entry lease) cannot leave the copied other-model rows live
    with the path reading fresh; the retry repeats both idempotently."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    embedder = importlib.import_module("server.embedding.embedder")
    events: list[tuple[str, list[str]]] = []
    rows = {("loom.code_chunks_second", "src/a.py", 50): False}
    failing = True

    class _Repo:
        async def seed_retire_chunks(self, org: str, ns: str, paths: list[str], **kw: Any) -> int:
            events.append(("retire", list(paths)))
            for k in rows:
                if k[1] in paths:
                    rows[k] = True
            return 1

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **kw: Any) -> Any:
        events.append(("heal", list(paths)))
        if failing:
            raise RuntimeError("entry lease lost")
        stats = [type("S", (), {"path": p, "error": ""})() for p in paths]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def owe(*a: Any, **k: Any) -> None:
        return None

    async def resolved(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    _hold(seed.HEAL, base="code-main", copy_mark=100)
    with pytest.raises(RuntimeError, match="entry lease lost"):
        await seed._heal_batch(
            repo := _Repo(), _cfg(), "c" * 40, (["src/a.py"], {}, []), {}, None, None
        )
    assert events == [("retire", ["src/a.py"]), ("heal", ["src/a.py"])]
    assert rows[("loom.code_chunks_second", "src/a.py", 50)] is True

    failing = False
    await seed._heal_batch(repo, _cfg(), "c" * 40, (["src/a.py"], {}, []), {}, None, None)
    assert events == [
        ("retire", ["src/a.py"]),
        ("heal", ["src/a.py"]),
        ("retire", ["src/a.py"]),
        ("heal", ["src/a.py"]),
    ]


async def test_the_retire_can_be_bounded_to_the_copy_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.store.index import CodeRepo
    from server.code.store.index.seed_copy import chunk_tables
    from server.core.vectors import code_tables

    code_tables.reset()
    ran: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"n": 1}

        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            ran.append((sql, params))

    n = await CodeRepo(_Ch()).seed_retire_chunks(_ORG, "code-feat", ["src/a.py"], max_version=7)
    assert n == len(chunk_tables())
    assert all("version <= {max_v:UInt64}" in sql and params["max_v"] == 7 for sql, params in ran)


async def test_a_step_cannot_overwrite_a_later_running_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Files(_Repo):
        async def file_identities(self, org: str, ns: str) -> dict[str, Any]:
            return {}

    _hold(seed.EDGES, base="code-main")
    with pytest.raises(seed_state.SeedMoved):
        await seed._finish(_Files(), _cfg(), "c" * 40, "code-main")
    assert _doc()["phase"] == "edges", "a stale finish does not write over edges"

    _hold(seed.FINISH, base="code-main")
    with pytest.raises(seed_state.SeedMoved):
        await seed._drain_phase(_Repo(), _cfg(), "c" * 40, "code-main", None)
    assert _doc()["phase"] == "finish", "a stale dependents step does not write over finish"

    repo = _HealRepo(["src/a.py"])
    await _heal_world(monkeypatch, repo)
    _hold(seed.EDGES, base="code-main")
    with pytest.raises(seed_state.SeedMoved):
        await seed._heal_phase(repo, _cfg(), "c" * 40, {"base": "code-main"}, None, None)
    assert _doc()["phase"] == "edges", "a stale heal record does not write over edges"


async def test_a_refresh_keeps_a_seed_remembered_while_it_awaited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from server.code.app.index import id_seed

    id_seed.reset()
    reached, release = asyncio.Event(), asyncio.Event()

    async def read_all_versioned() -> dict[tuple[str, str], Any]:
        reached.set()
        await release.wait()
        return {}

    class _Repo:
        async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
            return {"git_head": {}}, 0

    monkeypatch.setattr(seed_state, "read_all_versioned", read_all_versioned)
    task = asyncio.create_task(id_seed.refresh(_Repo()))
    await reached.wait()
    id_seed.remember(_ORG, "code-feat", "code-main")
    release.set()
    await task
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_a_moved_head_rewinds_the_stored_phase_before_healing(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch that moved while stored in edges/dependents/finish rewinds the document to
    heal from the phase it is in; the phase-exact steps then run on real control state."""
    import importlib
    from types import SimpleNamespace

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")
    embedder = importlib.import_module("server.embedding.embedder")
    repos = importlib.import_module("server.code.domain.index.repos")
    from server.code.app.index import seed

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    calls = {"stale": 0}

    async def find_stale(repo_: Any, git_dir: str, org: str, ns: str, head: str, **_kw: Any) -> Any:
        calls["stale"] += 1
        stale = ["src/a.py"] if calls["stale"] == 1 else []
        return reconcile.ReconcileResult(head=head, stale=stale, missing={}, gone=[], tree_ok=True)

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        return reconcile.HealResult(attempted=len(paths), file_stats=[])

    async def owe(*_a: Any, **_kw: Any) -> None:
        return None

    async def resolved(*_a: Any, **_kw: Any) -> None:
        return None

    async def drain(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(remaining=0, files=0)

    async def finish_first(*_a: Any, **_kw: Any) -> str:
        return ("ready", 0)

    async def scope(cfg: Any, head: str) -> Any:
        return lambda path: True

    async def no_owed(repo_: Any, cfg: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(reconcile, "find_stale_paths", find_stale)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(reconcile, "drain_dependents_pending", drain)
    monkeypatch.setattr(bootstrap, "finish_first_index", finish_first)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    monkeypatch.setattr(seed, "_scope", scope)
    monkeypatch.setattr(seed, "_owed_record", no_owed)

    for stored in (seed.EDGES, seed.DEPENDENTS, seed.FINISH):
        calls["stale"] = 0
        _hold(stored, base="code-main", copy_mark=100, head="a" * 40)
        repo = _Repo()
        result = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
        assert result is not None, (stored, _doc())
        assert _doc()["phase"] == "done" and _doc().get("built_from") == "code-main", (
            stored,
            _doc(),
        )


async def test_a_changed_file_heal_without_a_copy_mark_does_not_retire_all_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleared document (no copy_mark) must not fall back to max_version=None, which would
    tombstone rows with no ceiling; the step stops as moved instead."""
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    embedder = importlib.import_module("server.embedding.embedder")
    calls: list[Any] = []

    class _Repo:
        async def seed_retire_chunks(self, *a: Any, **kw: Any) -> int:
            calls.append((a, kw))
            return 0

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        stats = [type("S", (), {"path": p, "error": ""})() for p in paths]
        return reconcile.HealResult(attempted=len(paths), file_stats=stats)

    async def owe(*_a: Any, **_kw: Any) -> None:
        return None

    async def resolved(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolved)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    _hold(seed.HEAL, base="code-main")
    with pytest.raises(seed_state.SeedMoved):
        await seed._heal_batch(_Repo(), _cfg(), "c" * 40, (["src/a.py"], {}, []), {}, None, None)
    assert calls == [], "no retirement ran without a copy mark"


async def test_a_delayed_copy_does_not_discard_a_branch_another_pass_published(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A pass that observed `copy` before another pass finished and published the
    branch must not resume and discard the published target over the base's rows: the
    target phase and generation are rechecked under the entry locks before any
    discard."""
    repos = importlib.import_module("server.code.domain.index.repos")
    locks = importlib.import_module("server.code.app.index.entry_lock")
    erasing = importlib.import_module("server.code.app.index.erasing")
    _hold(seed.COPY, base="code-main", epoch="e")

    class _CopyRepo(_Repo):
        async def seed_copy_table(self, t: Any, org: str, base: str, target: str) -> int:
            return 0

        async def seed_write_mark(self, org: str, ns: str) -> tuple[int, ...]:
            return (0,)

    repo = _CopyRepo({"code-main": {"git_head": {"value": "a" * 40}}})

    @contextlib.asynccontextmanager
    async def lock(org: str, ns: str, *, wait: bool) -> Any:
        if ns == "code-feat":
            # Another pass finished the build and published the branch while this
            # pass was delayed before taking the locks.
            seed_control.seed(_ORG, "code-feat", phase=seed_state.DONE, base="code-main", epoch="e")
            repo.state.setdefault("code-feat", {})["git_head"] = {"value": "b" * 40}
        yield None

    async def not_erasing(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(locks, "entry_lock", lock)
    monkeypatch.setattr(erasing, "being_erased", not_erasing)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    outcome = await seed._copy_phase(repo, _cfg(), "code-main", epoch="e")
    assert repo.discarded == [], "the published target was not discarded"
    assert repo.state["code-feat"]["git_head"]["value"] == "b" * 40
    assert seed_control.doc(_ORG, "code-feat")["phase"] == seed_state.DONE
    assert outcome is not None, "the stale pass stops with progress for the next pass"


async def test_the_copy_mark_covers_the_copied_rows_on_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mark is the greatest of the clock and the target's copied versions, so a replica
    clock step cannot leave copied rows above the ceiling."""
    import importlib

    repos = importlib.import_module("server.code.domain.index.repos")
    rows_mod = importlib.import_module("server.code.store.index.rows")
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    async def copy(repo: Any, cfg: Any, base: Any, **_kw: Any) -> str:
        return ""

    monkeypatch.setattr(seed, "copy", copy)
    monkeypatch.setattr(rows_mod, "version_now", lambda: 100)

    class _Target(_Repo):
        async def seed_write_mark(self, org: str, ns: str) -> tuple[int, ...]:
            return (123, 99)

    _hold(seed.COPY, base="code-main")
    await seed._copy_phase(_Target(), _cfg(), "code-main")
    assert _doc()["phase"] == "heal" and _doc()["copy_mark"] >= 123


async def test_the_retire_payload_short_circuits_on_no_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    class _Repo:
        async def seed_retire_chunks(self, *a: Any, **kw: Any) -> int:
            calls.append(("chunks", a, kw))
            return 0

    await seed._retire_payload(_Repo(), _cfg(), [])
    assert calls == []


async def test_a_restart_with_unread_seeds_keeps_the_rotated_commits_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import id_seed, ingest_pass
    from server.code.app.index import pass_budget as ingest_budget
    from server.workers import pass_context
    from tests.unit.test_code_ingest_pass_budget import _cfg as entry
    from tests.unit.test_code_ingest_pass_budget import _Clock, _wire_run

    id_seed.reset()
    _Seeds.down = True
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: "o/code-b:commits@abc")
    order = _wire_run(monkeypatch, [entry("code-a"), entry("code-b")], {}, _Clock())
    result = ingest_budget.CodeIngestResult()
    await ingest_pass._run(result)
    assert order == [] and result.partial
    assert result.resume == "o/code-b:commits"
    id_seed.reset()
    _Seeds.down = False


async def test_overlapping_refreshes_keep_a_seed_remembered_between_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from server.code.app.index import id_seed

    id_seed.reset()
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls = 0

    async def read_all_versioned() -> dict[tuple[str, str], Any]:
        nonlocal calls
        n = calls
        calls += 1
        if n < 2:
            entered[n].set()
            await release[n].wait()
        return {}

    class _Repo:
        async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
            return {"git_head": {}}, 0

    monkeypatch.setattr(seed_state, "read_all_versioned", read_all_versioned)
    first = asyncio.create_task(id_seed.refresh(_Repo()))
    await entered[0].wait()
    second = asyncio.create_task(id_seed.refresh(_Repo()))
    await asyncio.sleep(0)
    id_seed.remember(_ORG, "code-feat", "code-main")
    release[0].set()
    await asyncio.wait_for(first, 2)
    await asyncio.sleep(0)
    release[1].set()
    await asyncio.wait_for(second, 2)
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_seed_copy_writes_are_fenced_by_the_entry_lease() -> None:
    from server.code.app.index import entry_lock
    from server.code.store.index import CodeRepo
    from server.code.store.index.seed_copy import MANIFEST

    class _Lease:
        def __init__(self) -> None:
            self.held, self.holder = True, "holder"

    class _Ch:
        def __init__(self) -> None:
            self.executed = 0

        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"n": 1}

        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            self.executed += 1

    lease, ch = _Lease(), _Ch()
    with entry_lock.fenced(lease):
        lease.held = False
        with pytest.raises(entry_lock.EntryLockLost):
            await CodeRepo(ch).seed_copy_table(MANIFEST, _ORG, "code-main", "code-feat")
    assert ch.executed == 0


async def test_a_seed_control_write_under_a_lost_entry_lease_writes_nothing(
    seed_control: Any,
) -> None:
    from server.code.app.index import entry_lock

    class _Lease:
        def __init__(self) -> None:
            self.held, self.holder = True, "holder"

    _hold(seed.HEAL, base="code-main")
    rev = seed_control.rev(_ORG, "code-feat")
    lease = _Lease()
    with entry_lock.fenced(lease):
        lease.held = False
        with pytest.raises(entry_lock.EntryLockLost):
            await seed_state.advance(
                _ORG, "code-feat", seed.EDGES, expect=(seed.HEAL,), through="a"
            )
    assert seed_control.rev(_ORG, "code-feat") == rev
    assert _doc()["phase"] == seed.HEAL


async def test_a_give_up_refuses_when_another_pass_published_under_it(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that observed `choose` and found rows another pass published must not
    discard that published branch or start a full build over it: the `giving_up`
    reservation is refused, `SeedMoved` reaches the partial-progress handler in
    `build_step`, and the bootstrap leg runs no `index_slice`."""
    from server.code.app.index import bootstrap, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, RepoPass

    _hold(seed.CHOOSE, candidates=["code-main"], chunk_id_seed="code-main")
    detail = _doc()

    class _Published(_Repo):
        async def seed_target_rows(self, org: str, ns: str) -> int:
            seed_control.seed(
                _ORG,
                ns,
                phase=seed_state.DONE,
                base="code-main",
                chunk_id_seed="code-main",
                built_from="code-main",
                epoch=detail.get("epoch") or "e",
            )
            return 3

    repo = _Published({})
    full_build: list[str] = []

    async def index_slice(*_a: Any, **_kw: Any) -> dict[str, Any]:
        full_build.append("started")
        return {"done": 0, "total": 0, "stage": "indexing"}

    monkeypatch.setattr(bootstrap, "index_slice", index_slice)
    plan = RepoPass(_cfg(), repo, "c" * 40, "", True, bootstrap=True)
    from types import SimpleNamespace

    await ingest_pass._bootstrap_leg(
        plan,
        CodeIngestResult(),
        SimpleNamespace(stop_after=None),  # type: ignore[arg-type]
    )
    assert full_build == [], "the full build never starts over the published branch"
    assert repo.discarded == []
    body = _doc()
    assert body["phase"] == seed_state.DONE and body["chunk_id_seed"] == "code-main"


@pytest.mark.parametrize("phase", [seed.HEAL, seed.FINISH, seed_state.DONE])
async def test_a_stale_choose_give_up_does_not_settle_a_document_another_pass_moved(
    seed_control: Any, phase: str
) -> None:
    """A pass that observed `choose` (epoch E) and lost its base after another pass
    advanced or published the same-epoch document must stop on the refused `giving_up`
    reservation: the document is left as the other pass wrote it, not settled (which
    would drop its seed or end a mid-build pass)."""
    _hold(seed.CHOOSE, candidates=["code-main"], epoch="e")
    _hold(
        phase,
        base="code-main",
        chunk_id_seed="code-main",
        epoch="e",
        **({"head": "c" * 40} if phase == seed.FINISH else {}),
    )
    before = _doc()
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    with pytest.raises(seed_state.SeedMoved):
        await seed._give_up(repo, _cfg(), "no base qualifies", expect=(seed.CHOOSE,), epoch="e")
    assert repo.discarded == [] and repo.written == []
    assert _doc() == before
    assert seed_control.rev(_ORG, "code-feat") == 2


async def test_a_resumed_plain_choose_give_up_does_not_discard_the_full_build(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A plain `choose` give-up reserves `giving_up` with discard False. A pass that
    resumes it after a crash before settle must not reset the full build's cursor or
    discard the rows that build wrote."""
    _hold(seed.CHOOSE, candidates=["code-main"], epoch="e")
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    real_settle = seed_state.settle

    async def crash_settle(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before settle")

    monkeypatch.setattr(seed_state, "settle", crash_settle)
    with pytest.raises(RuntimeError):
        await seed._give_up(repo, _cfg(), "no base qualifies", expect=(seed.CHOOSE,), epoch="e")
    body = _doc()
    assert body["phase"] == seed_state.GIVING_UP
    assert body.get("discard") is False
    assert repo.discarded == [] and repo.written == []

    monkeypatch.setattr(seed_state, "settle", real_settle)
    await seed.build_step(_cfg(), repo, "c" * 40, result=None)
    assert repo.discarded == [], "a plain choose give-up has nothing to discard"
    assert not [w for w in repo.written if w[1] == "backfill_cursor:index"]
    assert await repo.get_state(_ORG, "code-feat", "backfill_cursor:index") == "12"
    assert _doc()["phase"] == seed_state.DONE


async def test_a_choose_give_up_with_leftover_rows_records_discard_and_resumes_it(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A `choose` give-up that found live rows records discard True; a resume after a
    crash before settle honours it, resetting the cursor and discarding the rows."""
    _hold(seed.CHOOSE, candidates=["code-main"], epoch="e")
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    real_settle = seed_state.settle

    async def crash_settle(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before settle")

    monkeypatch.setattr(seed_state, "settle", crash_settle)
    with pytest.raises(RuntimeError):
        await seed._give_up(
            repo,
            _cfg(),
            "the branch already holds rows",
            leftover=True,
            expect=(seed.CHOOSE,),
            epoch="e",
        )
    body = _doc()
    assert body["phase"] == seed_state.GIVING_UP
    assert body.get("discard") is True
    assert repo.discarded == ["code-feat"]

    monkeypatch.setattr(seed_state, "settle", real_settle)
    repo.discarded.clear()
    repo.written.clear()
    await seed.build_step(_cfg(), repo, "c" * 40, result=None)
    assert repo.discarded == ["code-feat"]
    assert any(w[1] == "backfill_cursor:index" and w[2] == "" for w in repo.written)
    assert _doc()["phase"] == seed_state.DONE


async def test_a_copy_give_up_records_discard_and_resumes_it(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A give-up observed past `choose` reserves `giving_up` with discard True; a resume
    after a crash before settle resets the full build cursor and discards its rows."""
    _hold(seed.COPY, base="code-main", epoch="e")
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    real_settle = seed_state.settle

    async def crash_settle(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before settle")

    monkeypatch.setattr(seed_state, "settle", crash_settle)
    with pytest.raises(RuntimeError):
        await seed._give_up(
            repo,
            _cfg(),
            "the base is no longer indexed here",
            expect=(seed.COPY,),
            epoch="e",
        )
    body = _doc()
    assert body["phase"] == seed_state.GIVING_UP
    assert body.get("discard") is True

    monkeypatch.setattr(seed_state, "settle", real_settle)
    repo.discarded.clear()
    repo.written.clear()
    repo.state.setdefault("code-feat", {})["backfill_cursor:index"] = {"value": "12"}
    await seed.build_step(_cfg(), repo, "c" * 40, result=None)
    assert repo.discarded == ["code-feat"]
    assert any(w[1] == "backfill_cursor:index" and w[2] == "" for w in repo.written)
    assert _doc()["phase"] == seed_state.DONE


@pytest.mark.seeding_read
async def test_a_copy_give_up_stops_on_another_incarnation_after_erase_and_re_add(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """The copy observed incarnation `old`; the namespace was erased and re-added (new
    document, incarnation `new`) and a fresh pass reached `copy` before the give-up. The
    incarnation check stops the stale give-up so the new pass's copy is left alone."""
    repos = importlib.import_module("server.code.domain.index.repos")
    _hold(seed.COPY, base="code-main", epoch="old")

    async def refused(repo: Any, cfg: Any, base: Any, **_kw: Any) -> str:
        seed_control.seed(_ORG, cfg.namespace, phase=seed.COPY, base="code-main", epoch="new")
        return "the base is being erased"

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "copy", refused)
    repo = _Watched({}, monkeypatch)
    await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert repo.discarded == [] and repo.gated == []
    assert not [w for w in repo.written if w[1] == "backfill_cursor:index"]
    body = _doc()
    assert body["phase"] == seed.COPY and body["epoch"] == "new"


async def test_a_give_up_stops_on_another_incarnation(seed_control: Any) -> None:
    """The reservation is checked on the incarnation and phase observed: a document of
    another incarnation is not turned into a give-up."""
    _hold(seed.HEAL, base="code-main", epoch="old")
    repo = _Repo()
    with pytest.raises(seed_state.SeedMoved):
        await seed._give_up(repo, _cfg(), "why", expect=(seed.HEAL,), epoch="other")
    assert repo.discarded == []
    assert _doc()["phase"] == seed.HEAL


async def test_a_refresh_does_not_clear_a_seed_that_published_while_it_read(
    seed_control: Any,
) -> None:
    """Refresh reads the documents, then the heads; a seed published between the two is
    a `done` document, and the refresh must not settle it or drop its chunk-id seed."""
    from server.code.app.index import id_seed

    _hold(seed.HEAL, base="code-main", chunk_id_seed="code-main", carried_from="code-main")

    class _Publishing(_StateRepo):
        async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
            await seed_state.complete(_ORG, "code-feat", built_from="code-main")
            return await super().state_rows_for_keys(keys, pairs)

    repo = _Publishing({"code-feat": {"git_head": {"value": "c" * 40}}})
    id_seed.reset()
    await id_seed.refresh(repo)
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    assert _doc()["phase"] == seed_state.DONE and _doc()["chunk_id_seed"] == "code-main"
    id_seed.reset()


async def test_a_refresh_does_not_complete_a_finish_over_another_head(
    seed_control: Any,
) -> None:
    """A `finish` document publishes only at the head it recorded: a head written by
    something else leaves the document alone."""
    from server.code.app.index import id_seed

    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head="b" * 40)
    repo = _StateRepo({"code-feat": {"git_head": {"value": "c" * 40, "detail": "seeded"}}})
    id_seed.reset()
    await id_seed.refresh(repo)
    assert _doc()["phase"] == seed.FINISH
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_changed_file_cleanup_follows_the_served_label_not_the_default_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A served label mapped to its own table: the cleanup leaves that table and its
    prefix twins, retires other models' tables and the default table's other labels."""
    from server.code.store.index import CodeRepo
    from server.core.vectors import code_tables
    from server.settings import settings

    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "served-model": {"table": "loom.code_chunks_served", "dim": 4},
                "prefix:2:served-model": {"table": "loom.code_chunks_twin", "dim": 2},
                "second": {"table": "loom.code_chunks_second", "dim": 4},
            }
        ),
    )
    code_tables.reset()
    ran: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"n": 1}

        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            ran.append((sql, params))

    try:
        await CodeRepo(_Ch()).seed_retire_chunks(
            _ORG,
            "code-feat",
            ["src/a.py"],
            max_version=7,
            include_served=False,
            served_model="served-model",
        )
    finally:
        code_tables.reset()
    assert [sql.split()[2] for sql, _ in ran] == ["loom.code_chunks", "loom.code_chunks_second"]
    default_sql, default_params = ran[0]
    assert "embedding_model != {served_model:String}" in default_sql
    assert default_params["served_model"] == "served-model"


async def test_changed_file_cleanup_filters_the_served_label_in_the_default_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the served label unmapped, the default table's rows of the served model stay
    for the reconcile and its other labels are retired: one statement, the label filter."""
    from server.code.store.index import CodeRepo
    from server.core.vectors import code_tables
    from server.settings import settings

    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "second": {"table": "loom.code_chunks_second", "dim": 4},
                "prefix:2:text-embedding-3-large": {
                    "table": "loom.code_chunks_prefix",
                    "dim": 2,
                },
            }
        ),
    )
    code_tables.reset()
    ran: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"n": 1}

        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            ran.append((sql, params))

    try:
        await CodeRepo(_Ch()).seed_retire_chunks(
            _ORG,
            "code-feat",
            ["src/a.py"],
            max_version=7,
            include_served=False,
            served_model="text-embedding-3-large",
        )
    finally:
        code_tables.reset()
    assert [sql.split()[2] for sql, _ in ran] == ["loom.code_chunks", "loom.code_chunks_second"]
    assert "embedding_model != {served_model:String}" in ran[0][0]
    assert ran[0][1]["served_model"] == "text-embedding-3-large"


async def test_error_payloads_are_only_paths_with_a_live_copied_payload() -> None:
    """An error file whose payload was already retired has no live row and is not returned
    again; the query checks every copied table."""
    from server.code.store.index import CodeRepo

    asked: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append((sql, params))
            if "loom.code_files FINAL" in sql:
                return [{"path": "src/live.py"}, {"path": "src/gone.py"}]
            return [{"path": "src/live.py"}]

    out = await CodeRepo(_Ch()).seed_error_payloads(_ORG, "code-feat", 100)
    assert out == ["src/live.py"]
    union_sql, union_params = asked[-1]
    assert "loom.code_symbols FINAL" in union_sql
    assert "loom.code_contract_facets FINAL" in union_sql
    assert "version" not in union_sql and "mark" not in union_params, "no ceiling on the payload"


async def test_error_payloads_resume_checks_the_contract_facets_after_chunks_and_symbols() -> None:
    """A cleanup interrupted after chunks and symbols were retired but before the copied
    contract facets were tombstoned still finds the path live and resumes on the rest."""
    from server.code.store.index import CodeRepo

    class _Ch:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "loom.code_files FINAL" in sql:
                return [{"path": "src/a.py"}]
            if "loom.code_contract_facets FINAL" in sql:
                return [{"path": "src/a.py"}]
            return []

    out = await CodeRepo(_Ch()).seed_error_payloads(_ORG, "code-feat", 100)
    assert out == ["src/a.py"], "the live contract facet keeps the path in cleanup"


async def test_a_retire_of_error_payloads_without_a_copy_mark_stops(seed_control: Any) -> None:
    _hold(seed.HEAL, base="code-main")
    with pytest.raises(seed_state.SeedMoved):
        await seed._retire_error_payloads(_Repo(), _cfg(), {}, "c" * 40)


async def test_the_edge_pass_without_a_copy_mark_stops(seed_control: Any) -> None:
    _hold(seed.HEAL, base="code-main")
    with pytest.raises(seed_state.SeedMoved):
        await seed._edges_phase(_Repo(), _cfg(), "c" * 40, {"base": "code-main"}, None)


@pytest.mark.parametrize("phase", ["heal", "finish"], ids=["heal", "finish"])
async def test_a_refresh_leaves_a_seed_whose_head_a_manual_reindex_moved(
    seed_control: Any, phase: str
) -> None:
    """Thread 4960819457: `code.reindex` moved the watermark while the seed was open; the
    head's detail names the manual move, not a build publication. Refresh must not settle
    the running phase or complete the finish over it: the seed keeps its chunk-id seed
    until the build heals and publishes its own head."""
    from server.code.app.index import id_seed

    head = "c" * 40
    _hold(phase, base="code-main", chunk_id_seed="code-main", head=head)
    repo = _StateRepo(
        {"code-feat": {"git_head": {"value": head, "detail": "code.reindex (was bbbbbbbbbbbb)"}}}
    )
    id_seed.reset()
    await id_seed.refresh(repo)
    assert _doc()["phase"] == phase, "the manual watermark did not settle the seed"
    assert _doc()["chunk_id_seed"] == "code-main", "the inherited seed was not discarded"
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_a_refresh_reads_the_head_and_its_detail_from_one_row_version(
    seed_control: Any,
) -> None:
    """Review 4975310250: the refresh read the head, then its detail. The heal's
    stale-head repair ran between the two and cleared both at the next version: the old head
    beside the new empty detail read as a legacy publication, HEAL became done and the
    inherited seed went. The head and detail are one statement now: the refresh sees the
    row as it was (a manual reindex's head, no publication) and, whatever the repair does
    after, never pairs it with a detail of another version."""
    from server.code.app.index import id_seed

    head = "c" * 40
    _hold(seed.HEAL, base="code-main", chunk_id_seed="code-main", head=head)
    reads: list[str] = []

    class _Repairing(_StateRepo):
        async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
            reads.append("rows")
            rows = await super().state_rows_for_keys(keys, pairs)
            # the repair lands once the read is out: the next version has no head, no detail
            self.state["code-feat"]["git_head"] = {"value": "", "detail": ""}
            return rows

        async def state_values_for_keys(self, keys: Any) -> Any:
            reads.append("values")
            raise AssertionError("a second statement reads the head")

        async def state_details(self, pairs: Any, keys: Any) -> Any:
            reads.append("details")
            raise AssertionError("a second statement reads the detail")

    repo = _Repairing(
        {"code-feat": {"git_head": {"value": head, "detail": "code.reindex (was bbbbbbbbbbbb)"}}}
    )
    id_seed.reset()
    await id_seed.refresh(repo)
    assert reads == ["rows"], "head and detail come from one statement"
    assert _doc()["phase"] == seed.HEAL, "no legacy publication was read from a split row"
    assert _doc()["chunk_id_seed"] == "code-main"
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_a_finish_completion_that_fails_is_taken_by_the_next_refresh(
    seed_control: Any,
) -> None:
    """The refresh's completion is one write: when it fails the document is left at
    `finish`, the process stays unknown, and the next refresh completes it."""
    from server.code.app.index import id_seed

    head = "c" * 40
    _hold(seed.FINISH, base="code-main", chunk_id_seed="code-main", head=head)
    repo = _StateRepo({"code-feat": {"git_head": {"value": head, "detail": "seeded"}}})
    id_seed.reset()
    seed_control.fail_writes = True
    await id_seed.refresh(repo)
    assert _doc()["phase"] == seed.FINISH and id_seed.unknown()

    seed_control.fail_writes = False
    await id_seed.refresh(repo)
    assert _doc()["phase"] == seed_state.DONE and _doc()["chunk_id_seed"] == "code-main"
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


async def test_a_give_up_with_nothing_reserved_ends_cleanly_or_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No document: the give-up returns and the full build starts. A `done` or unknown
    document: it stops with SeedMoved. Neither reaches the reservation's ownership recheck."""
    docs: dict[str, Any] = {"doc": None}

    async def read(org: str, ns: str) -> Any:
        return docs["doc"]

    monkeypatch.setattr(seed.seed_state, "read", read)
    await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")

    class _Doc:
        body: dict[str, str] = {}

    for phase in ("done", "unknown"):
        doc = _Doc()
        doc.body = {"phase": phase, "epoch": "e1"}
        docs["doc"] = doc
        with pytest.raises(seed.seed_state.SeedMoved):
            await seed._give_up(_Repo(), _cfg(), "the base is no longer an index here")


async def test_a_retry_whose_ingest_raises_keeps_the_path_owed_until_its_tries_are_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4987067278: a resume at an error row with no verdict, the ingest raising
    again. The heal counts the attempt and records the exception, and returns no stats
    for the file: the row and the copied payload are as they were. The path stays owed
    (the heal does not advance past it, the build does not publish the copied chunk),
    and the try it spent counts, so a path that never ingests is retired, not retried for
    ever."""
    tries: dict[str, int] = {}
    retired, ingested = await _resume_unrecorded(
        monkeypatch, [], ["src/boom.rb"], owed=1, tries=tries
    )
    assert ingested == [["src/boom.rb"]] and retired == []
    assert tries == {"src/boom.rb": 1}
    assert seed._PAYLOAD_EMPTY not in _doc(), "no verdict: the ingest decided nothing"

    retired, ingested = await _resume_unrecorded(
        monkeypatch, [], ["src/boom.rb"], owed=0, tries=tries
    )
    assert retired == [("src/boom.rb", True)], "the second try is spent: the stale payload goes"
    assert _doc()[seed._PAYLOAD_EMPTY] == {"src/boom.rb": 1}


async def test_the_unsettled_error_payload_holds_the_heal_and_its_tries_survive_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heal phase returns the unsettled path as owed (so it never reaches the edges
    or the publication) and persists the attempt in the document."""
    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")

    async def heal(repo_: Any, cfg: Any, head: str, paths_: list[str], **_kw: Any) -> Any:
        return reconcile.HealResult(attempted=len(paths_), file_stats=[])

    async def owe(*_a: Any, **_k: Any) -> None:
        return None

    async def scope(cfg: Any, head: str) -> Any:
        return lambda path: True

    class _Crashed(_Repo):
        async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
            return ["src/boom.rb"]

    async def tombstone_file(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(seed, "_scope", scope)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    head = "c" * 40
    _hold(seed.HEAL, base="code-main", copy_mark=100, head=head)
    owed = await seed._heal_phase(_Crashed({}), _cfg(), head, _doc(), None, None)
    assert owed == 1, "the path is owed, so the build neither advances nor publishes"
    assert _doc()[seed._ERROR_TRIES] == {"src/boom.rb": 1}
    assert _doc()["phase"] == seed.HEAL


async def test_a_verdict_of_an_earlier_ingest_does_not_stand_for_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4987067281: head A kept a copied chunk, wrote a new one and degraded on its
    edges (verdict 0); the branch moved on and was rewound for head B, whose ingest of the
    same path failed chunking, and the call stopped before its verdict (1) landed. The
    restart read A's 0 as B's and published the copied chunk. Each ingest starts from no
    verdict for its paths, so the restart ingests the path again."""
    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")
    seen: list[dict[str, Any]] = []

    async def owe(*_a: Any, **_k: Any) -> None:
        return None

    async def heal(repo_: Any, cfg: Any, head: str, paths: list[str], **_kw: Any) -> Any:
        seen.append(dict(_doc().get(seed._PAYLOAD_EMPTY) or {}))
        raise _StoppedBeforeTheVerdict("the call died after the ingest wrote its error row")

    async def tombstone_file(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    monkeypatch.setattr(embedder, "get_embedder", lambda: type("E", (), {"model_name": "m"})())
    _hold(seed.HEAL, base="code-main", copy_mark=100, payload_empty={"src/a.rb": 0, "src/z.rb": 0})
    with pytest.raises(_StoppedBeforeTheVerdict):
        await seed._heal_batch(
            _HealRepo(["src/a.rb"]), _cfg(), "d" * 40, (["src/a.rb"], {}, []), {}, None, None
        )
    assert seen == [{"src/z.rb": 0}], "the ingest of a.rb ran with no verdict standing for it"
    assert _doc()[seed._PAYLOAD_EMPTY] == {"src/z.rb": 0}, (
        "a path the batch did not ingest keeps its"
    )

    ingested: list[list[str]] = []

    async def heal_again(repo_: Any, cfg: Any, head: str, paths_: list[str], **_kw: Any) -> Any:
        ingested.append(list(paths_))
        return reconcile.HealResult(attempted=len(paths_), file_stats=[_stat("src/a.rb", "")])

    class _Restart(_Repo):
        async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
            return ["src/a.rb"]

    monkeypatch.setattr(reconcile, "heal", heal_again)
    await seed._retire_error_payloads(_Restart({}), _cfg(), {}, "d" * 40)
    assert ingested == [["src/a.rb"]], "the restart ingests the path again"


class _StoppedBeforeTheVerdict(Exception):
    pass


async def test_error_payloads_count_a_payload_whatever_its_version() -> None:
    """Review 4987067283: payload rows an earlier heal of this build wrote (above the copy
    mark) are owed the same cleanup as the copy's, so the query does not bound them by the
    mark: only the error row is."""
    from server.code.store.index import CodeRepo

    asked: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append((sql, params))
            if "loom.code_files FINAL" in sql:
                return [{"path": "src/replaced.py"}]
            return [{"path": "src/replaced.py"}]

    assert await CodeRepo(_Ch()).seed_error_payloads(_ORG, "code-feat", 100) == ["src/replaced.py"]
    files_sql, _ = asked[0]
    union_sql, union_params = asked[-1]
    assert "version > {mark:UInt64}" in files_sql, "the error row is the one above the mark"
    assert "version" not in union_sql and "mark" not in union_params, "the payload is not"


class _Manual:
    """The `CodeRepo` of a pass planning one entry whose head a manual writer moved."""

    detail = "code.reindex (was aaaaaaaaaaaa)"

    async def get_states(self, org: str, ns: str, keys: Any) -> dict[str, str]:
        return {"git_head": "b" * 40}

    async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
        rows = {(o, n): {"value": "b" * 40, "detail": type(self).detail} for o, n in pairs or []}
        return {key: rows for key in keys}, 0


async def _plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, repo: Any) -> Any:
    from server.code.app.index import bootstrap, gitrepo, ingest_pass, registry, tier_lags
    from server.code.app.index.pass_budget import CodeIngestResult

    store = importlib.import_module("server.code.store.index")
    cfg = repo_config(org=_ORG, namespace="code-feat", source="registry", git_dir=str(tmp_path))

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def fetched(*_a: Any, **_k: Any) -> bool:
        return True

    async def head_sha(*_a: Any, **_k: Any) -> str:
        return "b" * 40

    monkeypatch.setattr(store, "CodeRepo", repo)
    monkeypatch.setattr(registry, "ensure_registered", nothing)
    monkeypatch.setattr(bootstrap, "restrict_if_restricted", nothing)
    monkeypatch.setattr(ingest_pass, "fetch_entry", fetched)
    monkeypatch.setattr(ingest_pass, "_publish_clone_head", nothing)
    monkeypatch.setattr(gitrepo, "head_sha", head_sha)
    monkeypatch.setattr(tier_lags, "publish", nothing)
    return await ingest_pass._run_repo(cfg, CodeIngestResult())


@pytest.mark.seeding_read
async def test_a_manual_head_under_a_healing_build_takes_the_builds_step_not_a_walk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Review 4987067285: `code.reindex` started while the document was at `choose` and
    landed when the build had moved on to `heal`. The head is no publication (the read
    gate stays closed), and a pass that planned a walk from it never reached the build's
    step: the stale head would never be repaired. The entry is planned into the build's
    own leg, which clears it (`seed._repair_stale_head`)."""
    _Manual.detail = "code.reindex (was aaaaaaaaaaaa)"
    _hold(seed.HEAL, base="code-main", copy_mark=100, head="b" * 40)
    plan = await _plan(monkeypatch, tmp_path, _Manual)
    assert plan.bootstrap and not plan.walk, "the build owns the entry until it publishes"


class _Rewound:
    """The `CodeRepo` of a pass planning one entry whose watermark (`h1`, detail `seeded`) is
    a seeded finish's, under a document a rewind advanced to `heal` at the moved head."""

    async def get_states(self, org: str, ns: str, keys: Any) -> dict[str, str]:
        return {"git_head": "a" * 40}

    async def state_rows_for_keys(self, keys: Any, pairs: Any = None) -> Any:
        rows = {(o, n): {"value": "a" * 40, "detail": "seeded"} for o, n in pairs or []}
        return {key: rows for key in keys}, 0


@pytest.mark.seeding_read
@pytest.mark.parametrize("phase", [seed.COPY, seed.HEAL, seed.EDGES, seed.DEPENDENTS])
async def test_a_seeded_head_under_a_phase_before_the_finish_takes_the_builds_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, phase: str
) -> None:
    """Review 4987222487: a rewind died after it advanced the document to `heal` and before
    it cleared `git_head`. The `seeded` watermark of the earlier finish is still there, under
    copied rows the heal rewrites. It is no publication in any phase before `finish`: the
    read gate is closed and the entry is planned into the build's leg, whose step repairs the
    stale head, not into a walk of commits over it."""
    _hold(phase, base="code-main", copy_mark=100, head="b" * 40)
    plan = await _plan(monkeypatch, tmp_path, _Rewound)
    assert plan.bootstrap and not plan.walk and not plan.pending
    from server.code.app import common

    assert await common.seeding(_ORG, "code-feat") is True


@pytest.mark.seeding_read
async def test_a_head_a_build_published_is_walked_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    _Manual.detail = "seeded"
    _hold(seed.FINISH, base="code-main", copy_mark=100, head="b" * 40)
    plan = await _plan(monkeypatch, tmp_path, _Manual)
    assert plan.walk and not plan.bootstrap


async def test_a_worker_whose_seed_read_failed_writes_the_seed_another_worker_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4987067286: this worker loaded the seeds while the branch was at `choose`
    (none), a second worker finished the branch with an inherited seed, and this worker's
    next read failed and kept its map. The entry was written with the branch's name and
    lost the ids its copied chunks carry. The owner reads its own document before it
    writes."""
    from server.code.app.index import id_seed

    id_seed.reset(loaded=True)
    _hold(seed_state.DONE, chunk_id_seed="code-main")
    _Seeds.down = True
    try:
        order, _ = await _pass(monkeypatch)
        assert order == ["commits:code-feat"]
        assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    finally:
        _Seeds.down = True
        id_seed.reset()


async def test_an_entry_whose_seed_document_cannot_be_read_is_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import id_seed

    async def down(org: str, ns: str) -> dict[str, Any]:
        raise RuntimeError("keeper down")

    id_seed.reset(loaded=True)
    monkeypatch.setattr(seed_state, "body", down)
    _Seeds.down = False
    try:
        order, result = await _pass(monkeypatch)
        assert order == [] and result.partial
        assert (_ORG, "code-feat") in result.unserved
    finally:
        _Seeds.down = True
        id_seed.reset()
