"""A multi-branch repository's store keeps the rows its members name and nothing else.

The store holds four chunks of one file: `shared` (named by members `main` and `dev`),
`main_only`, `dev_only`, and `orphan`, which no member names (a superseded chunk). The
sweep marks, then reclaims on its next pass only what is unnamed, unpinned and at or
below the mark; the erasure of a member releases what it alone named and recounts the
store's statistics as a fresh build of what is left (server/code/app/index/store_sweep.py).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio

from server.code.app.index import store_sweep
from server.code.app.index.store_control.keeper import membership, registry
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store, version_now
from server.code.store.index.store_reclaim import Mark
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.settings import settings
from tests.integration._resources import unique_org
from tests.integration._store_registry import seed_registry, sync_seed

pytestmark = pytest.mark.asyncio

STORE = "crs-" + "d" * 24
MAIN, DEV = "gadgets-main", "gadgets-dev"
MODEL = "m"
PATH, OTHER = "a.py", "b.py"

TEXT = {
    "shared": "def shared():\n    return 41\n",
    "main_only": "def main_only():\n    return 'needle main'\n",
    "dev_only": "def dev_only():\n    return 'needle dev only'\n",
    "orphan": "def orphan():\n    return 'gone'\n",
}
HELD = {MAIN: ("shared", "main_only"), DEV: ("shared", "dev_only")}
# An old version: written before any mark the tests take.
OLD = 1_000


def _lexemes(text: str) -> str:
    return " ".join(
        text.replace("(", " ").replace(")", " ").replace(":", " ").replace("'", " ").split()
    )


def _chunk(org: str, scope: str, chunk_id: uuid.UUID, path: str, version: int) -> list[Any]:
    text = TEXT[scope]
    return [
        org,
        STORE,
        MODEL,
        path,
        chunk_id,
        "function",
        scope,
        1,
        2,
        text,
        hashlib.sha256(text.encode()).hexdigest(),
        _lexemes(text),
        [0.0] * settings.embedding_dim,
        settings.embedding_dim,
        version,
    ]


CHUNK_COLUMNS = [
    "org",
    "namespace",
    "embedding_model",
    "path",
    "chunk_id",
    "kind",
    "scope",
    "start_line",
    "end_line",
    "content",
    "content_hash",
    "lexemes",
    "embedding",
    "embedding_dim",
    "version",
]
PREFIX_COLUMNS = ["org", "namespace", "embedding_model", "path", "chunk_id", "version"]


class World:
    def __init__(self, ch_client: Any, org: str) -> None:
        self.ch = ch_client
        self.org = org
        self.ids = {s: uuid.uuid4() for s in TEXT}
        self.repo = CodeRepo()

    def chunk(self, scope: str, *, path: str = PATH, version: int = OLD) -> None:
        cid = self.ids[scope]
        self.ch.insert(
            "loom.code_chunks",
            [_chunk(self.org, scope, cid, path, version)],
            column_names=CHUNK_COLUMNS,
        )
        self.ch.insert(
            "loom.code_chunks_prefix",
            [[self.org, STORE, MODEL, path, cid, version]],
            column_names=PREFIX_COLUMNS,
        )

    def members(self, ns: str, scopes: tuple[str, ...]) -> None:
        self.ch.insert(
            "loom.code_chunk_members",
            [[self.org, ns, STORE, PATH, self.ids[s], 1] for s in scopes],
            column_names=["org", "namespace", "store", "path", "chunk_id", "version"],
        )

    def drop_member_rows(self, ns: str) -> None:
        """What `code_index.purge` does to an erased member's rows."""
        self.ch.command(
            "ALTER TABLE loom.code_chunk_members DELETE WHERE org = {o:String} AND namespace = {n:String}"
            " SETTINGS mutations_sync = 1",
            parameters={"o": self.org, "n": ns},
        )

    def registry(self, *, trunk: str = MAIN, rho_evict: float = 0.0) -> None:
        head = {
            "org": self.org,
            "namespace": STORE,
            "row_kind": "repository",
            "store": "",
            "repository": "",
            "trunk_namespace": trunk,
            "rho_evict": rho_evict,
            "active": True,
        }
        member = {"org": self.org, "row_kind": "member", "store": STORE, "repository": STORE}
        sync_seed(
            self.ch,
            [head, *({**member, "namespace": ns, "active": True} for ns in (MAIN, DEV))],
        )

    def scopes(self, table: str = "loom.code_chunks") -> set[str]:
        rows = self.ch.query(
            f"SELECT chunk_id FROM {table} FINAL WHERE org = {{o:String}} AND namespace = {{s:String}}",
            parameters={"o": self.org, "s": STORE},
        ).result_rows
        by_id = {v: k for k, v in self.ids.items()}
        return {by_id[r[0]] for r in rows}

    def count(self, sql: str) -> int:
        return int(self.ch.query(sql, parameters={"o": self.org, "s": STORE}).result_rows[0][0])


