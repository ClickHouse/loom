"""The publication contract between a pinned member's publication and the seed
(`store_publish.publish`, `store_publish.published_at_head`, `seed.settled_index_refusal`).

A reader of the member's rows in the store (a branch built from it) relies on them when the
published marker names the member's current `(git_head, top version)`. So:

1. a publication neither starts nor stamps its marker while the member's index is not settled
   (the seed's own rule, `seed.settled_index_refusal`), and `published_at_head` is False then;
2. a cursor that resumes after the source moved publishes again from the start;
3. a publication that finds, just before it stamps, that the source moved stamps nothing.

The member's `(git_head, top version)` is a state row and the newest version of its own chunk
rows; the store layer is a fake, the batch writes are recorded.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from server.code.app.index import erasing, seed, store_publish
from server.code.app.index.bootstrap import CURSOR_KEY as FIRST_INDEX_CURSOR
from server.code.app.index.pass_stream import SLICE_KEY as COMMIT_SLICE
from server.code.domain.index import stores
from server.code.domain.index.state import STAGE_KEY
from server.code.store.index import content_store
from server.core.ch import sequential_reads_active

ORG, NS, STORE = "acme", "code-widgets", "crs-" + "a" * 24


class _Repo:
    """The member's state rows, its newest chunk version and the paths changed since its last
    publication."""

    def __init__(self, paths: list[str]) -> None:
        self.state: dict[str, str] = {"git_head": "c1"}
        self.top = 100
        self.paths = paths

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {k: {"value": v, "detail": ""} for k, v in self.state.items() if v}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key] = value

    async def store_chunk_tables(self) -> list[str]:
        return ["loom.code_chunks"]

    async def own_top_version(self, org: str, ns: str, tables: list[str]) -> int:
        return self.top

    async def publish_changed_paths(
        self, org: str, ns: str, since: int, tables: list[str]
    ) -> list[str]:
        return list(self.paths)

    def cursor(self) -> dict[str, Any]:
        raw = self.state.get(store_publish.CURSOR_KEY, "")
        return json.loads(raw) if raw else {}

    def marker(self) -> dict[str, Any]:
        raw = self.state.get(store_publish.MARKER_KEY, "")
        return json.loads(raw) if raw else {}


class _Batches:
    """The batches `publish` ran; `during` runs inside each (the source moving under it)."""

    def __init__(self) -> None:
        self.ran: list[list[str]] = []
        self.during: Callable[[int], None] = lambda n: None
        self.erased = False  # what the erasure ledger answers


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    batches = _Batches()

    async def eligible(org: str, ns: str) -> bool:
        return True

    async def run_batch(
        repo: Any, org: str, ns: str, store: str, batch: list[str], *a: Any
    ) -> None:
        batches.ran.append(list(batch))
        batches.during(len(batches.ran))

    async def same_readers(base: Any, cfg: Any) -> str:
        return ""

    async def being_erased(org: str, ns: str) -> bool:
        return batches.erased

    monkeypatch.setattr(seed, "access_refusal", same_readers)
    monkeypatch.setattr(erasing, "being_erased", being_erased)
    stores.set_store_rows([])  # the store registry is read, and no store holds these branches
    previous = content_store.use_eligibility(eligible)
    monkeypatch.setattr(store_publish, "_pinned_store", lambda org, ns: STORE)
    monkeypatch.setattr(store_publish, "_publish_batch", run_batch)
    monkeypatch.setattr(store_publish, "_served_table", lambda: "loom.code_chunks")
    monkeypatch.setattr(store_publish, "_BATCH_PATHS", 2)
    yield batches
    content_store.use_eligibility(previous)
    stores.reset_for_tests()


def _repo(n_paths: int = 5) -> _Repo:
    return _Repo([f"p{i}" for i in range(1, n_paths + 1)])


# --- 1. neither a start nor a stamp while the index is not settled ------------------------


@pytest.mark.parametrize(
    ("state", "why"),
    [
        ({COMMIT_SLICE: "c2:3"}, seed.MID_COMMIT),
        ({STAGE_KEY: "indexing"}, "its first index is not finished"),
        ({STAGE_KEY: "queued"}, "its first index is not finished"),
        ({FIRST_INDEX_CURSOR: "40"}, "its first index is not finished"),
        ({"git_head": ""}, "it has no index yet"),
    ],
)
async def test_a_member_whose_index_is_not_settled_is_neither_started_nor_stamped(
    world: _Batches, state: dict[str, str], why: str
) -> None:
    repo = _repo()
    repo.state.update(state)
    out = await store_publish.publish(ORG, NS, repo=repo)
    assert out.refused == why and out.done is False
    assert world.ran == [], "no batch ran"
    assert repo.cursor() == {} and repo.marker() == {}, "no cursor started, no marker stamped"
    # the seed's own refusal is the same rule, in the same words
    assert await seed.settled_index_refusal(repo, ORG, NS) == why


async def test_a_member_that_stops_being_settled_keeps_its_cursor_and_stamps_nothing(
    world: _Batches,
) -> None:
    repo = _repo()
    first = await store_publish.publish(ORG, NS, repo=repo, max_batches=1)
    assert first.done is False and repo.cursor()["after"] == "p2"
    repo.state[COMMIT_SLICE] = "c2:1"  # a commit's slices are being written
    ran = len(world.ran)
    out = await store_publish.publish(ORG, NS, repo=repo)
    assert out.refused == seed.MID_COMMIT and len(world.ran) == ran
    assert repo.cursor()["after"] == "p2" and repo.marker() == {}


async def test_the_base_refusal_keeps_its_words_for_a_base_that_is_not_settled(
    world: _Batches,
) -> None:
    """`seed.base_refusal` asks the shared rule first: its answer for an index with no
    commit yet, mid-commit or first-building is the one the publication gives."""
    repo = _repo()
    base = _Base()
    for state, why in (
        ({"git_head": ""}, "it has no index yet"),
        ({COMMIT_SLICE: "c2:3"}, seed.MID_COMMIT),
        ({STAGE_KEY: "cloning"}, "its first index is not finished"),
    ):
        repo.state = {"git_head": "c1", **state}
        assert await seed.base_refusal(repo, base, _Branch()) == why


class _Base:
    org, namespace = ORG, "code-widgets-main"
    repo, git_remote = "acme/widgets", "https://github.com/acme/widgets.git"
    path_prefixes: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    exclude_generated = True
    embed_exclude: tuple[str, ...] = ()


class _Branch(_Base):
    namespace = "code-widgets-dev"


async def test_published_at_head_is_false_while_the_index_is_not_settled(world: _Batches) -> None:
    repo = _repo()
    assert (await store_publish.publish(ORG, NS, repo=repo)).done is True
    assert repo.marker() == {"commit": "c1", "top": 100}
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is True
    repo.state[COMMIT_SLICE] = "c2:1"  # the marker still names the head, which is mid-commit
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is False
    del repo.state[COMMIT_SLICE]
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is True


# --- 2. a cursor that resumes after the source moved publishes again from the start --------


async def test_a_publication_cut_at_its_batch_budget_resumes_where_it_stopped(
    world: _Batches,
) -> None:
    repo = _repo()
    first = await store_publish.publish(ORG, NS, repo=repo, max_batches=1)
    assert first.done is False and world.ran == [["p1", "p2"]]
    assert repo.cursor()["after"] == "p2" and repo.marker() == {}
    second = await store_publish.publish(ORG, NS, repo=repo)
    assert second.done is True
    assert world.ran == [["p1", "p2"], ["p3", "p4"], ["p5"]], "the source stood still: it went on"
    assert repo.marker() == {"commit": "c1", "top": 100} and repo.cursor() == {}


@pytest.mark.parametrize("moves", ["head", "top"])
async def test_a_cut_publication_whose_source_moved_publishes_again_from_the_start(
    world: _Batches, moves: str
) -> None:
    repo = _repo()
    first = await store_publish.publish(ORG, NS, repo=repo, max_batches=1)
    assert first.done is False and repo.cursor()["commit"] == "c1"
    if moves == "head":
        repo.state["git_head"] = "c2"
    else:
        repo.top = 140
    world.ran.clear()
    second = await store_publish.publish(ORG, NS, repo=repo)
    assert world.ran[0] == ["p1", "p2"], "from the start, not from the cursor's last path"
    assert [p for batch in world.ran for p in batch] == ["p1", "p2", "p3", "p4", "p5"]
    assert second.done is True
    assert repo.marker() == {"commit": repo.state["git_head"], "top": repo.top}


async def test_a_cursor_reset_for_a_moved_source_keeps_the_mark_it_publishes_since(
    world: _Batches,
) -> None:
    repo = _repo()
    repo.state[store_publish.MARK_KEY] = "777"
    await store_publish.publish(ORG, NS, repo=repo, max_batches=1)
    since = repo.cursor()["since"]
    repo.state["git_head"] = "c2"
    await store_publish.publish(ORG, NS, repo=repo, max_batches=1)
    assert repo.cursor()["since"] == since == 777
    assert repo.cursor()["commit"] == "c2" and repo.cursor()["after"] == "p2"


# --- 3. just before the stamp the source is read again -------------------------------------


@pytest.mark.parametrize("moves", ["head", "top"])
async def test_a_source_that_advances_during_the_publication_is_not_stamped(
    world: _Batches, moves: str
) -> None:
    repo = _repo()

    def advance(n: int) -> None:
        if n == 2:  # between the first batch and the stamp
            if moves == "head":
                repo.state["git_head"] = "c2"
            repo.top = 150

    world.during = advance
    out = await store_publish.publish(ORG, NS, repo=repo)
    assert out.done is False
    assert repo.marker() == {}, "a marker would name a pair the batches did not all publish"
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is False
    # the cursor is back at the start, at the commit the source stands at now
    assert repo.cursor()["after"] == "" and repo.cursor()["top"] == 150
    assert repo.cursor()["commit"] == repo.state["git_head"]
    world.during = lambda n: None
    world.ran.clear()
    again = await store_publish.publish(ORG, NS, repo=repo)
    assert again.done is True and world.ran[0] == ["p1", "p2"]
    assert repo.marker() == {"commit": repo.state["git_head"], "top": 150}
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is True


async def test_a_member_that_becomes_unsettled_during_the_publication_is_not_stamped(
    world: _Batches,
) -> None:
    repo = _repo()

    def commit_begins(n: int) -> None:
        if n == 3:
            repo.state[COMMIT_SLICE] = "c2:1"

    world.during = commit_begins
    out = await store_publish.publish(ORG, NS, repo=repo)
    assert out.done is False and out.refused == seed.MID_COMMIT
    assert repo.marker() == {}


async def test_a_publication_of_a_source_that_stood_still_stamps_what_it_began_at(
    world: _Batches,
) -> None:
    repo = _repo()
    out = await store_publish.publish(ORG, NS, repo=repo)
    assert out.done is True and out.refused == ""
    assert repo.marker() == {"commit": "c1", "top": 100} and repo.cursor() == {}
    assert repo.state[store_publish.MARK_KEY] != ""


# --- 4. the decision reads are sequentially consistent --------------------------------------


class _Watched(_Repo):
    """Records, for each read the contract decides on, whether it ran under
    `sequential_reads()`: a replica behind the ingest's last write answers the others with
    the pair the cursor already holds."""

    def __init__(self, paths: list[str]) -> None:
        super().__init__(paths)
        self.reads: list[tuple[str, bool]] = []

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        self.reads.append(("all_state", sequential_reads_active()))
        return await super().all_state(org, ns)

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads.append((key, sequential_reads_active()))
        return await super().get_state(org, ns, key)

    async def own_top_version(self, org: str, ns: str, tables: list[str]) -> int:
        self.reads.append(("own_top_version", sequential_reads_active()))
        return await super().own_top_version(org, ns, tables)


_DECIDING = {"all_state", "git_head", "own_top_version", store_publish.MARKER_KEY}


async def test_the_reads_that_decide_the_stamp_are_sequentially_consistent(
    world: _Batches,
) -> None:
    repo = _Watched([f"p{i}" for i in range(1, 6)])
    assert (await store_publish.publish(ORG, NS, repo=repo)).done is True
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is True
    decided = [(key, ok) for key, ok in repo.reads if key in _DECIDING]
    assert {key for key, _ in decided} == _DECIDING, "every deciding read was made"
    assert all(ok for _, ok in decided), f"a deciding read ran on any replica: {decided}"


# --- 5. no stamp after an erasure ------------------------------------------------------------


async def test_a_member_erased_after_its_last_batch_is_not_stamped(world: _Batches) -> None:
    """The batches check the erasure under the store's lease; the state rows that stamp the
    marker are written after the last one, so the check is made again before them: an
    erased namespace gets no mark, marker or cursor back."""
    repo = _repo()

    def erasure_recorded(n: int) -> None:
        if n == 3:  # during the last batch: the erasure is recorded, the batch had begun
            world.erased = True

    world.during = erasure_recorded
    with pytest.raises(store_publish.ErasedError):
        await store_publish.publish(ORG, NS, repo=repo)
    assert repo.marker() == {}
    assert store_publish.MARK_KEY not in repo.state, "no mark stamped for an erased namespace"


async def test_an_ineligible_publish_is_not_done_and_refuses(
    world: _Batches, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_eligible(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(content_store, "member_eligible", not_eligible)
    repo = _repo()
    out = await store_publish.publish(ORG, NS, repo=repo)
    assert out.done is False
    assert out.refused == "not eligible to share"
    assert world.ran == []


async def test_a_full_publish_resets_a_stale_cursor_since(world: _Batches) -> None:
    repo = _repo()
    repo.state[store_publish.CURSOR_KEY] = json.dumps(
        {"after": "p1", "since": 50, "cut": 1, "top": 0, "commit": "old"}
    )
    out = await store_publish.publish(ORG, NS, repo=repo, full=True, max_batches=1)
    assert out.done is False and repo.cursor()["since"] == 0
