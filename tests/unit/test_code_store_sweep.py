"""The pure parts of reclaiming a multi-branch repository's store, and where its steps
sit in the erasure saga (server/code/app/index/store_sweep.py)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.code.app.index import store_sweep
from server.code.app.index.store_control import rows as selectors
from server.code.app.index.store_control.keeper import membership
from server.code.domain.index import repos, stores
from server.code.domain.index.repos import RepoConfig
from server.code.store.index.store_reclaim import Mark, mark_now, parse_mark
from server.erasure.app.saga_steps import NAMESPACE_STEPS
from server.erasure.store import census
from tests.unit.store_keys_fake import StoreKeysFake

OPEN = Mark(generation=3, mark_version=1_000, open=True)


@pytest.mark.parametrize(
    ("version", "mark", "named", "adoptable"),
    [
        (900, OPEN, False, False),  # marked and not ours: written fresh, above the mark
        (1_000, OPEN, False, False),  # at the mark is marked
        (1_001, OPEN, False, True),  # written after the mark: no reclaim of it can land
        (900, OPEN, True, True),  # ours already: our member row keeps it live
        (900, Mark(generation=3, mark_version=1_000, open=False), False, True),
        (900, Mark(), False, True),  # no generation yet
    ],
)
def test_a_row_under_an_open_mark_is_adopted_only_when_already_named(
    version: int, mark: Mark, named: bool, adoptable: bool
) -> None:
    assert store_sweep.adoptable(version, mark, named_by_member=named) is adoptable


def test_a_mark_round_trips_through_its_state_row_and_the_next_one_is_above_it() -> None:
    assert parse_mark(OPEN.as_state()) == OPEN
    assert parse_mark("") == Mark()
    assert parse_mark("not json") == Mark()
    nxt = mark_now(OPEN)
    assert nxt.open and nxt.generation == 4 and nxt.mark_version > OPEN.mark_version


def test_the_scan_factor_is_store_rows_over_the_largest_member() -> None:
    assert store_sweep.scan_factor(110, {"main": 100, "dev": 60}) == pytest.approx(1.1)
    assert store_sweep.scan_factor(0, {}) == 0.0
    assert store_sweep.scan_factor(5, {}) == float("inf")


def test_eviction_moves_the_member_naming_the_fewest_shared_chunks() -> None:
    assert store_sweep.eviction_choice({"main": 90, "r33": 40, "r34": 70}) == "r33"
    assert store_sweep.eviction_choice({"b": 5, "a": 5}) == "a"
    assert store_sweep.eviction_choice({"main": 3}) == ""


def test_a_pinned_member_is_never_the_eviction_pick() -> None:
    """A pinned member reads content of its own and holds the store's rows by publishing:
    moving it out would copy the store into a namespace that already holds its rows."""
    rows = [
        {
            "org": "o",
            "namespace": "main",
            "row_kind": "member",
            "repository": "crs-1",
            "active": True,
            "pinned": 1,
        },
        {
            "org": "o",
            "namespace": "r33",
            "row_kind": "member",
            "repository": "crs-1",
            "active": True,
            "pinned": 0,
        },
        {
            "org": "o",
            "namespace": "gone",
            "row_kind": "member",
            "repository": "crs-1",
            "active": False,
            "pinned": 1,
        },
        {
            "org": "o",
            "namespace": "other",
            "row_kind": "member",
            "repository": "crs-2",
            "active": True,
            "pinned": 1,
        },
    ]
    assert selectors.pinned_members(rows, "o", "crs-1") == {"main"}
    shared = {"main": 1, "r33": 90, "r34": 70}
    pinned = selectors.pinned_members(rows, "o", "crs-1")
    assert (
        store_sweep.eviction_choice({m: n for m, n in shared.items() if m not in pinned}) == "r34"
    )


async def test_the_sweep_moves_the_ineligible_the_evicted_and_every_move_under_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index.store_control.keeper import move as store_move
    from server.code.app.index.store_control.keeper import pin as store_pin

    moved: list[tuple[str, str, str]] = []
    unpinned: list[tuple[str, str]] = []

    async def move_out(org: str, ns: str, *, repo: object, store: str = "") -> str:
        moved.append((org, ns, store))
        if ns == "b":
            raise RuntimeError("lease lost")  # one failed move never stops the others
        return ""

    async def pending(repo: object) -> list[tuple[str, str]]:
        return [("o", "c"), ("o", "a")]

    async def unpin(org: str, ns: str, *, repo: object) -> str:
        unpinned.append((org, ns))
        if ns == "f":
            raise RuntimeError("lease lost")  # nor does one failed unpin
        return ""

    async def pending_unpins(repo: object) -> list[tuple[str, str]]:
        return [("o", "f"), ("o", "e")]

    monkeypatch.setattr(store_move, "move_out", move_out)
    monkeypatch.setattr(store_move, "pending", pending)
    monkeypatch.setattr(store_pin, "unpin", unpin)
    monkeypatch.setattr(store_pin, "pending", pending_unpins)
    done = [
        store_sweep.StoreSweep(org="o", store="crs-1", ineligible=["a", "b"], evict="d"),
        store_sweep.StoreSweep(org="o", store="crs-2"),
    ]
    await store_sweep._moves(done, repo=object())
    assert moved == [("o", "a", "crs-1"), ("o", "b", "crs-1"), ("o", "c", ""), ("o", "d", "crs-1")]
    # Every unpin under way is resumed too.
    assert unpinned == [("o", "f"), ("o", "e")]


async def test_a_failed_join_is_logged_with_its_member_and_noted_and_the_rest_still_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.code.app.index.store_control.keeper import join as store_join
    from server.observability import degradations

    stepped: list[str] = []

    async def advance(org: str, ns: str, *, repo: object) -> str:
        stepped.append(ns)
        if ns == "a":
            raise RuntimeError("lease lost")
        return store_join.JOINED

    monkeypatch.setattr(store_join, "advance", advance)
    degradations.begin()
    await store_sweep._joins(
        store_sweep.StoreSweep(org="o", store="crs-1", join=["a", "b"]), repo=object()
    )
    noted = degradations.current()
    assert stepped == ["a", "b"]  # one failed join never stops the next member
    assert any(
        "store join: a failed: RuntimeError: lease lost" in r.getMessage() for r in caplog.records
    )
    assert noted and "store_join_failed" in noted[0]


def _step_names() -> list[str]:
    return [name for name, _ in NAMESPACE_STEPS]


def test_the_release_follows_the_purge_and_membership_is_forgotten_last() -> None:
    names = _step_names()
    purge = names.index("code_index.purge")
    assert names[purge + 1] == "code_store.release"
    # `copy_rules.delete` runs after them: a rule saved while the saga ran is deleted by it.
    assert names[-3:] == ["code_store.forget", "knowledge_mirrors.forget", "copy_rules.delete"]
    # step-only: they own no census table, and the resume check knows them
    assert {"code_store.release", "code_store.forget"} <= set(census.STEP_ONLY_TABLES)


def test_the_purge_hands_an_erased_trunks_role_on_first(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from server.erasure.app import saga_steps

    calls: list[str] = []

    async def refuse(*a: object) -> None:
        calls.append("fence")

    async def succeed(org: str, ns: str, **_kw: object) -> int:
        calls.append(f"succession:{ns}")
        return 1

    async def purge(*a: object, **kw: object) -> int:
        calls.append("purge")
        return 0

    monkeypatch.setattr(saga_steps.erasing, "refuse_while_in_use", refuse)
    monkeypatch.setattr(membership, "succeed_trunk", succeed)
    monkeypatch.setattr(saga_steps.memory_steps, "purge_code_index_by_namespace", purge)
    asyncio.run(saga_steps._step_purge_code_index_by_ns("acme", ["w-main", "w-dev"]))
    assert calls == ["fence", "succession:w-main", "succession:w-dev", "purge"]


def _cfg(ns: str, branch: str) -> RepoConfig:
    return RepoConfig(
        org="acme",
        namespace=ns,
        repo="acme/widgets",
        git_dir="/m/widgets.git",
        git_remote="https://example.test/acme/widgets.git",
        git_branch=branch,
        path_prefixes=(),
        github_token="",
    )


@pytest.fixture
def registry() -> object:
    yield
    stores.reset_for_tests()


def _rows(trunk: str) -> list[dict[str, object]]:
    store = "crs-" + "a" * 24
    return [
        {
            "org": "acme",
            "namespace": store,
            "row_kind": "repository",
            "trunk_namespace": trunk,
            "active": True,
        },
        *(
            {
                "org": "acme",
                "namespace": ns,
                "row_kind": "member",
                "repository": store,
                "store": store,
                "active": True,
            }
            for ns in ("w-main", "w-dev", "w-r1")
        ),
    ]


def test_the_recorded_trunk_holds_the_docs_and_the_trunk_role(registry: object) -> None:
    entries = [_cfg("w-main", "main"), _cfg("w-dev", "dev"), _cfg("w-r1", "release/1")]
    stores.set_store_rows(_rows("w-main"))
    assert repos.repo_members("acme", "acme/widgets", entries)[0].namespace == "w-main"
    assert repos.trunk_entry(entries[2], entries) == entries[0]
    # The role moved (trunk succession): a `main` branch no longer holds it.
    stores.set_store_rows(_rows("w-dev"))
    assert repos.repo_members("acme", "acme/widgets", entries)[0].namespace == "w-dev"
    assert repos.trunk_entry(entries[2], entries) == entries[1]
    assert repos.trunk_entry(entries[0], entries) == entries[1]
    assert repos.trunk_entry(entries[1], entries) is None


def test_a_single_branch_repository_keeps_the_name_rule(registry: object) -> None:
    entries = [_cfg("w-dev", "dev"), _cfg("w-main", "main")]
    stores.set_store_rows([])
    assert repos.repo_members("acme", "acme/widgets", entries)[0].namespace == "w-main"
    assert repos.trunk_entry(entries[0], entries) == entries[1]


def test_the_sweep_is_a_registered_worker() -> None:
    from server.workers.registry import _WORKERS

    row = next(w for w in _WORKERS if w.name == "code_store_sweep")
    assert row.module == "server.code.workers.store_sweep"


# --- a `crs-` row no member names ------------------------------------------------


# The clock of the tests that judge a row's age: two days past the rows' `updated_at`.
_LATER = datetime(2026, 12, 3, 0, 0)


def _store_row(
    store: str = "crs-old",
    *,
    org: str = "acme",
    updated_at: Any = datetime(2026, 12, 1, 0, 0),
    active: bool = True,
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": store,
        "row_kind": "repository",
        "store": store,
        "repository": store,
        "trunk_namespace": "code-w",
        "id_seed": "code-w",
        "active": active,
        "updated_at": updated_at,
    }


def _member_row(
    namespace: str = "code-w", store: str = "crs-a", *, org: str = "acme", active: bool = True
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "row_kind": "member",
        "store": store,
        "repository": store,
        "active": active,
        "updated_at": datetime(2026, 12, 1, 0, 0),
    }


@pytest.fixture(autouse=True)
def _store_lock_free(monkeypatch: pytest.MonkeyPatch, no_views: None) -> None:
    import contextlib

    @contextlib.asynccontextmanager
    async def free(_org: str, _store: str) -> Any:
        yield None

    monkeypatch.setattr(membership, "_store_lock", free)


def _toggles(repo: StoreKeysFake, moves: dict[tuple[str, str], str]) -> None:
    """The moves under way, as the toggles of the seeded members' entries."""
    for (_org, ns), raw in moves.items():
        step = json.loads(raw)
        for k, sk in list(repo.keys.items()):
            if ns in sk.body["members"]:
                body = json.loads(json.dumps(sk.body))
                body["members"][ns]["toggle"] = {
                    "kind": "move",
                    "phase": step["phase"],
                    "store": step.get("store", ""),
                    "rev": step.get("version"),
                }
                repo.keys[k] = sk.__class__(sk.key, sk.rev, sk.gen, sk.by, body)


