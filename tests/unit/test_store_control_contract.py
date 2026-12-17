"""What the implementation of `CodeStoreControl` promises.

The suite runs over a store the test seeds: the keys are `StoreKeysFake` (a Keeper key with
the compare-and-set it has) and the content statements a repository double, the state machine
under test being the real one. A test names the promise (docs of
`server/code/app/index/store_control/contract.py`), never a statement. The same promises hold
on a real Keeper in `tests/integration/test_code_store_control_keeper_live_ch.py`.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index.store_control import CodeStoreControl, code_store_control
from server.code.app.index.store_control.contract import PINNED, UNPINNED
from server.code.app.index.store_control.keeper import fleet, snapshot, state
from server.code.domain.index import stores
from server.code.store.index import content_store
from server.code.store.index.store_control import StoreKey
from server.code.store.index.store_reclaim import Mark
from server.core import leases
from server.core.errors import OverloadedError
from tests.unit.store_keys_fake import StoreKeysFake

ORG, STORE = "acme", "crs-" + "a" * 24
TRUNK, DEV = "code-main", "code-dev"
LATER = datetime(2026, 12, 14, 12, 0)


def _repository(store: str = STORE, **kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": store,
        "row_kind": stores.REPOSITORY_ROW,
        "store": store,
        "repository": "",
        "trunk_namespace": TRUNK,
        "id_seed": TRUNK,
        "active": True,
        "updated_at": datetime(2026, 12, 1, 0, 0),
        "version": 1,
        **kw,
    }


def _member(ns: str, store: str = STORE, **kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "row_kind": stores.MEMBER_ROW,
        "store": store,
        "repository": STORE,
        "pinned": 0,
        "external": 0,
        "active": True,
        "updated_at": datetime(2026, 12, 1, 0, 0),
        "version": 1,
        **kw,
    }


class _Lock:
    held = False


class _KeeperRepo(StoreKeysFake):
    """The keys, and the content statements the state machine runs, over nothing."""

    def __init__(self) -> None:
        super().__init__()
        self._ch = None
        self.content_dropped: list[tuple[str, str]] = []
        self.purged_under_lock: list[bool] = []
        self.paths: list[str] = []
        self.fail_purge = False

    async def pin_store_paths(self, org: str, store: str, paths: list[str]) -> None:
        self.paths.extend(paths)

    async def drop_member_rows(self, org: str, ns: str) -> None:
        return None

    async def drop_store_member_rows(self, org: str, store: str) -> None:
        return None

    async def drop_store_content(self, org: str, store: str) -> dict[str, int]:
        if self.fail_purge:
            raise RuntimeError("the purge was interrupted")
        self.content_dropped.append((org, store))
        self.purged_under_lock.append(_Lock.held)
        return {"loom.code_chunks": 1}

    async def delete_store_state(self, org: str, store: str) -> int:
        return 0

    async def delete_store_view_stats(self, org: str, store: str) -> None:
        return None

    async def delete_store_intents(self, org: str, store: str) -> int:
        return 0

    async def store_mark(self, org: str, store: str) -> Mark:
        return Mark()

    async def set_store_mark(self, org: str, store: str, mark: Mark) -> None:
        return None

    async def reclaim_store_rows(
        self, org: str, store: str, mark_version: int, grace_s: float
    ) -> dict[str, int]:
        return {"loom.code_chunks": 2}

    async def recompute_store_stats(self, org: str, store: str, members: list[str]) -> int:
        return 1

    async def store_rows_unnamed_before(
        self, org: str, store: str, before_version: int, grace_s: float
    ) -> int:
        return 0


@dataclass
class World:
    """A control over seeded keys, and the observations the promises are about."""

    control: CodeStoreControl
    repo: _KeeperRepo
    pinned_paths: Callable[[], list[str]] = field(default=lambda: [])

    def current(self) -> dict[str, bool]:
        """namespace -> active."""
        return {ns: bool(r["active"]) for ns, r in self.repo.by_namespace().items()}


@contextlib.contextmanager
def _world(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> Iterator[World]:
    from server.code.app.index import retire

    repo = _KeeperRepo()
    repo.seed(rows)

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **_k: Any) -> AsyncIterator[None]:
        _Lock.held = True
        try:
            yield
        finally:
            _Lock.held = False

    async def refresh(_ch: Any) -> None:
        return None

    async def eligible(_org: str, _ns: str) -> bool:
        return True

    async def every_process_reads_stores(_ch: Any) -> bool:
        return True

    async def no_refusal(_ch: Any) -> None:
        return None

    async def registry_read(_ch: Any = None) -> bool:
        stores.set_store_rows(repo.rows())
        return True

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(retire, "refresh_code_views", refresh)
    monkeypatch.setattr(fleet, "fleet_reads_stores", every_process_reads_stores)
    monkeypatch.setattr(fleet, "require_fleet_reads_stores", no_refusal)
    monkeypatch.setattr(snapshot, "read_stores", registry_read)
    # the creation and join paths open the process's repository, as the server does
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda *_a, **_k: repo)
    stores.set_store_rows(repo.rows())
    previous = content_store.use_eligibility(eligible)
    _Lock.held = False
    try:
        yield World(control=code_store_control(repo), repo=repo, pinned_paths=lambda: repo.paths)
    finally:
        content_store.use_eligibility(previous)
        stores.reset_for_tests()


@pytest.fixture
def world_of(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., contextlib.AbstractContextManager[World]]:
    def make(*rows: dict[str, Any]) -> contextlib.AbstractContextManager[World]:
        return _world(monkeypatch, list(rows))

    return make


async def _admits(_org: str, _head: Any) -> bool:
    return True


async def test_the_registry_reads_back_every_row_inactive_ones_included(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK), _member(DEV, active=False)) as w:
        rows = await w.control.read_rows()
        assert {r["namespace"]: r["active"] for r in rows} == {
            STORE: True,
            TRUNK: True,
            DEV: False,
        }
        assert {r["version"] for r in rows} == {1}, "the rows of a key are one revision"


async def test_the_last_members_forget_purges_the_content_and_retires_the_store(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK)) as w:
        assert await w.control.forget_member(ORG, TRUNK) == 2
        assert w.current() == {STORE: False, TRUNK: False}
        assert w.repo.content_dropped == [(ORG, STORE)]
        assert w.repo.purged_under_lock == [True], "the purge runs under the store's lock"
        assert w.repo.by_namespace()[STORE]["trunk_namespace"] == "", "no trunk names a gone one"
        assert len(w.repo.writes) == 2, "the intent, then the completion: two writes of one key"


async def test_a_member_that_is_not_the_last_leaves_the_store_alone(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK), _member(DEV)) as w:
        assert await w.control.forget_member(ORG, TRUNK) == 1
        assert w.current() == {STORE: True, TRUNK: False, DEV: True}
        assert w.repo.content_dropped == []


async def test_a_forget_that_stopped_after_its_first_write_is_finished_by_its_retry(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK)) as w:
        w.repo.fail_purge = True
        with pytest.raises(RuntimeError):
            await w.control.forget_member(ORG, TRUNK)
        left = w.repo.by_namespace()
        assert left[TRUNK]["active"] is False and left[STORE]["active"] is True
        assert left[STORE]["retiring"] is True, "the key names the unfinished step"
        w.repo.fail_purge = False
        assert await w.control.forget_member(ORG, TRUNK) == 1
        assert w.current() == {STORE: False, TRUNK: False}
        assert w.repo.content_dropped == [(ORG, STORE)]


async def test_the_sweep_finishes_a_retirement_no_forget_came_back_to(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(retiring=True), _member(TRUNK, active=False)) as w:
        rows = await w.control.read_rows()
        assert await w.control.reap_memberless(rows, now=LATER) == [(ORG, STORE)]
        assert w.current() == {STORE: False, TRUNK: False}
        assert w.repo.content_dropped == [(ORG, STORE)]


async def test_a_repository_no_member_names_is_taken_back_with_its_content(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository("crs-old"), _repository(), _member(TRUNK)) as w:
        rows = await w.control.read_rows()
        assert await w.control.reap_memberless(rows, now=LATER) == [(ORG, "crs-old")]
        assert w.current()["crs-old"] is False and w.current()[STORE] is True


async def test_a_join_is_one_write_of_the_stores_key(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK, pinned=1, store="")) as w:
        name = await w.control.join_member(
            ORG, TRUNK, DEV, org_readable=True, pinned=False, admits=_admits
        )
        assert name == STORE
        assert [rev for _key, rev, _body in w.repo.writes] == [2]
        assert w.current()[DEV] is True and w.repo.by_namespace()[DEV]["store"] == STORE


async def test_a_join_to_a_source_no_store_holds_writes_nothing(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository()) as w:
        assert (
            await w.control.join_member(
                ORG, "code-nobody", DEV, org_readable=True, pinned=False, admits=_admits
            )
            is None
        )
        assert w.repo.writes == []


async def test_a_join_that_loses_the_race_to_the_last_forget_finds_the_store_retired(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    """The join read the store live; the last member's forget lands first. Its write is lost
    to the key's revision, it decides again from what is there, and joins nothing to a
    retired store."""
    with world_of(_repository(), _member(TRUNK)) as w:

        async def forget_first(_fake: Any, _key: str) -> None:
            await w.control.forget_member(ORG, TRUNK)

        w.repo.interfere = forget_first
        name = await w.control.join_member(
            ORG, TRUNK, DEV, org_readable=True, pinned=False, admits=_admits
        )
        assert name is None
        assert DEV not in w.repo.by_namespace() or not w.current()[DEV]
        assert w.repo.lost == 1, "the join's first write lost to the forget's"


REMOTE = "https://github.com/acme/app.git"


def _creation(**kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": DEV,
        "repo": "acme/app",
        "git_remote": REMOTE,
        "branch": "dev",
        "classification": "standard",
        "join_policy": "open",
        "path_prefixes": [],
        "exclude": [],
        "exclude_generated": True,
        **kw,
    }


async def test_a_creation_that_reads_a_store_being_retired_refuses(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    from server.code.domain.index.remote import repo_key

    identity = repo_key("acme/app", REMOTE)
    with world_of(_repository(retiring=True, repo_key=identity), _member(TRUNK, active=False)) as w:
        with pytest.raises(OverloadedError):
            await w.control.create_store(**_creation())
        assert w.repo.writes == []


async def test_a_creation_revives_the_tombstoned_store_under_its_name_and_seed(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    from server.code.domain.index.remote import repo_key

    identity = repo_key("acme/app", REMOTE)
    with world_of(
        _repository(active=False, repo_key=identity, id_seed="old-seed"),
        _member(TRUNK, active=False),
    ) as w:
        assert await w.control.create_store(**_creation()) == STORE
        rows = w.repo.by_namespace()
        assert rows[STORE]["active"] is True and rows[STORE]["id_seed"] == "old-seed"
        assert rows[STORE]["trunk_namespace"] == DEV and rows[DEV]["active"] is True


async def test_two_creations_of_one_repository_meet_on_one_key_and_one_lands(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    from server.core.errors import ValidationError

    with world_of() as w:

        async def the_other_first(_fake: Any, _key: str) -> None:
            await w.control.create_store(**_creation(namespace=TRUNK, branch="main"))

        # the first creation writes (a create, not a compare-and-set): the other lands first
        real = w.repo.create_store_key
        raced = False

        async def create(key: str, body: dict[str, Any]) -> bool:
            nonlocal raced
            if not raced:
                raced = True
                await the_other_first(w.repo, key)
            return await real(key, body)

        w.repo.create_store_key = create  # type: ignore[method-assign]
        with pytest.raises(ValidationError) as refused:
            await w.control.create_store(**_creation())
        assert refused.value.extra.get("code") == "REPO_EXISTS"
        assert len(w.repo.keys) == 1 and w.current()[TRUNK] is True


async def test_two_forgets_of_the_last_two_members_purge_the_store_once(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    """Each decided from a read that showed the other active; of the two writes one lands and
    the other decides again and finds it is the last."""
    with world_of(_repository(), _member(TRUNK), _member(DEV)) as w:

        async def the_other_first(_fake: Any, _key: str) -> None:
            await w.control.forget_member(ORG, DEV)

        w.repo.interfere = the_other_first
        await w.control.forget_member(ORG, TRUNK)
        assert w.current() == {STORE: False, TRUNK: False, DEV: False}
        assert w.repo.content_dropped == [(ORG, STORE)], "purged once, by the last"


async def test_a_toggle_to_the_mapping_a_member_already_has_writes_nothing(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK, pinned=1, store=""), _member(DEV)) as w:
        assert await w.control.pin(ORG, TRUNK) == PINNED
        assert await w.control.unpin(ORG, DEV) == UNPINNED
        assert w.repo.writes == []


async def test_pinned_paths_reach_the_store(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository()) as w:
        await w.control.pin_paths(ORG, STORE, ["a.py", "b.py"])
        assert w.pinned_paths() == ["a.py", "b.py"]


# -- a decision that runs again on a state already holding its own write ------------------------


def _lose_the_answer_once(repo: _KeeperRepo, statement: str) -> None:
    """Make `statement` (`create_store_key`, `cas_store_key`) land once and answer False: the
    document is in the key, its answer was lost on the way back, and `mutate` decides again."""
    real = getattr(repo, statement)
    lost: list[int] = []

    async def write(*args: Any) -> bool:
        landed = bool(await real(*args))
        if landed and not lost:
            lost.append(1)
            return False
        return landed

    setattr(repo, statement, write)


async def test_a_creation_whose_create_answer_was_lost_keeps_the_store_it_made(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    """The create landed and its answer was lost: the retry reads the store this call made
    and answers it, not REPO_EXISTS against it, and writes nothing again."""
    with world_of() as w:
        _lose_the_answer_once(w.repo, "create_store_key")
        name = await w.control.create_store(**_creation())
        rows = w.repo.by_namespace()
        assert rows[name]["row_kind"] == stores.REPOSITORY_ROW and rows[name]["active"] is True
        assert rows[DEV]["active"] is True and rows[DEV]["repository"] == name
        assert len(w.repo.writes) == 1, "the retry held its own write: no second write"


async def test_a_creation_answered_not_landed_after_a_join_built_on_it_keeps_the_store(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    """The create landed, another writer joined a member to it (the key moved past the
    create's revision) and the create was answered not landed: the retry finds the store it
    made and keeps it, not REPO_EXISTS."""
    with world_of() as w:
        real = w.repo.create_store_key

        async def create(key: str, body: dict[str, Any]) -> bool:
            landed = await real(key, body)
            if not landed:
                return False
            cur = w.repo.keys[key]
            other = state.edited(cur.body)
            other["members"]["code-other"] = state.member_entry(
                str(other["repository"]["namespace"]), pinned=True
            )
            w.repo.keys[key] = StoreKey(key, cur.rev + 1, cur.gen, "w", other)
            return False

        w.repo.create_store_key = create  # type: ignore[method-assign]
        name = await w.control.create_store(**_creation())
        rows = w.repo.by_namespace()
        assert rows[name]["active"] is True
        assert rows[DEV]["active"] is True and rows["code-other"]["active"] is True
        assert len(w.repo.writes) == 1, "only the creation wrote; the retry kept its state"


async def test_a_join_whose_answer_was_lost_after_its_write_landed_answers_the_same(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK, pinned=1, store="")) as w:
        _lose_the_answer_once(w.repo, "cas_store_key")
        name = await w.control.join_member(
            ORG, TRUNK, DEV, org_readable=True, pinned=False, admits=_admits
        )
        assert name == STORE
        assert w.repo.by_namespace()[DEV]["store"] == STORE
        assert len(w.repo.writes) == 1, "the retry decided on its own write and wrote nothing"


async def test_a_backfill_whose_answer_was_lost_answers_the_members_it_joined(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.index import repos
    from server.code.domain.index.remote import repo_key

    identity = repo_key("acme/app", REMOTE)
    src = SimpleNamespace(repo="acme/app", git_remote=REMOTE, namespace=TRUNK)
    configured = SimpleNamespace(
        org=ORG, namespace=DEV, repo="acme/app", git_remote=REMOTE, source="registry"
    )
    with world_of(_repository(repo_key=identity), _member(TRUNK, pinned=1, store="")) as w:
        monkeypatch.setattr(repos, "configured_repos", lambda: [configured])
        _lose_the_answer_once(w.repo, "cas_store_key")
        joined = await w.control.backfill_members(ORG, src, STORE)
        assert joined == [DEV], "the answer names the members this call joined"
        assert w.repo.by_namespace()[DEV]["active"] is True
        assert len(w.repo.writes) == 1, "the retry decided on its own write and wrote nothing"


async def test_a_leave_whose_answer_was_lost_writes_nothing_more(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK), _member(DEV)) as w:
        _lose_the_answer_once(w.repo, "cas_store_key")
        await w.control.leave_member(ORG, DEV)
        assert w.current() == {STORE: True, TRUNK: True, DEV: False}
        assert len(w.repo.writes) == 1, "the retry decided on its own write and wrote nothing"


async def test_an_undo_of_a_creation_whose_answer_was_lost_writes_nothing_more(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(DEV)) as w:
        _lose_the_answer_once(w.repo, "cas_store_key")
        await w.control.undo_creation(ORG, STORE, DEV)
        assert w.current() == {STORE: False, DEV: False}
        assert len(w.repo.writes) == 1, "the retry decided on its own write and wrote nothing"


async def test_a_last_forget_whose_answer_was_lost_purges_the_store_once(
    world_of: Callable[..., contextlib.AbstractContextManager[World]],
) -> None:
    with world_of(_repository(), _member(TRUNK)) as w:
        _lose_the_answer_once(w.repo, "cas_store_key")
        await w.control.forget_member(ORG, TRUNK)
        assert w.current() == {STORE: False, TRUNK: False}
        assert w.repo.content_dropped == [(ORG, STORE)], "purged once"
        assert len(w.repo.writes) == 2, "the intent that landed, then the completion"
