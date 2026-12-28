"""A content slice's IVF lists (server/knowledge/domain/vector_lists.py): list ids carry
their generation, only the newest complete generation is read, each vector joins its
nearest centre's list and never a zero centre's unless every centre is zero, a batch codes
again exactly the versions it restores, narrows or widens, and the close of one that did
not land codes again those it moved while they stay live."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
import pytest

from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import vector_lists as vl
from server.knowledge.domain.content_batch import StoredHead

AT = datetime(2026, 1, 1)
WIDE, NARROW = b"\x01" * 16, b"\x02" * 16
DOC = b"\x0a" * 16


def test_a_list_id_carries_its_generation_in_its_top_eight_bits() -> None:
    assert vl.list_id(0, 0) == vl.UNTRAINED_LIST == 0
    found = vl.list_id(3, 41)
    assert found == 3 << 24 | 41 and vl.generation_of(found) == 3
    assert vl.generation_of(vl.list_id(255, vl.LISTS_PER_GENERATION - 1)) == 255
    # Two generations' lists never meet.
    assert vl.list_id(1, vl.LISTS_PER_GENERATION - 1) < vl.list_id(2, 0)
    for bad in ((256, 0), (0, vl.LISTS_PER_GENERATION), (-1, 0)):
        with pytest.raises(ValueError):
            vl.list_id(*bad)


def _gen(generation: int, *, complete: bool = True, model: str = "m") -> vl.Generation:
    return vl.Generation(model, generation, complete, AT)


def test_the_newest_complete_generation_is_read_and_an_incomplete_one_never() -> None:
    assert vl.newest_complete([], "m") is None
    # A training's generation before its complete row: the slice still reads the old one.
    training = [_gen(4), _gen(5, complete=False)]
    assert vl.newest_complete(training, "m") == _gen(4)
    assert vl.newest_complete([_gen(4), _gen(5)], "m") == _gen(5)
    assert vl.newest_complete([_gen(5, complete=False)], "m") is None
    # Each model's space has its own.
    assert vl.newest_complete([_gen(4), _gen(9, model="n")], "n") == _gen(9, model="n")
    # Numbers wrap: 0 follows 255.
    assert vl.newest_complete([_gen(255), _gen(0)], "m") == _gen(0)
    assert vl.newer(0, 255) and not vl.newer(255, 0) and not vl.newer(3, 3)


def _centres(generation: int, rows: list[tuple[int, list[int], float]]) -> vl.Centres:
    return vl.centres_of(generation, [(vl.list_id(generation, i), v, s) for i, v, s in rows])


def test_each_vector_joins_its_nearest_centres_list_and_never_a_zero_centres() -> None:
    centres = _centres(2, [(0, [100, 0, 0], 0.01), (1, [0, 100, 0], 0.01), (2, [0, 0, 0], 0.0)])
    values = np.array([[90, 10, 0], [5, 120, 0], [-50, -60, 0]], dtype=np.int8)
    # The third vector scores below 0 on both centres, and the zero centre still takes none.
    assert vl.assign(centres, values) == [vl.list_id(2, 0), vl.list_id(2, 1), vl.list_id(2, 0)]
    # A slice with no complete generation has one list.
    assert vl.assign(None, values) == [vl.UNTRAINED_LIST] * 3


def test_a_generation_of_zero_centres_alone_gives_every_vector_its_lowest_list() -> None:
    """Every list emptied by a recompute: the writer and a re-list agree on one list of
    the generation, whatever order its centres were read in."""
    zero = _centres(3, [(4, [0, 0], 0.0), (1, [0, 0], 0.0), (9, [0, 0], 0.0)])
    values = np.array([[5, -5], [-90, 40], [0, 0]], dtype=np.int8)
    assert vl.assign(zero, values) == [vl.list_id(3, 1)] * 3
    # One filled centre takes every vector, as the nearest of one.
    one = _centres(3, [(4, [0, 0], 0.0), (9, [10, 0], 0.01)])
    assert vl.assign(one, values) == [vl.list_id(3, 9)] * 3


def test_a_centres_scale_weighs_its_score() -> None:
    # Equal int8 values, but the second centre's scale makes it the longer vector.
    centres = _centres(1, [(0, [50, 50], 0.01), (1, [50, 40], 0.05)])
    assert vl.assign(centres, np.array([[60, 30]], dtype=np.int8)) == [vl.list_id(1, 1)]


def test_assignment_is_the_nearest_by_dot_product_on_random_vectors() -> None:
    rng = np.random.default_rng(5)
    raw = rng.standard_normal((40, 64)).astype(np.float32)
    rows = [
        (i, list(np.clip(np.rint(c / np.abs(c).max() * 127), -127, 127)), 0.01)
        for i, c in enumerate(raw)
    ]
    centres = _centres(7, rows)
    values = rng.integers(-127, 128, (200, 64)).astype(np.int8)
    expected = [
        int(centres.lists[i]) for i in (values.astype(np.float32) @ centres.vectors.T).argmax(1)
    ]
    assert vl.assign(centres, values) == expected


def test_a_centre_of_another_generations_list_is_refused() -> None:
    with pytest.raises(ValueError, match="another's list"):
        vl.centres_of(1, [(vl.list_id(2, 0), [1, 2], 0.1)])


def _stored(version: int, at: int, state: str = "live", group: bytes = WIDE) -> StoredHead:
    return cb.stored_head(
        {
            "doc_key": DOC,
            "content_version": version,
            "head_version": at,
            "state": state,
            "revision": 1,
            "content_sha256": "",
            "erased_hashes": [],
            "tags": [],
            "access_group": group,
        }
    )


def _written(version: int, state: str = "live", group: bytes = WIDE) -> dict[str, Any]:
    return {"doc_key": DOC, "content_version": version, "state": state, "access_group": group}


def test_a_batch_codes_again_what_it_restores_narrows_or_widens_and_nothing_else() -> None:
    live = [_stored(10, 1)]
    # A narrowing and a widening: a live head of the same version under another group.
    assert vl.recoded([_written(10, group=NARROW)], live) == {(DOC, 10)}
    assert vl.recoded([_written(10)], [_stored(10, 1, group=NARROW)]) == {(DOC, 10)}
    # A restore: live again after `deleted`.
    assert vl.recoded([_written(10)], [_stored(10, 1, "deleted")]) == {(DOC, 10)}
    # A label, `hidden_visible` or metadata change keeps the state and the group.
    assert vl.recoded([_written(10)], live) == set()
    # A new version has no head before its batch, and its vectors come with it.
    assert vl.recoded([_written(20), _written(10, "superseded")], live) == set()
    # A deletion or a group move of a version that stays deleted codes nothing.
    assert vl.recoded([_written(10, "deleted")], live) == set()
    assert vl.recoded([_written(10, "deleted", NARROW)], [_stored(10, 1, "deleted")]) == set()
    # The newest head decides, and a `withdrawn` one closes a batch that never landed.
    history = [_stored(10, 1, "deleted"), _stored(10, 3), _stored(10, 4, "withdrawn")]
    assert vl.recoded([_written(10)], history) == set()


def test_a_versions_group_is_the_batchs_head_else_its_newest_stored_one() -> None:
    before = [_stored(10, 1), _stored(10, 2, group=NARROW), _stored(11, 1)]
    assert vl.groups_before(before) == {(DOC, 10): NARROW, (DOC, 11): WIDE}
    assert vl.group_of([], before) == vl.groups_before(before)
    assert vl.group_of([_written(11, group=NARROW)], before)[(DOC, 11)] == NARROW
    # A `withdrawn` head names no group.
    assert vl.groups_before([*before, _stored(11, 3, "withdrawn", NARROW)])[(DOC, 11)] == WIDE


def test_a_batch_that_did_not_land_miscoded_the_live_versions_it_moved() -> None:
    """Its heads did not land: what it coded again stays under its head's group only for a
    version whose newest head is live under another group."""
    live = [_stored(10, 1)]
    # A narrowing and a widening of a live version.
    assert vl.miscoded([_written(10, group=NARROW)], live) == {(DOC, 10)}
    assert vl.miscoded([_written(10)], [_stored(10, 1, group=NARROW)]) == {(DOC, 10)}
    # A restore of a version that stays deleted: no head check passes it.
    assert vl.miscoded([_written(10)], [_stored(10, 1, "deleted")]) == set()
    # A head that keeps the group coded nothing, and a new version has no head.
    assert vl.miscoded([_written(10), _written(20)], live) == set()
    # It reads the heads once, so a generator of them answers as a list does.
    assert vl.miscoded([_written(10, group=NARROW)], iter(live)) == {(DOC, 10)}