class _Repo(StoreKeysFake):
    """The store keys and the state deletes a reap and a forget make."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self.seed(rows)
        self._seeded = {
            (r["org"], r["namespace"]): (r.get("active"), r.get("trunk_namespace"))
            for r in self.rows()
        }
        self.deleted: dict[str, list[tuple[str, str]]] = {"state": [], "intents": [], "views": []}
        self.reclaimed: list[tuple[str, str]] = []
        self.dropped: list[tuple[str, str]] = []
        self._ch = None

    async def drop_store_content(self, org: str, store: str) -> dict[str, int]:
        return {}

    async def drop_store_member_rows(self, org: str, store: str) -> None:
        self.dropped.append((org, store))

    async def reclaim_store_rows(
        self, org: str, store: str, mark_version: int, grace_s: float
    ) -> dict[str, int]:
        self.reclaimed.append((org, store))
        return {}

    @property
    def inserted(self) -> list[dict[str, Any]]:
        """The rows a change made: the ones whose activity or trunk differ from the seed."""
        return [
            r
            for r in StoreKeysFake.rows(self)
            if self._seeded.get((r["org"], r["namespace"]))
            != (r.get("active"), r.get("trunk_namespace"))
        ]

    async def delete_store_state(self, org: str, store: str) -> int:
        self.deleted["state"].append((org, store))
        return 1

    async def delete_store_intents(self, org: str, store: str) -> int:
        self.deleted["intents"].append((org, store))
        return 0

    async def delete_store_view_stats(self, org: str, store: str) -> None:
        self.deleted["views"].append((org, store))


async def test_a_repository_row_no_member_names_is_taken_back() -> None:
    """Two rows: a store whose member was retired and whose erasure stopped
    before `code_store.forget`, so the member row names a newer store and this one nothing
    names at all. The sweep takes it back with the state rows it wrote; nothing else
    would, since `sweep_store` only looks at stores a member row names."""
    repo = _Repo([_store_row("crs-old"), _store_row("crs-new"), _member_row(store="crs-new")])
    reaped = await membership.reap_memberless(StoreKeysFake.rows(repo), repo=repo, now=_LATER)
    assert reaped == [("acme", "crs-old")]
    [row] = repo.inserted
    assert row["namespace"] == "crs-old" and row["active"] is False
    assert repo.deleted == {
        "state": [("acme", "crs-old")],
        "intents": [("acme", "crs-old")],
        "views": [("acme", "crs-old")],
    }
    assert repo.deleted["state"] == [("acme", "crs-old")], "the content and state go with the row"


async def test_a_memberless_store_is_taken_back_whatever_its_age() -> None:
    """A creation is one write of the repository with its first member, so a store no member
    names is no creation a moment away from its member: nothing waits out a grace."""
    repo = _Repo([_store_row("crs-just-made", updated_at=_LATER)])
    rows = StoreKeysFake.rows(repo)
    assert await membership.reap_memberless(rows, repo=repo, now=_LATER) == [
        ("acme", "crs-just-made")
    ]


async def test_a_store_whose_last_member_was_forgotten_is_finished_not_left_active() -> None:
    """A forget marks the store retiring in the write that makes its last member inactive; a
    store still active with only inactive members is one whose forget stopped after it."""
    repo = _Repo([_store_row("crs-a"), _member_row(store="crs-a", active=False)])
    rows = StoreKeysFake.rows(repo)
    assert await membership.reap_memberless(rows, repo=repo, now=_LATER) == [("acme", "crs-a")]


async def test_the_last_members_forget_clears_the_stores_state(no_views: None) -> None:
    """The member removal no erasure reaches (content of its own, so `release` does
    nothing): forgetting it also forgets the store's mark, scan factor and statistics
    once no member is left."""
    repo = _ReleaseRepo([_store_row("crs-a"), _member_row(store="crs-a")])
    written = await membership.forget_member("acme", "code-w", repo=repo)
    assert written == 2
    assert {r["namespace"]: r["active"] for r in repo.inserted} == {"code-w": False, "crs-a": False}
    assert repo.deleted["state"] == [("acme", "crs-a")]
    assert repo.deleted["intents"] == [("acme", "crs-a")]
    assert repo.deleted["views"] == [("acme", "crs-a")]


async def test_the_pass_does_not_sweep_the_store_it_took_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sweep_all` reaps from a snapshot that still calls the row active. Sweeping that
    row afterwards writes ρ, the statistics and a fresh mark under the store the reap
    just cleared, so the state rows the deletes exist to remove come straight back."""
    swept: list[str] = []

    async def sweep_store(
        org: str, row: dict[str, Any], rows: list[dict[str, Any]], *, repo: Any | None = None
    ) -> store_sweep.StoreSweep:
        swept.append(str(row["namespace"]))
        return store_sweep.StoreSweep(org=org, store=str(row["namespace"]))

    async def no_moves(done: list[store_sweep.StoreSweep], repo: Any) -> None:
        return None

    monkeypatch.setattr(store_sweep, "sweep_store", sweep_store)
    monkeypatch.setattr(store_sweep, "_moves", no_moves)
    repo = _Repo([_store_row("crs-old"), _store_row("crs-new"), _member_row(store="crs-new")])
    await store_sweep.sweep_all(repo=repo)
    assert swept == ["crs-new"], "a retired store is no member's, so it is never swept"
    assert repo.deleted["state"] == [("acme", "crs-old")]


