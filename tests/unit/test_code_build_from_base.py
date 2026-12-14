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

from server.code.app.index import seed, seed_access
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _same_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The readers of the two namespaces are compared in the tests that say so."""

    async def same(base: Any, cfg: Any) -> str:
        return ""

    monkeypatch.setattr(seed, "access_refusal", same)


class _Fleet:
    """The lowest schema version a live replica runs, as `machines.fleet_at` reads it."""

    def __init__(self) -> None:
        self.version = seed.SEED_GATE_MIGRATION

    async def at(self, ch: Any, migration: int) -> bool:
        return self.version >= migration


@pytest.fixture(autouse=True)
def _fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    """Every live replica gates unpublished namespaces, unless a test lowers it."""
    fleet = _Fleet()
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet.at)
    return fleet


_ORG = "o"


def _cfg(ns: str = "code-feat") -> Any:
    return repo_config(org=_ORG, namespace=ns, path_prefixes=("src/",))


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
        self.state.setdefault(ns, {})[key] = {"value": value, "detail": detail}

    async def rewrite_state(self, *args: Any, **kwargs: Any) -> None:
        await self.set_state(*args, **kwargs)

    async def seed_discard(self, org: str, ns: str) -> None:
        self.discarded.append(ns)

    async def seed_error_payloads(self, org: str, ns: str, mark: int) -> list[str]:
        return []


async def test_a_base_between_its_commits_slices_is_refused() -> None:
    """`pass_stream` holds `commit_slice` from a commit's first slice write to its
    `git_head`; a copy taken then takes one commit's rows under another commit's head."""
    base, target = _cfg("code-main"), _cfg()
    repo = _Repo(
        {
            "code-main": {
                "git_head": {"value": "a" * 40},
                "commit_slice": {"value": "slice:3"},
            }
        }
    )
    assert await seed.base_refusal(repo, base, target) == seed.MID_COMMIT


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
    base, target = _cfg("code-main"), _cfg()
    repo = _Repo(
        {
            "code-main": {
                "git_head": {"value": "a" * 40},
                "commit_slice": {"value": "slice:3"},
            }
        }
    )
    assert await seed.copy(repo, target, base) == "busy"
    # An earlier try's rows are not left live under a branch that waits.
    assert repo.discarded == ["code-feat"]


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

    async def seed_retire_chunks(self, org: str, ns: str, paths: list[str]) -> int:
        self.chunk_retires.append(list(paths))
        return 0


async def _heal_world(
    monkeypatch: pytest.MonkeyPatch, repo: _HealRepo, *, failing: set[str] | None = None
) -> None:
    import importlib

    reconcile = importlib.import_module("server.code.app.index.reconcile")
    ingest = importlib.import_module("server.code.app.index.ingest")
    embedder = importlib.import_module("server.embedding.embedder")

    async def find_stale_paths(
        repo_: Any, git_dir: str, org: str, ns: str, head: str, *, unindexable: Any, **_kw: Any
    ) -> Any:
        stale = [p for p in sorted(repo.live) if p not in repo.tombstoned and p not in unindexable]
        missing = {
            p: "b" * 40 for p in sorted(repo.tombstoned) if p in repo.live and p not in unindexable
        }
        return reconcile.ReconcileResult(head=head, stale=stale, missing=missing, gone=[])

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
            return list(stale), {}
        if missing:
            return [], dict(missing)  # the backfill refused them
        return [], {}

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
        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == "git_head":
                raise RuntimeError("the process died here")
            await super().set_state(org, ns, key, value, detail)

    repo = _Crashing(
        {
            "code-feat": {
                "seed_cursor": {"value": "heal", "detail": "{}"},
                "seed_carried_from": {"value": "code-main"},
                "chunk_id_seed": {"value": "code-main"},
                "seed_copy_mark": {"value": "41"},
            }
        }
    )
    with pytest.raises(RuntimeError, match="died here"):
        await bootstrap.finish_first_index(repo, _ORG, "code-feat", "c" * 40, total=3)
    state = await repo.all_state(_ORG, "code-feat")
    for key in ("seed_cursor", "seed_carried_from", "chunk_id_seed", "seed_copy_mark"):
        assert not (state.get(key) or {}).get("value"), key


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
    again = json.loads(repo.state["code-feat"][seed.CURSOR_KEY]["detail"])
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
        return reconcile.ReconcileResult(head=head, indexed=live)

    async def heal_batch(
        repo_: Any, cfg: Any, head: str, paths: Any, owed: Any, result: Any, stop_after: Any
    ) -> tuple[list[str], dict[str, str]]:
        for p in paths[2]:
            repo.owed.append([p])
            repo.tombstoned.append(p)
        return [], {}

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
    detail = json.loads(repo.written[-1][3])
    assert detail["head"] == head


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
    repo = _Repo({"code-feat": {"seed_cursor": {"value": "heal", "detail": "{}"}}})
    await seed._give_up(repo, _cfg(), "the base is being erased")
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "backfill_cursor:index", "", "") in repo.written


async def test_a_give_up_before_the_copy_discards_nothing() -> None:
    repo = _Repo({"code-feat": {"seed_cursor": {"value": "choose", "detail": "{}"}}})
    await seed._give_up(repo, _cfg(), "no base qualifies")
    assert repo.discarded == []
    assert not [w for w in repo.written if w[1] == "backfill_cursor:index"]


async def test_a_give_up_after_a_sibling_started_its_slice_discards_the_copy() -> None:
    """This build copied the base's rows and another writer then started `index_slice` on
    the same namespace — an N-1 replica, which reads no seed row and walks only the
    branch's tree. The copied base rows stay live under the branch and never leave, and
    the full build publishes its manifest over them. The rows go with the cursor back
    before them, so the full build covers the files the discard removed."""
    repo = _Repo(
        {
            "code-feat": {
                "seed_cursor": {"value": "heal", "detail": "{}"},
                "backfill_cursor:index": {"value": "400"},
            }
        }
    )
    await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "backfill_cursor:index", "", "") in repo.written


async def test_a_give_up_under_a_running_full_build_discards_and_resets_the_cursor() -> None:
    """`commit_slice` is the streaming pass's row for a commit it is writing, and a slice
    cursor is a full build's mark: neither makes the copied rows the branch's manifest.
    The build left `choose`, so what it copied goes, and the cursor goes back with it —
    the case the old guard skipped was exactly this one, and the base's files published
    under the branch's head."""
    repo = _Repo(
        {
            "code-feat": {
                "seed_cursor": {"value": "copy", "detail": "{}"},
                "commit_slice": {"value": "slice:4"},
                "backfill_cursor:index": {"value": "12"},
            }
        }
    )
    await seed._give_up(repo, _cfg(), "a full build is under way")
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "backfill_cursor:index", "", "") in repo.written