@pytest_asyncio.fixture(autouse=True)
async def _connected() -> None:
    await get_client().connect()


@pytest.fixture
def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    org = unique_org("store-reclaim")
    w = World(ch_client, org)
    for scope in ("shared", "main_only", "dev_only", "orphan"):
        w.chunk(scope)
    for ns, held in HELD.items():
        w.members(ns, held)
    w.registry()
    eligible = {MAIN: True, DEV: True}

    async def member_eligible(org: str, ns: str) -> bool:
        return eligible.get(ns, False)

    monkeypatch.setattr(content_store, "member_eligible", member_eligible)
    # Both are live entries: only a member no entry names reads as retired (not ineligible).
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda org, ns: object() if ns in (MAIN, DEV) else None
    )
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 3600)
    w.eligible = eligible  # type: ignore[attr-defined]
    try:
        yield w
    finally:
        stores.set_store_rows([])
        for table in (
            "loom.code_chunks",
            "loom.code_chunks_prefix",
            "loom.code_chunk_members",
            "loom.code_store_intents",
            "loom.code_store_term_df",
            "loom.code_index_state",
            "loom.code_stores",
            "loom.code_term_freq",
            "loom.code_doc_stats",
        ):
            ch_client.command(
                f"DELETE FROM {table} WHERE org = {{o:String}}", parameters={"o": org}
            )


async def _sweep(w: World) -> store_sweep.StoreSweep:
    rows = await registry.registry_rows(w.repo)
    head = next(r for r in rows if r["namespace"] == STORE and r["org"] == w.org)
    return await store_sweep.sweep_store(w.org, head, rows, repo=w.repo)


def _fresh_stats(scopes: list[str]) -> tuple[dict[str, int], int, float]:
    """df, N and avgdl as a fresh build of these chunks counts them."""
    df: dict[str, int] = {}
    lengths = []
    for s in scopes:
        terms = _lexemes(TEXT[s]).split(" ")
        lengths.append(len(terms))
        for t in {t for t in terms if len(t) >= 2}:
            df[t] = df.get(t, 0) + 1
    return df, len(scopes), sum(lengths) / len(lengths)


async def test_the_sweep_reclaims_on_its_next_pass_only_unnamed_rows_at_or_below_its_mark(
    world: World,
) -> None:
    first = await _sweep(world)
    assert first.reclaimed == {}  # the first pass only marks
    assert world.scopes() == {"shared", "main_only", "dev_only", "orphan"}
    # A chunk written after the mark, that no member names yet, is above it.
    world.ids["late"] = uuid.uuid4()
    TEXT.setdefault("late", "def late():\n    return 7\n")
    world.chunk("late", version=version_now())
    second = await _sweep(world)
    assert second.reclaimed == {"loom.code_chunks": 1, "loom.code_chunks_prefix": 1}
    assert world.scopes() == {"shared", "main_only", "dev_only", "late"}
    assert world.scopes("loom.code_chunks_prefix") == {"shared", "main_only", "dev_only", "late"}


async def test_a_pinned_path_keeps_its_rows_until_the_pin_is_older_than_the_grace(
    world: World,
) -> None:
    world.chunk("orphan", path=OTHER)
    await world.repo.pin_store_paths(world.org, STORE, [OTHER])
    await _sweep(world)
    await _sweep(world)
    assert "orphan" in world.scopes()  # the copy on the pinned path stays
    assert (
        world.count(
            "SELECT count() FROM loom.code_chunks FINAL WHERE org = {o:String} "
            "AND namespace = {s:String} AND path = 'a.py' AND scope = 'orphan'"
        )
        == 0
    )
    # A pass longer than the grace: the pin no longer holds.
    world.ch.insert(
        "loom.code_store_intents",
        [[world.org, STORE, OTHER, naive_utc_now() - timedelta(hours=3)]],
        column_names=["org", "store", "path", "at"],
    )
    world.ch.command(
        "DELETE FROM loom.code_store_intents WHERE org = {o:String} AND at > now64(3) - INTERVAL 1 HOUR",
        parameters={"o": world.org},
    )
    await _sweep(world)
    assert "orphan" not in world.scopes()


