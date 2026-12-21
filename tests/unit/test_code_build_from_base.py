"""The build from a base: which base it takes, when it gives up and what it leaves then, and
the leases it writes under. What a build ends with is held
against a full build in `tests/integration/test_code_build_from_base.py`."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import time
from typing import Any

import pytest

from server.code.app.index import seed, seed_state
from tests.unit.claims_fake import HeldLease
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def seed_leases(monkeypatch: pytest.MonkeyPatch) -> list[HeldLease]:
    """The leases taken, one live holder a name: a name held answers None, as the store."""
    taken: list[HeldLease] = []

    async def take(name: str, **_: Any) -> HeldLease | None:
        if any(held.name == name and not held.released for held in taken):
            return None
        taken.append(HeldLease(name))
        return taken[-1]

    monkeypatch.setattr("server.core.leases.take", take)
    return taken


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

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return self.state.get(ns, {})

    async def get_state(self, org: str, ns: str, key: str) -> str:
        row = self.state.get(ns, {}).get(key) or {}
        return str(row.get("value") or "")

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

    async def seed_discard(self, org: str, ns: str) -> None:
        self.discarded.append(ns)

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

    async def _tree(cfg: Any, head: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(mod, "entry_lock", _no_lock)
    monkeypatch.setattr(erasing, "being_erased", _not_erasing)
    monkeypatch.setattr(seed, "_tree_in_scope", _tree)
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
    assert await seed.copy(repo, target, base, "b" * 40) == "busy"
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


async def test_a_resumed_step_binds_the_seed_another_process_chose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process reads CHOOSE when loading entries, waits while another copies the base
    and stops in the repair, then resumes on its document. Only the chooser remembered the
    seed locally; the step must bind `chunk_id_seed` from the current document before
    healing, so unchanged chunks keep their identifiers across processes."""
    from server.code.app.index import id_seed

    head = "c" * 40
    _hold(seed.REPAIR, base="code-main", chunk_id_seed="code-main", head=head)
    id_seed.reset()  # this process never saw the chooser's remember

    async def stop(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("the heal stops here")

    async def held(*_a: Any) -> bool:
        return True

    monkeypatch.setattr(seed, "_repair", stop)
    monkeypatch.setattr("server.code.app.index.gitrepo.has_commit", held)
    with pytest.raises(RuntimeError, match="stops here"):
        await seed.build_step(_cfg(), _Repo(), head, result=None)
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    id_seed.reset()


@pytest.mark.parametrize("in_time", [False, True], ids=["cut", "in-time"])
async def test_a_queue_the_budget_left_is_owed_and_one_that_binds_nothing_is_not(
    monkeypatch: pytest.MonkeyPatch, in_time: bool
) -> None:
    """A pass that had no time left got nothing done, and the branch is not finished over its
    queue. A pass that had the time and got nothing done leaves the queue to the reconcile of
    the finished branch."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult

    stop = time.monotonic() + (600 if in_time else 0.5)
    pending = {"paths": ["src/a.py"], "dropped_total": 0}
    repo = _Repo(
        {"code-feat": {"dependents_pending": {"value": "1", "detail": json.dumps(pending)}}}
    )
    binding: list[int] = []

    async def one_pass(repo_: Any, cfg: Any, head: str, result: Any, **kw: Any) -> None:
        if not kw["files_only"]:
            binding.append(1)
            if not in_time:
                await asyncio.sleep(max(0.0, stop - time.monotonic()) + 0.01)
        counts = ("missing", "stale", "gone", "healed", "gone_tombstoned")
        detail = {"tree_ok": True, **dict.fromkeys(counts, 0)}
        await repo_.set_state(cfg.org, cfg.namespace, "reconcile", "0", json.dumps(detail))

    monkeypatch.setattr(ingest_pass, "_maybe_reconcile", one_pass)
    left = await seed._repair(repo, _cfg(), "a" * 40, CodeIngestResult(), stop)
    assert binding == [1]
    assert left == (0 if in_time else 1)


async def _repair_with(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any],
    record: dict[str, Any],
    stop: float | None = None,
) -> tuple[int | None, list[str], list[bool]]:
    """`seed._repair` over a reconcile that writes `record` on every call: what it answers,
    the reasons it gave up, and the calls it made (`files_only`)."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult

    repo = _Repo({"code-feat": state})
    calls: list[bool] = []
    reasons: list[str] = []

    async def one_pass(repo_: Any, cfg: Any, head: str, result: Any, **kw: Any) -> None:
        calls.append(kw["files_only"])
        await asyncio.sleep(0)
        await repo_.set_state(cfg.org, cfg.namespace, "reconcile", "0", json.dumps(record))

    async def gave_up(repo_: Any, cfg: Any, why: str, **_: Any) -> None:
        reasons.append(why)

    monkeypatch.setattr(ingest_pass, "_maybe_reconcile", one_pass)
    monkeypatch.setattr(seed, "_give_up", gave_up)
    left = await asyncio.wait_for(
        seed._repair(repo, _cfg(), "a" * 40, CodeIngestResult(), stop), timeout=5
    )
    return left, reasons, calls


_COUNTS = ("missing", "stale", "gone", "healed", "gone_tombstoned")


async def test_a_reconcile_that_makes_nothing_smaller_gives_the_branch_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An owed record the call cannot settle, with no deadline and nothing the counts of the
    reconcile name: the branch takes the full build, instead of measuring it again in every
    call."""
    from server.code.app.index.dependents import OWED_KEY

    owed = {"paths": {"src/a.py": [["f", "1"]]}}
    state = {OWED_KEY: {"value": "1", "detail": json.dumps(owed)}}
    record = {"tree_ok": True, **dict.fromkeys(_COUNTS, 0)}
    left, reasons, calls = await _repair_with(monkeypatch, state, record)
    assert left is None and len(reasons) == 1
    assert calls == [True, False]


async def test_a_call_that_indexed_none_of_the_files_left_out_gives_the_branch_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two files are missing and the call attempted one, which failed: the files behind it
    would never be tried while it keeps failing."""
    record = {"tree_ok": True, **dict.fromkeys(_COUNTS, 0), "missing": 2}
    left, reasons, calls = await _repair_with(monkeypatch, {}, record)
    assert left is None and len(reasons) == 1
    assert calls == [True]


async def test_a_call_the_budget_cut_before_any_file_goes_on_in_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {"tree_ok": True, **dict.fromkeys(_COUNTS, 0), "missing": 2}
    left, reasons, _ = await _repair_with(monkeypatch, {}, record, time.monotonic() - 1)
    assert left == 2 and reasons == []


async def test_a_branch_whose_files_cannot_be_listed_gets_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {"tree_ok": False, **dict.fromkeys(_COUNTS, 0)}
    left, reasons, calls = await _repair_with(monkeypatch, {}, record)
    assert left is None and len(reasons) == 1
    assert calls == [True]


async def test_the_files_the_copy_left_out_are_read_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replica that has not seen the copy would show every file of the base as left out,
    and owe all their symbols: the read of the branch's files is as the reads beside it."""
    from server.code.app.index import reconcile
    from server.code.store.index import seed_copy
    from server.core.ch import sequential_reads_active

    class _Branch(_Repo):
        ordered: list[bool] = []

        async def file_identities(self, org: str, ns: str) -> Any:
            if ns == "code-feat":
                self.ordered.append(sequential_reads_active())
            return [("src/a.py", "", "1")] if ns == "code-main" else []

        async def seed_write_mark(self, org: str, ns: str) -> tuple[int, ...]:
            return ()

        async def seed_displaced(self, org: str, ns: str, model: str) -> list[Any]:
            return []

        async def seed_unsettled(self, org: str, ns: str, model: str) -> set[str]:
            return set()

        async def seed_unbound_paths(self, org: str, base: str, ns: str) -> list[str]:
            return []

    async def keys(*_a: Any) -> dict[str, Any]:
        return {}

    async def carried(*_a: Any) -> str:
        return ""

    monkeypatch.setattr(seed_copy, "seed_tables", lambda: [])
    monkeypatch.setattr(reconcile, "symbol_keys", keys)
    monkeypatch.setattr(seed, "_carry", carried)
    repo = _Branch({"code-main": {"git_head": {"value": "a" * 40}}})
    assert await seed._copied(repo, _cfg(), "code-main", "b" * 40, {}) == ""
    assert _Branch.ordered == [True]


async def test_a_give_up_after_the_copy_discards_what_the_copy_left() -> None:
    """Rows copied from the base stay live under the branch; a give-up hands it to the
    full build, whose manifest must not carry them. A full build resumes from the file
    cursor, so a discard that leaves the cursor at its mark tombstones files it will not
    index again: the cursor goes back with the rows."""
    repo = _Repo()
    _hold(seed.REPAIR, base="code-main")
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
    _hold(seed.REPAIR, base="code-main")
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


async def test_an_offer_records_only_the_candidates_it_offered(seed_control: Any) -> None:
    """The branch's own first step decides from the candidates it was offered."""
    await seed.offer(_ORG, "code-feat", ["code-main"])
    assert set(_doc()) == {"phase", "candidates", "at"}
    assert _doc()["phase"] == "choose" and _doc()["candidates"] == ["code-main"]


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

    async def lost(git_dir: str, sha: str) -> bool:
        return False

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_repair", heal)
    monkeypatch.setattr("server.code.app.index.gitrepo.has_commit", lost)
    _hold(seed.REPAIR, base="code-main")
    repo = _Repo()
    discard = repo.seed_discard

    async def then_fail(org: str, ns: str) -> None:  # the next write of the give-up fails
        await discard(org, ns)
        seed_control.fail_writes = True

    monkeypatch.setattr(repo, "seed_discard", then_fail)
    with pytest.raises(RuntimeError):
        await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    seed_control.fail_writes = False
    monkeypatch.setattr(repo, "seed_discard", discard)
    assert repo.discarded == ["code-feat"]
    assert _doc()["phase"] == "giving_up"

    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert healed == []
    assert repo.discarded == ["code-feat", "code-feat"]
    assert _doc()["phase"] == "done" and "clone" in _doc()["full"]
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert repo.discarded == ["code-feat", "code-feat"]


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
            await CodeRepo(ch).seed_copy_table(
                MANIFEST, _ORG, "code-main", "code-feat", "a" * 40, ["src/a.py"], 1, 2
            )
    assert ch.executed == 0


async def test_a_seed_control_write_under_a_lost_entry_lease_writes_nothing(
    seed_control: Any,
) -> None:
    from server.code.app.index import entry_lock

    class _Lease:
        def __init__(self) -> None:
            self.held, self.holder = True, "holder"

    _hold(seed.REPAIR, base="code-main")
    rev = seed_control.rev(_ORG, "code-feat")
    lease = _Lease()
    with entry_lock.fenced(lease):
        lease.held = False
        with pytest.raises(entry_lock.EntryLockLost):
            await seed_state.advance(_ORG, "code-feat", seed.COPY, expect=(seed.REPAIR,))
    assert seed_control.rev(_ORG, "code-feat") == rev
    assert _doc()["phase"] == seed.REPAIR


async def test_a_resumed_plain_choose_give_up_does_not_discard_the_full_build(
    monkeypatch: pytest.MonkeyPatch, seed_control: Any
) -> None:
    """A plain `choose` give-up reserves `giving_up` with discard False. A pass that
    resumes it after a crash before settle must not reset the full build's cursor or
    discard the rows that build wrote."""
    _hold(seed.CHOOSE, candidates=["code-main"])
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    real_settle = seed_state.settle

    async def crash_settle(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before settle")

    monkeypatch.setattr(seed_state, "settle", crash_settle)
    with pytest.raises(RuntimeError):
        await seed._give_up(repo, _cfg(), "no base qualifies")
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
    _hold(seed.CHOOSE, candidates=["code-main"])
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    real_settle = seed_state.settle

    async def crash_settle(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before settle")

    monkeypatch.setattr(seed_state, "settle", crash_settle)
    with pytest.raises(RuntimeError):
        await seed._give_up(repo, _cfg(), "the branch already holds rows", leftover=True)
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
    _hold(seed.COPY, base="code-main")
    repo = _Repo({"code-feat": {"backfill_cursor:index": {"value": "12"}}})
    real_settle = seed_state.settle

    async def crash_settle(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before settle")

    monkeypatch.setattr(seed_state, "settle", crash_settle)
    with pytest.raises(RuntimeError):
        await seed._give_up(repo, _cfg(), "the base is no longer indexed here")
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


@pytest.mark.parametrize("phase", ["", seed_state.DONE])
async def test_a_give_up_of_a_document_that_moved_on_discards_nothing(phase: str) -> None:
    """The document was erased, or a refresh settled it: the next call reads what is there."""
    if phase:
        _hold(phase, base="code-main")
    repo = _Repo()
    with pytest.raises(seed_state.SeedMoved):
        await seed._give_up(repo, _cfg(), "the base is no longer an index here")
    assert repo.discarded == [] and repo.written == []


async def test_a_second_pass_leaves_a_branch_that_is_being_built(
    seed_leases: list[HeldLease], seed_control: Any
) -> None:
    """No error, no full build, not cut, and nothing written: the stage it wrote could land
    over the builder's `ready`."""
    _hold(seed.REPAIR, base="code-main")
    seed_leases.append(HeldLease("code_seed:o/code-feat"))
    repo = _Repo()
    out = await seed.build_step(_cfg(), repo, "c" * 40, result=None)
    assert out == {"done": 0, "total": 0, "stage": "indexing"}
    assert repo.written == [] and seed_control.writes == []


async def test_a_branch_with_no_build_under_way_takes_no_lease(
    seed_leases: list[HeldLease],
) -> None:
    assert await seed.build_step(_cfg(), _Repo(), "c" * 40, result=None) is None
    _hold(seed_state.DONE, base="code-main")
    assert await seed.build_step(_cfg(), _Repo(), "c" * 40, result=None) is None
    assert seed_leases == []


async def _pass(monkeypatch: pytest.MonkeyPatch, *names: str) -> tuple[list[str], Any]:
    """The entries `names` up to their fetch, which ends each; the list names the fetched."""
    from server.code.app.index import ingest_pass
    from server.code.app.index import pass_budget as ingest_budget

    fetched: list[str] = []

    async def fetch(cfg: Any, *_a: Any) -> bool:
        fetched.append(cfg.namespace)
        return False

    async def nothing(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(ingest_pass, "fetch_entry", fetch)
    monkeypatch.setattr("server.code.app.index.registry.ensure_registered", nothing)
    monkeypatch.setattr("server.code.app.index.bootstrap.restrict_if_restricted", nothing)
    monkeypatch.setattr(ingest_pass, "prefetch_mirrors", nothing)
    monkeypatch.setattr(ingest_pass.erasing, "being_erased", nothing)
    monkeypatch.setattr(ingest_pass.customer, "switched_off", nothing)
    monkeypatch.setattr("os.path.isdir", lambda _p: True)
    result = ingest_budget.CodeIngestResult()
    budget = ingest_budget.PassBudget(0.0, float("inf"))
    await ingest_pass._serve(result, budget, [_cfg(n) for n in names], {}, None)
    return fetched, result


async def test_a_pass_reads_the_seed_another_worker_wrote(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import id_seed

    _hold(seed_state.DONE, chunk_id_seed="code-main")
    assert (await _pass(monkeypatch, "code-feat"))[0] == ["code-feat"]
    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"


async def test_a_branch_whose_seed_cannot_be_read_waits_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written without its seed, a copied branch's unchanged chunks would get ids from its
    own name. The entry fails, as one whose state cannot be read, and the next is served."""
    real = seed_state.body

    async def down(org: str, ns: str) -> dict[str, Any]:
        if ns == "code-a":
            raise RuntimeError("keeper down")
        return await real(org, ns)

    monkeypatch.setattr(seed_state, "body", down)
    fetched, result = await _pass(monkeypatch, "code-a", "code-b")
    assert fetched == ["code-b"]
    assert any("keeper down" in e for e in result.errors)