class _StateRepo(_Repo):
    """The state rows read the way `state_values_for_keys` reads them: every namespace's
    row for each key asked, as one table."""

    async def state_values_for_keys(self, keys: list[str]) -> dict[str, dict[tuple[str, str], str]]:
        out: dict[str, dict[tuple[str, str], str]] = {k: {} for k in keys}
        for ns, rows in self.state.items():
            for key in keys:
                if key in rows:
                    out[key][(_ORG, ns)] = str((rows[key] or {}).get("value") or "")
        return out


async def test_a_pass_clears_the_seed_state_a_build_that_is_not_the_seeds_finished() -> None:
    """An N-1 replica reads no seed row: it builds the branch in full under the namespace's
    own name and finishes without the clear, so the seed stays armed over rows that are not
    the base's. The pass already asks for the namespace's state, so it settles the residue
    there — a namespace with a head and a seed cursor was finished by another build — and
    nothing else is touched: an unfinished seed has no head, and a finished one has no
    cursor."""
    from server.code.app.index import id_seed

    head = "c" * 40
    repo = _StateRepo(
        {
            "code-feat": {
                seed.CURSOR_KEY: {"value": "heal", "detail": "{}"},
                id_seed.SEED_KEY: {"value": "code-main"},
                seed.CARRIED_FROM_KEY: {"value": "code-main"},
                seed.MARK_KEY: {"value": "150"},
                "git_head": {"value": head},
            },
            "code-seeding": {
                seed.CURSOR_KEY: {"value": "heal", "detail": "{}"},
                id_seed.SEED_KEY: {"value": "code-main"},
            },
            "code-built": {
                id_seed.SEED_KEY: {"value": "code-main"},
                "git_head": {"value": head},
            },
        }
    )
    id_seed.reset()
    await id_seed.refresh(repo)

    assert id_seed.seed_for(_ORG, "code-feat") == "code-feat"
    for key in (seed.CURSOR_KEY, id_seed.SEED_KEY, seed.MARK_KEY, seed.CARRIED_FROM_KEY):
        assert not await repo.get_state(_ORG, "code-feat", key), key
    assert id_seed.seed_for(_ORG, "code-seeding") == "code-main"
    assert await repo.get_state(_ORG, "code-seeding", seed.CURSOR_KEY) == "heal"
    assert id_seed.seed_for(_ORG, "code-built") == "code-main"
    id_seed.reset()