async def test_a_retried_reclaim_deletes_what_the_failed_one_left_and_nothing_written_since(
    world: World,
) -> None:
    mark = Mark(generation=1, mark_version=version_now(), open=True)
    # The primary delete landed, then the pass failed before the twin's. It is waited
    # out: a lightweight delete issued without the wait can still be in flight when the
    # retry counts, and the row it takes would read as one the retry had to delete.
    world.ch.command(
        "DELETE FROM loom.code_chunks WHERE org = {o:String} AND namespace = {s:String} "
        "AND scope = 'orphan'",
        parameters={"o": world.org, "s": STORE},
        settings={"lightweight_deletes_sync": 2},
    )
    # A fresh write of the orphan's chunk after the mark, before the retry.
    world.chunk("orphan", version=version_now())
    counted = await world.repo.reclaim_store_rows(world.org, STORE, mark.mark_version, 3600)
    assert counted["loom.code_chunks"] == 0
    # The old prefix row is the retry's to delete — unless a merge has already collapsed
    # it into the fresh row at the same key, both tables being ReplacingMergeTree on a
    # key that does not carry `version`, so the newest version wins there. Nothing at or
    # below the mark survives either way, which is asserted below.
    assert counted["loom.code_chunks_prefix"] in (0, 1)
    assert "orphan" in world.scopes()  # the fresh row, above the mark
    assert (
        world.count(
            "SELECT count() FROM loom.code_chunks_prefix WHERE org = {o:String} "
            "AND namespace = {s:String} AND version <= "
            + str(mark.mark_version)
            + " AND chunk_id NOT IN (SELECT chunk_id FROM loom.code_chunk_members "
            "WHERE org = {o:String})"
        )
        == 0
    )


async def test_a_released_member_leaves_its_sibling_fresh_build_statistics(
    world: World,
) -> None:
    await _sweep(world)
    both = await world.repo.store_term_stats(world.org, STORE, ["needle", "dev", "only"])
    assert both is not None and both[0]["needle"] == 2 and both[1] == 3
    # The views fed the store's namespace on every insert.
    assert (
        world.count(
            "SELECT count() FROM loom.code_term_freq WHERE org = {o:String} AND namespace = {s:String}"
        )
        > 0
    )
    world.drop_member_rows(DEV)
    reclaimed = await membership.release_member(world.org, DEV, repo=world.repo)
    assert reclaimed == 4  # dev_only and the orphan, primary and prefix rows
    assert world.scopes() == {"shared", "main_only"}
    df, n, avgdl = _fresh_stats(["shared", "main_only"])
    got = await world.repo.store_term_stats(world.org, STORE, sorted(df) + ["dev", "only"])
    assert got is not None
    assert got[0] == df and got[1] == n and got[2] == pytest.approx(avgdl)
    # No released chunk id is counted under the store's namespace by the views either.
    assert (
        world.count(
            "SELECT count() FROM loom.code_term_freq WHERE org = {o:String} AND namespace = {s:String}"
        )
        == 0
    )
    assert (
        world.count(
            "SELECT count() FROM loom.code_doc_stats WHERE org = {o:String} AND namespace = {s:String}"
        )
        == 0
    )


async def test_a_release_takes_the_rows_written_since_the_sweeps_last_pass(
    world: World,
) -> None:
    """The sweep ends a pass with its mark open at that moment: a member indexed after it
    and erased before the next pass still has every row only it named taken by the release,
    and a leftover row is seen by its check (it ends the step, not the next hour's sweep)."""
    await _sweep(world)  # leaves its mark open
    world.ids["late"] = uuid.uuid4()
    TEXT.setdefault("late", "def late():\n    return 7\n")
    world.chunk("late", version=version_now())  # written after the mark, named by nobody
    world.drop_member_rows(DEV)
    await membership.release_member(world.org, DEV, repo=world.repo)
    assert world.scopes() == {"shared", "main_only"}
    assert world.scopes("loom.code_chunks_prefix") == {"shared", "main_only"}


async def test_a_member_that_stops_qualifying_is_left_out_of_the_statistics(
    world: World,
) -> None:
    await _sweep(world)
    world.eligible[DEV] = False  # type: ignore[attr-defined]
    done = await _sweep(world)
    assert done.ineligible == [DEV]
    assert done.stats_n == 2
    got = await world.repo.store_term_stats(world.org, STORE, ["needle", "dev"])
    assert got is not None and got[0] == {"needle": 1} and got[1] == 2