async def test_a_member_that_is_not_the_last_leaves_the_stores_state(no_views: None) -> None:
    """Another member still reads the store: its state is the repository's, not the
    removed member's to clear."""
    repo = _ReleaseRepo(
        [
            _store_row("crs-a"),
            _member_row("code-w", store="crs-a"),
            _member_row("code-w-dev", store="crs-a"),
        ]
    )
    assert await membership.forget_member("acme", "code-w", repo=repo) == 1
    assert [r["namespace"] for r in repo.inserted] == ["code-w"]
    assert repo.deleted == {"state": [], "intents": [], "views": []}
    assert repo.content_dropped == []


# --- the saga's release ---------------------------------------------------------


class _ReleaseRepo(_Repo):
    """The store's mark, reclaim and leftover check a release runs."""

    def __init__(self, rows: list[dict[str, Any]], *, leftovers: int = 0) -> None:
        super().__init__(rows)
        self._ch = None
        self.leftovers = leftovers
        self.dropped: list[tuple[str, str]] = []
        self.reclaimed = 0
        self.content_dropped: list[tuple[str, str]] = []
        self.open_mark: Mark | None = None
        self.reclaimed_at = 0
        self.asked: tuple[int, float] | None = None
        self.marks: list[Mark] = []
        self.stats: list[list[str]] = []

    async def drop_member_rows(self, org: str, ns: str) -> None:
        self.dropped.append((org, ns))

    async def state_values_for_keys(self, keys: list[str]) -> dict[str, dict[tuple[str, str], str]]:
        return {k: {} for k in keys}

    async def drop_store_content(self, org: str, store: str) -> dict[str, int]:
        self.content_dropped.append((org, store))
        return {"loom.code_chunks": 3, "loom.code_chunks_prefix": 3}

    async def store_mark(self, org: str, store: str) -> Mark:
        return self.open_mark or Mark()

    async def set_store_mark(self, org: str, store: str, mark: Mark) -> None:
        self.marks.append(mark)

    async def reclaim_store_rows(
        self, org: str, store: str, mark_version: int, grace_s: float
    ) -> dict[str, int]:
        self.reclaimed += 1
        self.reclaimed_at = mark_version
        return {"loom.code_chunks": 4}

    async def recompute_store_stats(self, org: str, store: str, members: list[str]) -> int:
        self.stats.append(members)
        return 1

    async def store_rows_unnamed_before(
        self, org: str, store: str, before_version: int, grace_s: float
    ) -> int:
        self.asked = (before_version, grace_s)
        return self.leftovers