async def test_a_pass_keeps_the_seed_of_a_build_that_is_publishing() -> None:
    """`_finish` sets the cursor to `finish` before `finish_first_index` writes the head, so
    a refresh between the head and the cursor's clear drops the cursor and keeps the seed."""
    from server.code.app.index import id_seed

    head = "c" * 40
    repo = _StateRepo(
        {
            "code-feat": {
                seed.CURSOR_KEY: {
                    "value": seed.FINISH,
                    "detail": json.dumps({"base": "code-main", "head": "b" * 40}),
                },
                id_seed.SEED_KEY: {"value": "code-main"},
                "git_head": {"value": head, "detail": seed.SEEDED_HEAD},
            },
        }
    )
    id_seed.reset()
    await id_seed.refresh(repo)

    assert id_seed.seed_for(_ORG, "code-feat") == "code-main"
    assert await repo.get_state(_ORG, "code-feat", id_seed.SEED_KEY) == "code-main"
    assert not await repo.get_state(_ORG, "code-feat", seed.CURSOR_KEY)
    id_seed.reset()


@pytest.mark.parametrize("head", ["b" * 40, "c" * 40])
async def test_a_finish_cursor_over_a_head_another_build_wrote_is_not_the_seed_publishing(
    head: str,
) -> None:
    """An older build that takes the branch after `_finish` wrote its cursor builds it in
    full and writes `git_head` itself, at the head the heal reconciled or at a later one,
    and leaves the cursor at `finish`. The cursor reads the same as the seed's own
    publication; the head's writer does not, and the seed state goes."""
    from server.code.app.index import id_seed

    repo = _StateRepo(
        {
            "code-feat": {
                seed.CURSOR_KEY: {
                    "value": seed.FINISH,
                    "detail": json.dumps({"base": "code-main", "head": "b" * 40}),
                },
                id_seed.SEED_KEY: {"value": "code-main"},
                seed.CARRIED_FROM_KEY: {"value": "code-main"},
                "git_head": {"value": head, "detail": "bootstrap"},
            },
        }
    )
    id_seed.reset()
    await id_seed.refresh(repo)

    assert id_seed.seed_for(_ORG, "code-feat") == "code-feat"
    for key in (seed.CURSOR_KEY, id_seed.SEED_KEY, seed.CARRIED_FROM_KEY):
        assert not await repo.get_state(_ORG, "code-feat", key), key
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

    tried, refused = await seed._heal_batch(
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
        super().__init__(
            {
                "code-feat": {seed.MARK_KEY: {"value": str(mark)}},
                "code-main": {"git_head": {"value": head}},
            }
        )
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
    detail = json.loads(repo.written[-1][3])
    assert detail["through"] == "src/a.py"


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

    repo.state["code-feat"][dependents.PENDING_KEY] = {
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
    detail = json.dumps({"base": "code-main", "head": head})
    repo.state["code-feat"][seed.CURSOR_KEY] = {"value": seed.EDGES, "detail": detail}
    queued = ["x/1.py", "x/2.py"]
    _full_queue(repo, queued)
    seen: list[str] = []
    await _failing_edge_world(monkeypatch, seen, {"src/b.py"})
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    assert await seed.build_step(_cfg(), repo, head, result=None) is None
    last = repo.state["code-feat"][seed.CURSOR_KEY]
    assert last["value"] == ""
    assert json.loads(last["detail"]) == {"full": "the dependents queue is full"}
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
    assert json.loads(repo.written[-1][3])["through"] == "src/a.py"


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


async def test_the_copy_does_not_carry_the_bases_unindexable_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The map says which paths ingest refused at a blob of the base's tree, keyed by
    blob: the branch's heal measures its own, and the rows it would have excluded are the
    branch's to judge."""
    import importlib

    repos = importlib.import_module("server.code.domain.index.repos")
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))

    async def copy(repo: Any, cfg: Any, base: Any) -> str:
        return ""

    monkeypatch.setattr(seed, "copy", copy)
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
    detail = json.loads([w for w in repo.written if w[2] == "heal"][0][3])
    assert "unindexable" not in detail


async def test_a_seed_read_that_fails_clears_nothing_and_does_not_fail_the_pass() -> None:
    from server.code.app.index import id_seed

    class _Down:
        async def state_values_for_keys(self, keys: Any) -> Any:
            raise RuntimeError("ch down")

    id_seed.reset()
    await id_seed.refresh(_Down())
    assert id_seed.seed_for(_ORG, "code-a") == "code-a"
    id_seed.reset()


async def test_a_seed_read_that_fails_after_it_began_keeps_the_seeds_loaded() -> None:
    """The map replaces the loaded one whole: a read that dies half way through it leaves
    every seed as it was, not a map cleared and half filled."""
    from server.code.app.index import id_seed

    class _Rows(dict):
        def items(self):  # type: ignore[override]
            yield ("o", "code-a"), "base"
            raise RuntimeError("ch down")

    class _Repo:
        def __init__(self, rows: Any) -> None:
            self.rows = rows

        async def state_values_for_keys(self, keys: Any) -> Any:
            return {key: (self.rows if key == id_seed.SEED_KEY else {}) for key in keys}

    id_seed.reset()
    await id_seed.refresh(_Repo({("o", "code-a"): "base", ("o", "code-b"): "base2"}))
    assert id_seed.seed_for("o", "code-a") == "base"
    await id_seed.refresh(_Repo(_Rows()))
    assert id_seed.seed_for("o", "code-a") == "base"
    assert id_seed.seed_for("o", "code-b") == "base2"
    id_seed.reset()