async def test_rho_above_the_eviction_mark_names_the_member_to_move(
    ch_client: Any, world: World
) -> None:
    world.registry(rho_evict=1.1)  # 4 store chunks ÷ 2 held: 2.0
    done = await _sweep(world)
    assert done.rho == pytest.approx(2.0)
    assert done.evict == DEV  # both share one chunk; the first by name
    world.registry(rho_evict=2.5)
    assert (await _sweep(world)).evict == ""


async def test_a_pin_younger_than_the_grace_is_live_and_does_not_fail_the_release(
    world: World,
) -> None:
    """The leftover check is the delete's own post-condition: a row on a path a younger
    intent pins is live by the store's rule (an adopter may name it at any moment), so it
    is the sweep's to reclaim once the intent ages out, never the release's to fail on."""
    before = version_now()
    grace = store_sweep._grace_s()
    world.drop_member_rows(DEV)
    assert await world.repo.store_rows_unnamed_before(world.org, STORE, before, grace) == 2
    await world.repo.pin_store_paths(world.org, STORE, [PATH])
    # Nothing raised: the release reclaims what is unpinned and leaves the pin standing.
    assert await membership.release_member(world.org, DEV, repo=world.repo) == 0
    assert await world.repo.store_rows_unnamed_before(world.org, STORE, before, grace) == 0
    assert world.scopes() == {"shared", "main_only", "dev_only", "orphan"}
    # The pin ages past the grace; the rows it kept are the release's to take now.
    world.ch.command(
        "DELETE FROM loom.code_store_intents WHERE org = {o:String}", parameters={"o": world.org}
    )
    assert await world.repo.store_rows_unnamed_before(world.org, STORE, before, grace) == 2
    assert await membership.release_member(world.org, DEV, repo=world.repo) == 4
    assert world.scopes() == {"shared", "main_only"}


async def test_the_last_member_released_takes_every_store_row_and_tombstones_it(
    world: World,
) -> None:
    """A row goes when no member names it: the last member leaving takes every row of the
    store, young or old, so a name added again starts clean. What the store wrote under
    its own name leaves with its state, and `forget` tombstones the repository row naming
    no trunk."""
    await _sweep(world)
    world.drop_member_rows(DEV)
    # A member that is not the last takes what only it named: dev_only, primary and prefix.
    assert await membership.release_member(world.org, DEV, repo=world.repo) == 4
    assert await membership.forget_member(world.org, DEV, repo=world.repo) >= 1
    world.drop_member_rows(MAIN)
    # A row written after the last mark, on a path an intent pins: nothing names it.
    world.chunk("orphan", path=OTHER, version=version_now())
    await world.repo.pin_store_paths(world.org, STORE, [OTHER])
    assert await membership.release_member(world.org, MAIN, repo=world.repo) == 6, (
        "the last member takes every row: shared and main_only and the fresh orphan, "
        "each in the primary and prefix tables"
    )
    assert await membership.forget_member(world.org, MAIN, repo=world.repo) >= 1
    # Nothing of the repository's content is left in any chunk table, or its member rows.
    assert world.scopes() == set()
    for table in ("loom.code_chunks", "loom.code_chunks_prefix"):
        assert (
            world.count(
                f"SELECT count() FROM {table} WHERE org = {{o:String}} AND namespace = {{s:String}}"
            )
            == 0
        )
    assert world.count("SELECT count() FROM loom.code_chunk_members WHERE org = {o:String}") == 0
    for table in ("loom.code_store_term_df", "loom.code_index_state"):
        assert (
            world.count(
                f"SELECT count() FROM {table} WHERE org = {{o:String}} AND namespace = {{s:String}}"
            )
            == 0
        )
    assert world.count("SELECT count() FROM loom.code_store_intents WHERE org = {o:String}") == 0
    rows = await registry.registry_rows(world.repo)
    mine = [r for r in rows if r["org"] == world.org]
    assert mine and not any(r["active"] for r in mine)
    head = next(r for r in mine if r["namespace"] == STORE)
    assert head["trunk_namespace"] == "", "a tombstoned store names no trunk: that name is gone"
    # Forgetting again writes nothing; releasing again reclaims nothing.
    assert await membership.forget_member(world.org, MAIN, repo=world.repo) == 0
    assert await membership.release_member(world.org, MAIN, repo=world.repo) == 0