@pytest.fixture
def no_views(monkeypatch: pytest.MonkeyPatch):
    from contextlib import asynccontextmanager

    from server.code.app.index import retire
    from server.code.store.index import content_store
    from server.core import leases

    async def refresh(ch: Any) -> None:
        return None

    @asynccontextmanager
    async def held(name: str, **kw: Any):
        yield None

    async def eligible(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(retire, "refresh_code_views", refresh)
    monkeypatch.setattr(leases, "cluster_lease", held)
    previous = content_store.use_eligibility(eligible)
    try:
        yield
    finally:
        content_store.use_eligibility(previous)


async def test_the_last_member_takes_the_stores_content_with_it(
    no_views: None,
) -> None:
    """A row goes when no member names it: the last member leaving takes every row of the
    store, so a branch added again under the same name starts clean. `forget` tombstones
    the store and clears the trunk it no longer has."""
    repo = _ReleaseRepo([_store_row("crs-a"), _member_row(store="crs-a")])
    assert await membership.release_member("acme", "code-w", repo=repo) == 6
    assert repo.dropped == [("acme", "code-w")], "its bindings go, before anything counts"
    assert repo.content_dropped == [("acme", "crs-a")], "every row of the store goes"
    assert repo.reclaimed == 0, "no marked reclaim: nothing names a row to keep"
    assert repo.asked is None, "nothing left to check when everything is dropped"
    assert repo.deleted["state"] == [("acme", "crs-a")]
    assert repo.deleted["intents"] == [("acme", "crs-a")]
    assert repo.deleted["views"] == [("acme", "crs-a")]

    assert await membership.forget_member("acme", "code-w", repo=repo) == 2
    head = next(r for r in repo.inserted if r["namespace"] == "crs-a")
    assert head["active"] is False and head["trunk_namespace"] == "", (
        "a tombstoned store names no trunk: the namespace it named is gone"
    )


async def test_a_saga_erasing_every_member_takes_the_last_member_path(
    no_views: None,
) -> None:
    """A saga that erases several namespaces releases them one by one while the registry
    still lists the others as active until `forget`; the members it is erasing are not
    'left'. Else the store is reclaimed by the marked path, which keeps every row a young
    intent pins, and `forget` then orphans them for a re-add to adopt."""
    repo = _ReleaseRepo([_store_row("crs-a"), _member_row("code-w"), _member_row("code-w-dev")])
    leaving = ["code-w", "code-w-dev"]
    assert await membership.release_member("acme", "code-w", repo=repo, leaving=leaving) == 6
    assert repo.content_dropped == [("acme", "crs-a")]
    assert repo.reclaimed == 0


async def test_a_release_that_reclaimed_everything_a_member_held_does_not_fail(
    no_views: None,
) -> None:
    """The leftover check is the delete's own post-condition: a row a younger intent
    pins is live by the store's rule (an adopter may name it), so a sibling branch
    still ingesting must not fail the erased one's release. The check carries the grace,
    as the delete does."""
    repo = _ReleaseRepo([_store_row("crs-a"), _member_row("code-w"), _member_row("code-w-dev")])
    assert await membership.release_member("acme", "code-w", repo=repo) == 4
    assert repo.reclaimed == 1
    assert repo.asked is not None and repo.asked[1] == store_sweep._grace_s()
    assert repo.marks and not repo.marks[-1].open
    assert repo.stats == [["code-w-dev"]]


async def test_a_release_marks_its_own_generation_whatever_mark_the_sweep_left_open(
    no_views: None,
) -> None:
    """The sweep ends every pass with an open mark, as old as that pass: a release that
    reclaimed under it would leave the rows written since, and its leftover check, bounded
    the same, could not see them."""
    repo = _ReleaseRepo([_store_row("crs-a"), _member_row("code-w"), _member_row("code-w-dev")])
    repo.open_mark = Mark(generation=7, mark_version=1_000, open=True)
    await membership.release_member("acme", "code-w", repo=repo)
    assert repo.reclaimed_at > 1_000, "reclaimed under a mark taken now, not the sweep's"
    assert repo.asked is not None and repo.asked[0] == repo.reclaimed_at
    assert repo.marks[0].generation == 8 and repo.marks[0].open
    assert not repo.marks[-1].open


async def test_an_unpinned_row_the_reclaim_missed_still_fails_the_release(
    no_views: None,
) -> None:
    repo = _ReleaseRepo(
        [_store_row("crs-a"), _member_row("code-w"), _member_row("code-w-dev")],
        leftovers=2,
    )
    with pytest.raises(membership.StoreRowsLeft):
        await membership.release_member("acme", "code-w", repo=repo)


# --- the line ticks at a start, not after the stagger ----------------------------


class _SweepClock(StoreKeysFake):
    """The two reads the first-pass check makes: the moves under way (`store_move`,
    through `state_values_for_keys`) and when the sweep last wrote (`sweep_written_at`)."""

    def __init__(
        self,
        *,
        moves: dict[tuple[str, str], str] | None = None,
        written_at: datetime | None = None,
    ) -> None:
        super().__init__()
        self._written_at = written_at
        if moves:
            self.seed(
                [
                    _store_row("crs-a"),
                    *[_member_row(ns, store="", org=o) for (o, ns) in moves],
                ]
            )
            _toggles(self, moves)

    async def sweep_written_at(self) -> datetime | None:
        return self._written_at


def test_the_sweep_has_a_first_pass_hook() -> None:
    """Without one, the supervisor waits `crc32("code_store_sweep") % 3600` seconds —
    up to a full interval — before the first pass of every process. A switched move
    finishes on the pass after the one that switched it, so a restart inside that
    window leaves the member rows and the store's unshared rows pinned."""
    from server.workers import registry

    spec = next(s for s in registry.enabled_workers() if s.name == "code_store_sweep")
    assert spec.first_pass_hook() is not None, (
        "the store sweep waits out the boot stagger: no first_pass_due on its registry row"
    )


async def test_a_move_under_way_runs_the_sweep_at_a_start() -> None:
    """A `switched` move's `_finish` is the next pass's work: it must not wait an hour."""
    from server.code.workers import store_sweep as worker

    repo = _SweepClock(moves={("acme", "code-w-dev"): '{"phase": "switched", "version": 7}'})
    assert await worker.due_now(repo) is True


async def test_a_line_older_than_the_interval_runs_at_a_start() -> None:
    """A pass that has not run for an interval is what a restart after a gap finds."""
    from server.code.workers import store_sweep as worker

    repo = _SweepClock(written_at=datetime(2026, 12, 4, 12, 0))
    assert await worker.due_now(repo, now=datetime(2026, 12, 4, 13, 0, 1)) is True


async def test_a_line_newer_than_the_interval_keeps_the_stagger() -> None:
    """A sweep that just wrote owes nothing: the stagger stands, no extra pass."""
    from server.code.workers import store_sweep as worker

    repo = _SweepClock(written_at=datetime(2026, 12, 4, 12, 0))
    assert await worker.due_now(repo, now=datetime(2026, 12, 4, 12, 1)) is False


async def test_a_line_no_pass_ever_wrote_runs_at_a_start() -> None:
    """A deployment's first process finds no mark: the pass that writes one is owed now."""
    from server.code.workers import store_sweep as worker

    assert await worker.due_now(_SweepClock(), now=datetime(2026, 12, 4, 12, 0)) is True


class _Registry(_ReleaseRepo):
    """A registry that keeps what is written to it, and the order of the store's purge and
    the tombstone."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.order: list[str] = []

    async def cas_store_key(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        landed = await super().cas_store_key(key, rev, gen, body)
        if landed:
            if not body["repository"]["active"]:
                self.order.append(f"tombstone:{body['repository']['namespace']}")
            for ns, m in body["members"].items():
                if not m["active"]:
                    self.order.append(f"tombstone:{ns}")
        return landed

    async def drop_store_content(self, org: str, store: str) -> dict[str, int]:
        self.order.append("content")
        return await super().drop_store_content(org, store)


def _moved_out(namespace: str) -> dict[str, Any]:
    """A member row after its move out: content of its own, no store it reads, and still
    its repository's (the registry keeps `repository` for the repository's history)."""
    return {**_member_row(namespace, store="crs-a"), "store": ""}


async def test_the_last_member_moved_out_takes_the_stores_content_at_its_forget(
    no_views: None,
) -> None:
    """A member that moved to own rows names no store, so its release has nothing to
    purge, yet the store still holds the chunks the move copied from. When it is the last
    member the forget decides it under the store's lease and takes every row before the
    tombstone, so the repository is not retired with its chunks present."""
    repo = _Registry([_store_row("crs-a"), _moved_out("code-w"), _moved_out("code-w-dev")])
    for ns in ("code-w", "code-w-dev"):
        assert await membership.release_member("acme", ns, repo=repo) == 0
        await membership.forget_member("acme", ns, repo=repo)
    assert repo.content_dropped == [("acme", "crs-a")]
    assert repo.order.index("content") < repo.order.index("tombstone:crs-a")
    assert repo.deleted["state"] == [("acme", "crs-a")]


async def test_two_removals_that_each_saw_the_other_active_still_purge_at_the_last_forget(
    no_views: None,
) -> None:
    """Two erasures that interleave: each release reads the other member as active, so
    neither purges, and the first forget finds the second still active. The last forget
    is the decision that nothing is left, taken under the lease from a fresh registry."""
    repo = _Registry(
        [
            _store_row("crs-a"),
            _member_row("code-w", store="crs-a"),
            _member_row("code-w-dev", store="crs-a"),
        ]
    )
    await membership.release_member("acme", "code-w", repo=repo)
    await membership.release_member("acme", "code-w-dev", repo=repo)
    assert repo.content_dropped == []
    await membership.forget_member("acme", "code-w", repo=repo)
    assert repo.content_dropped == [], "a member is still left"
    await membership.forget_member("acme", "code-w-dev", repo=repo)
    assert repo.content_dropped == [("acme", "crs-a")]
    head = next(r for r in StoreKeysFake.rows(repo) if r["namespace"] == "crs-a")
    assert head["active"] is False and head["trunk_namespace"] == ""


async def test_a_withdrawal_that_fails_after_the_bindings_go_has_already_asked_for_a_full_republish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release drops the member's bindings first and can fail after it (reclaim, statistics).
    With no bindings the next sweep does not withdraw again, and when the member is eligible
    the publish would go on from the old mark, stamping a head whose unchanged paths are not
    in the store. The published mark, marker and cursor are reset before the release starts, so
    whatever stops it, the publication that follows is whole."""
    from contextlib import asynccontextmanager

    from server.code.app.index import store_publish
    from server.code.app.index.store_control.keeper import fence as entry_fence

    log: list[str] = []

    @asynccontextmanager
    async def fenced(org: str, ns: str, **kw: Any):
        yield None

    async def release(org: str, ns: str, **kw: Any) -> int:
        log.append("release")
        raise membership.StoreRowsLeft("reclaim failed after the bindings went")

    class _State:
        async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
            log.append(f"{key}={value}")

    monkeypatch.setattr(entry_fence, "fenced", fenced)
    monkeypatch.setattr(membership, "release_member", release)
    with pytest.raises(membership.StoreRowsLeft):
        await membership.withdraw_member("acme", "code-w", repo=_State())
    assert log == [
        f"{store_publish.MARK_KEY}=0",
        f"{store_publish.MARKER_KEY}=",
        f"{store_publish.CURSOR_KEY}=",
        "release",
    ]