class _Seeds:
    """The seed rows as `CodeRepo.state_values_for_keys` reads them; `down` fails the read."""

    down = True

    async def state_values_for_keys(self, keys: Any) -> Any:
        if _Seeds.down:
            raise RuntimeError("ch down")
        return {key: {} for key in keys}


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


def _seeds_whose_writes_fail(cursor: str) -> Any:
    """A seed read that succeeds over one namespace another build finished (`cursor`), and a
    store whose writes fail: the settling `refresh` does in the same call dies half way."""
    from server.code.app.index import id_seed

    class _WritesDown:
        async def state_values_for_keys(self, keys: Any) -> Any:
            key = (_ORG, "code-feat")
            return {
                id_seed.SEED_KEY: {key: "code-main"},
                "git_head": {key: "c" * 40},
                seed.CURSOR_KEY: {key: cursor},
            }

        async def set_state(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("ch down")

    return _WritesDown


@pytest.mark.parametrize("cursor", [seed.FINISH, "heal"])
async def test_a_first_refresh_whose_write_fails_leaves_the_seeds_unknown(
    monkeypatch: pytest.MonkeyPatch, cursor: str
) -> None:
    """The map is loaded only once every write of the refresh has finished: a first refresh
    whose `set_state` or `clear` fails after the read succeeded leaves the process as a
    failed read does, with the seeds unknown, and the pass writes no entry."""
    from server.code.app.index import id_seed

    id_seed.reset()
    order, result = await _pass(monkeypatch, _seeds_whose_writes_fail(cursor))
    assert id_seed.unknown()
    assert order == []
    assert result.partial and (_ORG, "code-feat") in result.unserved
    id_seed.reset()


async def test_a_loaded_process_whose_refresh_write_fails_keeps_its_map() -> None:
    from server.code.app.index import id_seed

    class _Up:
        async def state_values_for_keys(self, keys: Any) -> Any:
            return {
                key: ({(_ORG, "code-a"): "base"} if key == id_seed.SEED_KEY else {}) for key in keys
            }

    id_seed.reset()
    await id_seed.refresh(_Up())
    await id_seed.refresh(_seeds_whose_writes_fail("heal")())
    assert id_seed.seed_for(_ORG, "code-a") == "base"
    assert id_seed.seed_for(_ORG, "code-feat") == "code-feat"
    assert not id_seed.unknown()
    id_seed.reset()


async def test_an_offer_records_only_the_candidates_it_offered() -> None:
    """`named` said whether the add named a base; nothing reads it, and the branch's own
    first step re-decides from the candidates it was offered."""
    repo = _Repo()
    await seed.offer(repo, _ORG, "code-feat", ["code-main"])
    detail = json.loads([w for w in repo.written if w[2] == "choose"][0][3])
    assert detail == {"candidates": ["code-main"]}


async def test_the_rounds_reach_the_seed_through_one_import() -> None:
    from server.code.app.index import round_models

    assert round_models.seed_for is not None


_SEEDED_STATE: dict[str, dict[str, Any]] = {
    "seed_cursor": {"value": "copy", "detail": json.dumps({"base": "code-main"})},
    "seed_from": {"value": "code-main", "detail": ""},
    "seed_carried_from": {"value": "code-main", "detail": ""},
    "chunk_id_seed": {"value": "code-main", "detail": ""},
}


class _FinishRepo(_Repo):
    """`git_head`'s finish writes the stage from the coverage it reads."""

    async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
        return (4, 4)


async def test_a_finish_that_is_not_the_seed_build_leaves_no_seed_state() -> None:
    """An older build finishing a seeded namespace writes `git_head` and leaves the cursor
    and the base's seed armed; N then computes the ids of every file it touches in the
    base's namespace, against rows that build made under the namespace, and re-chunks each
    of them (rolling-upgrades rule 4). A finish by a build that is not the seed's clears
    the cursor, the carried-from and the seed — the process's map with them — and keeps
    `seed_from` as the record of the base."""
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")
    from server.code.app.index import id_seed

    target = _cfg()
    repo = _FinishRepo({target.namespace: dict(_SEEDED_STATE)})
    id_seed.reset()
    id_seed.remember(_ORG, target.namespace, "code-main")

    await bootstrap.finish_first_index(repo, _ORG, target.namespace, "b" * 40, 4)

    for key in ("seed_cursor", "seed_carried_from", "chunk_id_seed"):
        assert await repo.get_state(_ORG, target.namespace, key) == ""
    assert id_seed.seed_for(_ORG, target.namespace) == target.namespace
    assert await repo.get_state(_ORG, target.namespace, "seed_from") == "code-main"
    id_seed.reset()


async def test_only_the_seeds_finish_marks_the_head_it_writes() -> None:
    """`seed.publishing` reads the writer of `git_head` from its detail."""
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")

    for seeded, expected in ((True, True), (False, False)):
        target = _cfg()
        repo = _FinishRepo({target.namespace: dict(_SEEDED_STATE)})
        await bootstrap.finish_first_index(repo, _ORG, target.namespace, "b" * 40, 4, seeded=seeded)
        assert await seed.publishing(repo, _ORG, target.namespace) is expected


async def test_a_seed_finish_keeps_its_own_bookkeeping() -> None:
    """The seed build's finish (`seeded`) writes the stage and leaves the cursor, the
    carried-from and the seed to `_finish`, the only place that knows the build was a
    seed's."""
    bootstrap = importlib.import_module("server.code.app.index.bootstrap")
    from server.code.app.index import id_seed

    target = _cfg()
    state = dict(_SEEDED_STATE)
    state["seed_cursor"] = {"value": seed.HEAL, "detail": json.dumps({"base": "code-main"})}
    state["seed_carried_from"] = {"value": "", "detail": ""}
    repo = _FinishRepo({target.namespace: state})
    id_seed.reset()
    id_seed.remember(_ORG, target.namespace, "code-main")

    await bootstrap.finish_first_index(repo, _ORG, target.namespace, "b" * 40, 4, seeded=True)

    assert await repo.get_state(_ORG, target.namespace, "seed_cursor") == seed.HEAL
    assert await repo.get_state(_ORG, target.namespace, "chunk_id_seed") == "code-main"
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
    repo = _Repo(
        {
            "code-feat": {
                "seed_cursor": {"value": "heal", "detail": json.dumps({"base": "code-main"})},
            }
        }
    )
    out = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert out is None
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "seed_cursor", "") == repo.written[-1][:3]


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
    repo = _Repo(
        {
            "code-feat": {
                "seed_cursor": {"value": seed.FINISH, "detail": json.dumps({"base": "code-main"})},
            }
        }
    )
    out = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert out is None
    assert finished == []
    assert repo.discarded == ["code-feat"]
    assert not [w for w in repo.written if w[1] == "git_head"]
    assert ("code-feat", "seed_cursor", "") == repo.written[-1][:3]