async def test_a_pinned_trunk_erased_hands_its_role_to_the_member_naming_the_most_chunks(
    world: World,
) -> None:
    """The trunk a conversion makes is pinned and names no store (`store` is empty), so the
    heir is chosen by the chunks each candidate names, counted against the
    repository's store."""
    big, small = "gadgets-zzz", "gadgets-aaa"
    world.members(big, ("shared", "main_only", "dev_only"))
    world.members(small, ("orphan",))
    member = {"org": world.org, "row_kind": "member", "repository": STORE, "active": True}
    await seed_registry(
        world.repo,
        [
            {**member, "namespace": MAIN, "store": "", "pinned": 1},
            {**member, "namespace": big, "store": STORE, "pinned": 0},
            {**member, "namespace": small, "store": STORE, "pinned": 0},
        ],
    )
    rows = await registry.registry_rows(world.repo)
    stores.set_store_rows([r for r in rows if r["org"] == world.org])
    assert await membership.succeed_trunk(world.org, MAIN, repo=world.repo) == 1
    rows = await registry.registry_rows(world.repo)
    head = next(r for r in rows if r["org"] == world.org and r["namespace"] == STORE)
    assert head["trunk_namespace"] == big


async def test_the_trunk_erased_hands_its_role_to_the_member_naming_the_most_chunks(
    world: World,
) -> None:
    world.members(DEV, ("orphan",))  # dev now names three chunks, main two
    rows = await registry.registry_rows(world.repo)
    stores.set_store_rows([r for r in rows if r["org"] == world.org])
    assert await membership.succeed_trunk(world.org, MAIN, repo=world.repo) == 1
    rows = await registry.registry_rows(world.repo)
    head = next(r for r in rows if r["org"] == world.org and r["namespace"] == STORE)
    assert head["trunk_namespace"] == DEV
    stores.set_store_rows([r for r in rows if r["org"] == world.org])
    assert stores.recorded_trunk(world.org, MAIN) == DEV
    # A member that is not the trunk hands nothing on.
    assert await membership.succeed_trunk(world.org, MAIN, repo=world.repo) == 0


def _moved_out_registry(w: World) -> None:
    """Both members moved to content of their own: no store they read, their member rows
    dropped by the move, and the store still holding the rows it was copied from."""
    head = {
        "org": w.org,
        "namespace": STORE,
        "row_kind": "repository",
        "store": "",
        "repository": "",
        "trunk_namespace": MAIN,
        "active": True,
    }
    member = {"org": w.org, "row_kind": "member", "store": "", "repository": STORE, "active": True}
    sync_seed(w.ch, [head, *({**member, "namespace": ns} for ns in (MAIN, DEV))])
    for ns in (MAIN, DEV):
        w.drop_member_rows(ns)


async def test_the_last_member_moved_to_own_rows_takes_the_store_with_it(world: World) -> None:
    """A member that moved out of its store is erased: `release` finds no store it names,
    and the repository row is retired only after every chunk the move copied from has left
    the store."""
    _moved_out_registry(world)
    await world.repo.pin_store_paths(world.org, STORE, [PATH])  # young: no reclaim takes it
    for ns in (MAIN, DEV):
        assert await membership.release_member(world.org, ns, repo=world.repo) == 0
        assert await membership.forget_member(world.org, ns, repo=world.repo) >= 1
    assert world.scopes() == set()
    assert world.scopes("loom.code_chunks_prefix") == set()
    assert world.count("SELECT count() FROM loom.code_chunk_members WHERE org = {o:String}") == 0
    assert world.count("SELECT count() FROM loom.code_store_intents WHERE org = {o:String}") == 0
    rows = await registry.registry_rows(world.repo)
    head = next(r for r in rows if r["org"] == world.org and r["namespace"] == STORE)
    assert head["active"] is False and head["trunk_namespace"] == ""


async def test_two_removals_whose_releases_overlapped_leave_no_chunk_in_the_retired_store(
    world: World,
) -> None:
    """Each release saw the other member as active, so both reclaims were bounded by the
    young intent and left its rows; the later forget is the one that finds no member
    left, and it takes what remains before it retires the repository."""
    await world.repo.pin_store_paths(world.org, STORE, [PATH])
    for ns in (MAIN, DEV):
        world.drop_member_rows(ns)  # `code_index.purge` of both
    for ns in (MAIN, DEV):
        await membership.release_member(world.org, ns, repo=world.repo)
    assert world.scopes(), "the intent kept the rows of both bounded reclaims"
    for ns in (MAIN, DEV):
        await membership.forget_member(world.org, ns, repo=world.repo)
    assert world.scopes() == set()
    assert world.scopes("loom.code_chunks_prefix") == set()
    rows = await registry.registry_rows(world.repo)
    assert not any(r["active"] for r in rows if r["org"] == world.org)