async def test_a_queued_move_of_a_suspended_org_does_not_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep takes registry work only for orgs that take it, and a move queued before
    the org was suspended is persisted: it copies content in and changes membership, which
    is the work the stop gate holds back. It resumes when the org takes work again."""
    from server.code.app.index.store_control.keeper import move as store_move
    from server.code.app.index.store_control.keeper import pin as store_pin

    moved: list[tuple[str, str]] = []

    async def pending(repo: Any) -> list[tuple[str, str]]:
        return [("acme", "code-w"), ("beta", "code-x")]

    async def move_out(org: str, ns: str, *, repo: Any, store: str = "") -> str:
        moved.append((org, ns))
        return ""

    async def resume(repo: Any) -> list[tuple[str, str]]:
        return []

    async def refused() -> list[str]:
        return ["acme"]

    monkeypatch.setattr(store_move, "pending", pending)
    monkeypatch.setattr(store_move, "move_out", move_out)
    monkeypatch.setattr(store_pin, "resume_pending", resume)
    monkeypatch.setattr(store_sweep.org_registry, "work_refused", refused)
    await store_sweep._moves([], object())
    assert moved == [("beta", "code-x")]


class _Moving(_ReleaseRepo):
    """A release repository whose registry also records the moves under way."""

    def __init__(self, rows: list[dict[str, Any]], moves: dict[tuple[str, str], str]) -> None:
        super().__init__(rows)
        self.moves = moves
        _toggles(self, moves)


async def test_a_release_leaves_the_store_while_a_sibling_is_moving_out_of_it(
    no_views: None,
) -> None:
    """The last member that names the store leaves while another member's move out is in its
    switched phase: that member's registry row names no store, yet a process that has not read
    the switch still reads it through the store's chunks. The store is reclaimed as for any
    release and keeps what the sibling's member rows name."""
    moving = '{"phase": "switched", "store": "crs-a", "version": 7}'
    repo = _Moving(
        [_store_row("crs-a"), _member_row("code-w", store="crs-a"), _moved_out("code-w-dev")],
        {("acme", "code-w-dev"): moving},
    )
    await membership.release_member("acme", "code-w", repo=repo)
    assert repo.content_dropped == [], "the store is not purged under the sibling's move"
    assert repo.reclaimed == 1