async def test_readers_that_change_between_the_choice_and_the_copy_give_up_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `choose` call picks its base and copies in the same call; the readers are read
    after the choice, so a change since the base was judged stops the copy."""
    repos = importlib.import_module("server.code.domain.index.repos")
    copied: list[str] = []

    async def choose(repo: Any, cfg: Any, head: str, detail: dict[str, Any]) -> str:
        await repo.set_state(
            cfg.org,
            cfg.namespace,
            "seed_cursor",
            seed.COPY,
            detail=json.dumps({"base": "code-main"}),
        )
        return "code-main"

    async def copy_phase(repo: Any, cfg: Any, base_ns: str) -> None:
        copied.append(base_ns)

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "access_refusal", _wider)
    monkeypatch.setattr(seed, "_choose", choose)
    monkeypatch.setattr(seed, "_copy_phase", copy_phase)
    repo = _Repo(
        {
            "code-feat": {
                "seed_cursor": {
                    "value": seed.CHOOSE,
                    "detail": json.dumps({"candidates": ["code-main"]}),
                },
            }
        }
    )
    out = await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert out is None
    assert copied == []
    assert ("code-feat", "seed_cursor", "") == repo.written[-1][:3]


def _resume(phase: str) -> _Repo:
    detail = json.dumps({"base": "code-main"})
    return _Repo({"code-feat": {"seed_cursor": {"value": phase, "detail": detail}}})


async def test_nothing_is_copied_while_a_replica_that_does_not_gate_is_serving(
    monkeypatch: pytest.MonkeyPatch, _fleet: _Fleet
) -> None:
    """A read on the previous build could return the base's rows before the branch has
    reconciled them: with one replica below the migration the copy does not run, and the
    branch takes the full build. With every replica at it, the copy runs."""
    repos = importlib.import_module("server.code.domain.index.repos")
    copied: list[str] = []

    async def choose(repo: Any, cfg: Any, head: str, detail: dict[str, Any]) -> str:
        await repo.set_state(
            cfg.org,
            cfg.namespace,
            "seed_cursor",
            seed.COPY,
            detail=json.dumps({"base": "code-main"}),
        )
        return "code-main"

    async def copy_phase(repo: Any, cfg: Any, base_ns: str) -> dict[str, Any]:
        copied.append(base_ns)
        return {"done": 0, "total": 0, "stage": "indexing"}

    def choosing() -> _Repo:
        detail = json.dumps({"candidates": ["code-main"]})
        return _Repo({"code-feat": {"seed_cursor": {"value": seed.CHOOSE, "detail": detail}}})

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_choose", choose)
    monkeypatch.setattr(seed, "_copy_phase", copy_phase)

    _fleet.version = seed.SEED_GATE_MIGRATION - 1
    repo = choosing()
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert copied == []
    last = repo.state["code-feat"]["seed_cursor"]
    assert last["value"] == "" and "does not gate" in json.loads(last["detail"])["full"]

    _fleet.version = seed.SEED_GATE_MIGRATION
    assert await seed.build_step(_cfg(), choosing(), "b" * 40, result=None) is not None
    assert copied == ["code-main"]


async def test_a_fleet_that_drops_below_the_migration_after_the_copy_discards_it(
    monkeypatch: pytest.MonkeyPatch, _fleet: _Fleet
) -> None:
    """A rollback during a seed: the step after it gives the build up, and what the copy
    left is discarded before anything more is written or published."""
    repos = importlib.import_module("server.code.domain.index.repos")
    healed: list[str] = []

    async def heal(repo: Any, cfg: Any, head: str, *args: Any) -> list[str]:
        healed.append(head)
        return ["src/a.py"]

    async def progress(repo: Any, cfg: Any, phase: str, base_ns: str, **kw: Any) -> dict[str, Any]:
        return {"done": 0, "total": 1, "stage": "indexing"}

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_heal_phase", heal)
    monkeypatch.setattr(seed, "_progress", progress)
    repo = _resume(seed.HEAL)

    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is not None
    assert healed == ["b" * 40] and repo.discarded == []

    _fleet.version = seed.SEED_GATE_MIGRATION - 1  # an N-1 replica is back in the fleet
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert healed == ["b" * 40]
    assert repo.discarded == ["code-feat"]
    assert ("code-feat", "seed_cursor", "") == repo.written[-1][:3]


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
    detail = json.dumps({"base": "code-main", "head": "a" * 40})
    repo = _Repo({"code-feat": {"seed_cursor": {"value": seed.FINISH, "detail": detail}}})

    await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert healed == ["b" * 40]
    assert finished == ["b" * 40]

    healed.clear()
    finished.clear()
    same = _Repo({"code-feat": {"seed_cursor": {"value": seed.FINISH, "detail": detail}}})
    await seed.build_step(_cfg(), same, "a" * 40, result=None)
    assert healed == [] and finished == ["a" * 40]


async def test_the_finish_cursor_keeps_the_head_the_heal_reconciled() -> None:
    class _Files(_FinishRepo):
        async def file_identities(self, org: str, ns: str) -> dict[str, Any]:
            return {}

    repo = _Files()
    await seed._finish(repo, _cfg(), "c" * 40, "code-main")
    row = [w for w in repo.written if w[1] == "seed_cursor" and w[2] == seed.FINISH][0]
    assert json.loads(row[3]) == {"base": "code-main", "head": "c" * 40}


async def test_a_resume_at_finish_publishes_nothing_while_a_replica_does_not_gate(
    monkeypatch: pytest.MonkeyPatch, _fleet: _Fleet
) -> None:
    repos = importlib.import_module("server.code.domain.index.repos")
    finished: list[str] = []

    async def finish(repo: Any, cfg: Any, head: str, base_ns: str) -> dict[str, Any]:
        finished.append(head)
        return {}

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_finish", finish)
    _fleet.version = seed.SEED_GATE_MIGRATION - 1
    repo = _resume(seed.FINISH)
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert finished == [] and repo.discarded == ["code-feat"]
    assert not [w for w in repo.written if w[1] == "git_head"]


class _FlakyClear(_StateRepo):
    """A store whose `fail_on`-th write fails once, as a write in the middle of `clear` can."""

    def __init__(self, state: dict[str, dict[str, Any]], fail_on: int) -> None:
        super().__init__(state)
        self.fail_on = fail_on
        self.calls = 0

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.calls += 1
        if self.calls == self.fail_on:
            raise RuntimeError("ch down")
        await super().set_state(org, ns, key, value, detail)


@pytest.mark.parametrize("cursor", ["heal", "giving_up"])
async def test_a_clear_that_fails_part_way_is_taken_again_by_the_next_refresh(cursor: str) -> None:
    """`clear` writes the cursor last. A write that fails before it leaves the head, the
    seed and the cursor in place, so the next refresh sees the leftover state of the build
    that was not the seed's and drops the chunk-id seed. A cursor of `giving_up` is a phase
    like any other for that rule."""
    from server.code.app.index import id_seed

    repo = _FlakyClear(
        {
            "code-feat": {
                seed.CURSOR_KEY: {"value": cursor, "detail": "{}"},
                id_seed.SEED_KEY: {"value": "code-main"},
                seed.CARRIED_FROM_KEY: {"value": "code-main"},
                seed.MARK_KEY: {"value": "150"},
                "git_head": {"value": "c" * 40},
            }
        },
        fail_on=2,
    )
    id_seed.reset()
    await id_seed.refresh(repo)
    assert await repo.get_state(_ORG, "code-feat", id_seed.SEED_KEY) == "code-main"
    assert await repo.get_state(_ORG, "code-feat", seed.CURSOR_KEY) == cursor

    await id_seed.refresh(repo)
    assert not await repo.get_state(_ORG, "code-feat", id_seed.SEED_KEY)
    assert not await repo.get_state(_ORG, "code-feat", seed.CURSOR_KEY)
    assert id_seed.seed_for(_ORG, "code-feat") == "code-feat"
    id_seed.reset()


@pytest.mark.parametrize("cursor", ["heal", "giving_up", "finish"])
async def test_a_clear_whose_cursor_write_fails_is_taken_again_by_the_next_refresh(
    cursor: str,
) -> None:
    """The cursor is `clear`'s last write. When that write fails after the seed row went,
    the namespace still holds a head and a cursor: the next refresh finds it by those two,
    not by the seed row, and the cursor goes. (A `finish` cursor over a head another build
    wrote is the same case.)"""
    from server.code.app.index import id_seed

    repo = _FlakyClear(
        {
            "code-feat": {
                seed.CURSOR_KEY: {
                    "value": cursor,
                    "detail": json.dumps({"base": "code-main", "head": "b" * 40}),
                },
                id_seed.SEED_KEY: {"value": "code-main"},
                seed.CARRIED_FROM_KEY: {"value": "code-main"},
                seed.MARK_KEY: {"value": "150"},
                "git_head": {"value": "c" * 40, "detail": "bootstrap"},
            }
        },
        fail_on=4,
    )
    id_seed.reset()
    await id_seed.refresh(repo)
    assert not await repo.get_state(_ORG, "code-feat", id_seed.SEED_KEY)
    assert await repo.get_state(_ORG, "code-feat", seed.CURSOR_KEY) == cursor

    await id_seed.refresh(repo)
    assert not await repo.get_state(_ORG, "code-feat", seed.CURSOR_KEY)
    assert id_seed.seed_for(_ORG, "code-feat") == "code-feat"
    id_seed.reset()


class _Watched(_Repo):
    """What a reader of the namespace sees at the moment the copied rows are discarded: the
    gate's answer (`common.seeding`, read from the state the way the transport reads it)
    and the cursor."""

    def __init__(self, state: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(state)
        self.gated: list[bool] = []
        self.cursors: list[str] = []
        self.fail_on_mark = False
        store = importlib.import_module("server.code.store.index")
        repo = self

        class _Gate:
            async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
                return {k: await repo.get_state(org, ns, k) for k in keys}

            async def state_versions(
                self, pairs: list[tuple[str, str]], keys: list[str]
            ) -> dict[Any, dict[str, tuple[str, int]]]:
                return {
                    (o, n): {k: (await repo.get_state(o, n, k), 0) for k in keys} for o, n in pairs
                }

        monkeypatch.setattr(store, "CodeRepo", _Gate)

    async def seed_discard(self, org: str, ns: str) -> None:
        from server.code.app import common

        self.gated.append(await common.seeding(org, ns))
        self.cursors.append(await self.get_state(org, ns, seed.CURSOR_KEY))
        await super().seed_discard(org, ns)

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if key == seed.MARK_KEY and self.fail_on_mark:
            self.fail_on_mark = False
            raise RuntimeError("ch down")
        await super().set_state(org, ns, key, value, detail)


@pytest.mark.seeding_read
async def test_a_give_up_during_the_copy_keeps_the_namespace_refused_and_starts_the_full_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy finds the base no longer qualifies. The cursor is `giving_up` while the rows
    go (the gate keeps refusing reads), it clears last, and the call returns None, so the
    ingest pass starts the full build in the same call and not on the next."""
    repos = importlib.import_module("server.code.domain.index.repos")

    async def refused(repo: Any, cfg: Any, base: Any) -> str:
        return "the base is being erased"

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "copy", refused)
    repo = _Watched(
        {"code-feat": {seed.CURSOR_KEY: {"value": seed.COPY, "detail": '{"base": "code-main"}'}}},
        monkeypatch,
    )
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert repo.discarded == ["code-feat"]
    assert repo.gated == [True]
    assert repo.cursors == ["giving_up"]
    last = repo.state["code-feat"][seed.CURSOR_KEY]
    assert last["value"] == "" and "erased" in json.loads(last["detail"])["full"]
    assert repo.written[-1][:3] == ("code-feat", seed.CURSOR_KEY, "")


