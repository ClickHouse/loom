"""A mirror search's semantic leg over the reader's access sets
(`server/knowledge/app/source_search.py`, `_ranged`): the key ranges of the coded copy it
reads codes first, in rounds up to the candidate ceiling, each row hydrated at its key and
checked; and the whole mirror with the per-row check where the ranges cannot serve.

A defect these fail on: a ranged read that serves a row the check refuses, or one whose
chunk is no longer live; a ranged read for another leg, under a filter, for the copies
written since a time, for a request of the exact scan or a page past the ceiling, or
under the Postgres authority; a leg that keeps the ranges while one of its mirrors falls
back, whose two reads would keep no one distance order, or whose ranges outgrow the form
field that carries them; an unreadable set list, or a round whose candidate or revision
read fails, that fails the leg, or a failed round that skips the rows it did not check;
and a read that stops at the ceiling short of the pool without reading the rest of the
mirror, or that reads a row twice, a row mid-move that two ranges hold among them.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params
from server.core.vectors.index import access_sets
from server.knowledge.app import source_search as app
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.settings import settings

MIRROR = "acl-" + "1" * 24
SID = "11111111-1111-4111-8111-111111111111"
RANGES = access_sets.SetRanges((0, 7), fallback=False)


def _copy(i: int, *, uri: str | None = None) -> dict[str, Any]:
    return {
        "namespace": MIRROR,
        "source_uri": (uri or f"gdrive:{i}") + "#" + SID,
        "chunk_idx": 0,
        "doc_version": 1,
        "distance": i / 10000,
    }


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ranges: dict[str, access_sets.SetRanges] | Exception = {MIRROR: RANGES}
        # The copy rows the ranges hold, nearest first; each round reads the first `n`.
        self.copies: list[dict[str, Any]] = []
        self.dead: set[str] = set()  # the addresses whose chunk is no longer live
        self.denied: set[str] = set()  # the addresses the check refuses
        self.rounds: list[int] = []
        self.ranged_with: list[dict[str, Any]] = []
        self.whole: list[dict[str, Any]] | None = None  # the whole-mirror statement's rows
        self.whole_opened = False
        self.checked: list[str] = []  # every address a check saw, in order
        plan = SimpleNamespace(
            org="acme",
            sources={(MIRROR, SID): "docs"},
            discovery_sources={(MIRROR, SID): "docs"},
            stale_sources={},
            reader=None,
            discovery_reader=None,
            discovery_keys=lambda: ["anyone", "owner"],
            discovery_tags=lambda: [],
            failed=False,
            unread=False,
        )
        plan.discoverable = lambda _item: True

        async def check(batch: list[dict[str, Any]], *, chunks: bool, live: bool = True) -> Any:
            self.checked += [r["source_uri"] for r in batch]
            return [
                Admitted("docs", r, {"namespace": MIRROR, "source_uri": r["source_uri"]})
                for r in batch
                if r["source_uri"] not in self.denied
            ]

        plan.check = check
        self.plan = plan
        self.query = HybridSearchQuery("acme", ("docs",), "fake", [1.0], 2, tokens=["token"])

        async def reader_sets(org: str, mirrors: list[str], keys: list[str], **_: Any) -> Any:
            assert (org, mirrors, keys) == ("acme", [MIRROR], ["anyone", "owner"])
            if isinstance(self.ranges, Exception):
                raise self.ranges
            return self.ranges

        async def common_where(q: HybridSearchQuery, *, copy: bool = False) -> Any:
            # The ranges read the copy rows; the whole mirror's statement the chunks.
            assert q.namespaces == (MIRROR,)
            return ["org = {org:String}"], {"org": "acme", "q": [1.0]}

        async def set_candidates(
            where: list[str], params: dict[str, Any], **asked: Any
        ) -> list[dict[str, Any]]:
            self.rounds.append(asked["count"])
            self.ranged_with.append(asked)
            return self.copies[: asked["count"]]

        async def revisions(org: str, model: str, keys: list[Any]) -> dict[Any, int]:
            return {k: 3 for k in keys if k[1] not in self.dead}

        @asynccontextmanager
        async def candidates(_sql: str, _params: dict[str, Any]) -> Any:
            self.whole_opened = True

            async def rows() -> Any:
                for r in self.whole or []:
                    yield {**r, "revision": 3, "lexical": 0.0, "matched": []}

            yield rows()

        monkeypatch.setattr(app.pg, "enabled", lambda: False)
        monkeypatch.setattr(app.access_sets, "reader_sets", reader_sets)
        monkeypatch.setattr(app, "_common_where", common_where)
        monkeypatch.setattr(app.copy_repo, "set_candidates", set_candidates)
        monkeypatch.setattr(app.store, "revisions", revisions)
        monkeypatch.setattr(app.store, "candidates", candidates)

    async def leg(self, leg: str = "semantic", *, limit: int = 2, **query: Any) -> list[str]:
        out = await app.collect_leg(
            self.plan,
            replace(self.query, **query),
            leg,
            limit=limit,  # type: ignore[arg-type]
        )
        return [a.candidate["source_uri"] for a in out]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def test_the_readers_ranges_are_read_codes_first_then_checked(world: _World) -> None:
    world.copies = [_copy(i) for i in range(5)]
    world.denied = {"gdrive:0#" + SID}
    world.dead = {"gdrive:1#" + SID}

    found = await world.leg()

    assert found == ["gdrive:2#" + SID, "gdrive:3#" + SID]
    assert world.rounds == [64]  # one round: it read every row of the ranges
    [asked] = world.ranged_with
    assert asked["ranges"] == [(MIRROR, 0), (MIRROR, 7)]
    assert asked["source_ids"] == [SID]
    assert not world.whole_opened


@pytest.mark.parametrize(
    "ranges",
    [
        pytest.param({MIRROR: access_sets.WHOLE}, id="past the cut"),
        pytest.param(RuntimeError("down"), id="an unread set list"),
    ],
)
async def test_the_whole_mirror_is_read_where_the_ranges_cannot_serve(
    world: _World, ranges: Any
) -> None:
    world.ranges = ranges
    world.whole = [_copy(i) for i in range(3)]

    assert await world.leg() == ["gdrive:0#" + SID, "gdrive:1#" + SID]
    assert world.whole_opened and world.rounds == []


async def test_one_mirror_past_the_cut_reads_every_mirror_of_the_leg_whole(
    world: _World,
) -> None:
    other = "acl-" + "2" * 24
    world.ranges = {MIRROR: RANGES, other: access_sets.WHOLE}
    plan, query = world.plan, world.query
    leg = await app._ranged(plan, query, "semantic", {(MIRROR, SID): "docs"}, limit=2)  # type: ignore[arg-type]
    assert leg is None


async def test_ranges_past_one_form_field_read_the_mirrors_whole(world: _World) -> None:
    """Two mirrors of a leg, each with as many sets as a reader may hold and none past the
    cut: their (mirror, set id) pairs ride the statement's URL and outgrow what one form
    field carries, so the leg reads the mirrors whole."""
    many = access_sets.SetRanges(
        (0, *(2**63 + i for i in range(access_sets.MAX_SET_RANGES))), fallback=False
    )
    world.ranges = {MIRROR: many, "acl-" + "2" * 24: many}
    assert not ch_params.fits(access_sets.range_pairs(world.ranges))
    sources = {(MIRROR, SID): "docs"}
    assert await app._ranged(world.plan, world.query, "semantic", sources, limit=2) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("leg", "pg", "over"),
    [
        pytest.param("lexical", False, {}, id="another leg"),
        pytest.param("semantic", True, {}, id="the Postgres authority"),
        pytest.param("semantic", False, {"include_hidden": True}, id="hidden text asked"),
        pytest.param("semantic", False, {"brute_force": True}, id="the exact scan asked"),
        pytest.param("semantic", False, {"tags": ["plan"]}, id="a tag filter"),
        pytest.param("semantic", False, {"since_seconds": 3600}, id="a time filter"),
    ],
)
async def test_only_a_plain_semantic_leg_reads_the_ranges(
    world: _World, monkeypatch: pytest.MonkeyPatch, leg: str, pg: bool, over: dict[str, Any]
) -> None:
    monkeypatch.setattr(app.pg, "enabled", lambda: pg)
    query = replace(world.query, **over)
    sources = {(MIRROR, SID): "docs"}
    assert await app._ranged(world.plan, query, leg, sources, limit=2) is None  # type: ignore[arg-type]


async def test_a_page_past_the_ceiling_reads_the_whole_mirror(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that needs more candidates than the ceiling is ranked by the exact scan, as
    in every namespace, so no round reads the ranges; one that needs the ceiling reads
    them, at the ceiling."""
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 100)
    plan, query, sources = world.plan, world.query, {(MIRROR, SID): "docs"}
    past = 101 - CANDIDATE_SPARE_KEYS
    assert await app._ranged(plan, query, "semantic", sources, limit=past) is None  # type: ignore[arg-type]
    ranged = await app._ranged(plan, query, "semantic", sources, limit=past - 1)  # type: ignore[arg-type]
    assert ranged is not None and ranged.count == ranged.ceiling == 100