async def test_a_release_purges_the_store_when_no_move_is_under_way(no_views: None) -> None:
    repo = _Moving([_store_row("crs-a"), _member_row("code-w", store="crs-a")], {})
    await membership.release_member("acme", "code-w", repo=repo)
    assert repo.content_dropped == [("acme", "crs-a")]


async def test_a_release_leaves_the_store_while_a_sibling_move_is_still_recorded_as_copy(
    no_views: None,
) -> None:
    """The move's switch row (the sibling names no store) is in the registry before its state
    row says so: from its first insert the sibling's readers may read the store through its
    member rows, and the state is still `copy`."""
    copying = '{"phase": "copy", "store": "crs-a"}'
    repo = _Moving(
        [_store_row("crs-a"), _member_row("code-w", store="crs-a"), _moved_out("code-w-dev")],
        {("acme", "code-w-dev"): copying},
    )
    await membership.release_member("acme", "code-w", repo=repo)
    assert repo.content_dropped == [], "the store is not purged under the sibling's move"
    assert repo.reclaimed == 1


async def test_a_release_purges_the_store_when_the_moving_sibling_was_erased(
    no_views: None,
) -> None:
    """A move state of a member whose erasure has finished (its row is inactive) reads no
    store: it does not hold the last reader's purge."""
    copying = '{"phase": "copy", "store": "crs-a"}'
    repo = _Moving(
        [
            _store_row("crs-a"),
            _member_row("code-w", store="crs-a"),
            {**_moved_out("code-w-dev"), "active": False},
        ],
        {("acme", "code-w-dev"): copying},
    )
    await membership.release_member("acme", "code-w", repo=repo)
    assert repo.content_dropped == [("acme", "crs-a")]