async def test_a_give_up_that_stops_after_the_discard_is_run_again_by_the_next_call(
    monkeypatch: pytest.MonkeyPatch, _fleet: _Fleet
) -> None:
    """A write fails between the discard and the cursor's clear. The cursor stays at
    `giving_up`, not at the phase it left: the next call runs the give-up again, discards
    again, and returns None for the full build, whatever the fleet and the readers say by
    then; a resume at the old phase would have walked the empty branch and published it."""
    repos = importlib.import_module("server.code.domain.index.repos")
    healed: list[str] = []

    async def heal(repo: Any, cfg: Any, head: str, *args: Any) -> int:
        healed.append(head)
        return 0

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: _cfg(ns))
    monkeypatch.setattr(seed, "_heal_phase", heal)
    repo = _Watched(
        {"code-feat": {seed.CURSOR_KEY: {"value": seed.HEAL, "detail": '{"base": "code-main"}'}}},
        monkeypatch,
    )
    _fleet.version = seed.SEED_GATE_MIGRATION - 1
    repo.fail_on_mark = True
    with pytest.raises(RuntimeError):
        await seed.build_step(_cfg(), repo, "b" * 40, result=None)
    assert repo.discarded == ["code-feat"]
    assert repo.state["code-feat"][seed.CURSOR_KEY]["value"] == "giving_up"

    _fleet.version = seed.SEED_GATE_MIGRATION
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert healed == []
    assert repo.discarded == ["code-feat", "code-feat"]
    last = repo.state["code-feat"][seed.CURSOR_KEY]
    assert last["value"] == "" and "does not gate" in json.loads(last["detail"])["full"]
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
    cursor at `giving_up` (the gate refuses reads while they go), the cursor clears last, and
    the call returns None for the full build."""
    repo = _Leftover(
        {
            "code-feat": {
                seed.CURSOR_KEY: {"value": seed.CHOOSE, "detail": '{"candidates": ["code-main"]}'}
            }
        },
        monkeypatch,
    )
    assert await seed.build_step(_cfg(), repo, "b" * 40, result=None) is None
    assert repo.discarded == ["code-feat"]
    assert repo.gated == [True]
    assert repo.cursors == ["giving_up"]
    last = repo.state["code-feat"][seed.CURSOR_KEY]
    assert last["value"] == "" and "already holds rows" in json.loads(last["detail"])["full"]
    assert repo.written[-1][:3] == ("code-feat", seed.CURSOR_KEY, "")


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


@pytest.mark.parametrize("stop_at", [1, 2, 3, 4, 5])
async def test_a_carry_that_stops_part_way_is_dropped_by_the_next_give_up(stop_at: int) -> None:
    """The carried-from marker is how `_drop_carried` finds what the copy handed over, so
    it is written before the first inherited row: a carry that stops after any row leaves
    the marker for the next give-up, which drops the rows, `dependents_pending` included,
    before the full build starts."""
    repo = _Stopping({"code-feat": {seed.CURSOR_KEY: {"value": seed.COPY}}}, stop_at)
    with pytest.raises(RuntimeError, match="stopped"):
        await seed._carry(repo, _cfg(), "code-main", _INHERITED)
    if _inherited(repo):
        assert await repo.get_state(_ORG, "code-feat", seed.CARRIED_FROM_KEY) == "code-main"

    repo.stop_at = 0
    await seed._give_up(repo, _cfg(), "the base is no longer an index here")

    assert _inherited(repo) == []
    assert not await repo.get_state(_ORG, "code-feat", seed.CARRIED_FROM_KEY)


async def test_a_finish_that_stops_keeps_the_carried_marker_for_a_give_up() -> None:
    """`_finish` clears the marker after the state is the namespace's own, not before: a
    resume at `finish` that gives up (the fleet fell below the gate, or a reader was added)
    drops the base's owed state only while the marker is there. Every write of the finish
    is a stop point."""

    def world() -> dict[str, dict[str, Any]]:
        rows = {k: {"value": v, "detail": d} for k, (v, d) in _INHERITED.items()}
        rows[seed.CARRIED_FROM_KEY] = {"value": "code-main"}
        rows[seed.CURSOR_KEY] = {"value": seed.DEPENDENTS, "detail": "{}"}
        return {"code-feat": rows}

    whole = _Stopping(world())
    await seed._finish(whole, _cfg(), "c" * 40, "code-main")
    assert not await whole.get_state(_ORG, "code-feat", seed.CARRIED_FROM_KEY)

    for stop_at in range(1, whole.calls + 1):
        repo = _Stopping(world(), stop_at)
        with pytest.raises(RuntimeError, match="stopped"):
            await seed._finish(repo, _cfg(), "c" * 40, "code-main")
        assert await repo.get_state(_ORG, "code-feat", seed.CARRIED_FROM_KEY) == "code-main", (
            stop_at
        )

        repo.stop_at = 0
        await seed._give_up(repo, _cfg(), "a replica that does not gate is serving")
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