async def test_a_full_round_at_the_ceiling_reads_the_rest_of_the_mirror(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row the ranges hold is refused, and each round fills: the rounds grow to the
    ceiling, then the whole mirror is read without the rows the rounds read."""
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 300)
    world.copies = [_copy(i) for i in range(400)]
    world.denied = {c["source_uri"] for c in world.copies}
    world.whole = [_copy(5), _copy(500, uri="gdrive:fresh")]

    assert await world.leg(limit=1) == ["gdrive:fresh#" + SID]
    assert world.rounds == [64, 256, 300]
    assert world.whole_opened
    assert world.checked.count("gdrive:5#" + SID) == 1  # read once, by the ranges


@pytest.mark.parametrize("down", ["candidates", "revisions"])
async def test_a_failed_round_reads_the_rest_of_the_mirror_whole(
    world: _World, monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    """The second round's candidate read, or the revision read of its new rows, fails:
    the leg checks the rows the first round handed on, a batch the check had not reached
    yet, then reads the whole mirror without them, rather than failing."""
    world.copies = [_copy(i) for i in range(100)]
    world.denied = {c["source_uri"] for c in world.copies}
    world.dead = {"gdrive:0#" + SID}  # the first round hands 63 rows on: a batch not full
    world.whole = [_copy(5), _copy(70), _copy(500, uri="gdrive:fresh")]
    ranged, hydrated = app.copy_repo.set_candidates, app.store.revisions

    async def set_candidates(*args: Any, **asked: Any) -> list[dict[str, Any]]:
        if down == "candidates" and world.rounds:
            raise RuntimeError("down")
        return await ranged(*args, **asked)

    async def revisions(org: str, model: str, keys: list[Any]) -> dict[Any, int]:
        if down == "revisions" and len(world.rounds) > 1:
            raise RuntimeError("down")
        return await hydrated(org, model, keys)

    monkeypatch.setattr(app.copy_repo, "set_candidates", set_candidates)
    monkeypatch.setattr(app.store, "revisions", revisions)

    assert await world.leg(limit=1) == ["gdrive:fresh#" + SID]
    assert world.rounds == ([64] if down == "candidates" else [64, 256])
    assert world.whole_opened
    first = [c["source_uri"] for c in world.copies[1:64]]
    assert world.checked == [*first, "gdrive:70#" + SID, "gdrive:fresh#" + SID]


@pytest.mark.parametrize(
    ("over", "written_after"),
    [
        pytest.param({"tags": ["plan"]}, None, id="a filtered query"),
        pytest.param({}, datetime(2026, 1, 2, 3, 4, 5), id="the copies written since a time"),
    ],
)
async def test_a_filtered_or_dated_read_opens_the_whole_mirror(
    world: _World, over: dict[str, Any], written_after: datetime | None
) -> None:
    world.whole = [_copy(i) for i in range(3)]

    out = await app.collect_leg(
        world.plan,
        replace(world.query, **over),
        "semantic",
        limit=2,
        written_after=written_after,
    )

    assert [a.candidate["source_uri"] for a in out] == ["gdrive:0#" + SID, "gdrive:1#" + SID]
    assert world.whole_opened and world.rounds == []


async def test_a_row_two_ranges_hold_mid_move_is_read_once(world: _World) -> None:
    world.copies = [_copy(0), _copy(0), _copy(1)]

    assert await world.leg() == ["gdrive:0#" + SID, "gdrive:1#" + SID]
    assert world.checked == ["gdrive:0#" + SID, "gdrive:1#" + SID]
