"""A child record edited without moving its parent's revision is picked up on an open item
by the revalidation pass (`server/knowledge/app/revalidation.py`): the test kind's
revalidator re-reads only the copies whose item is open (`source_change_state`), and
writes a changed child record through its kind's write path, with the native write's call
shape `(src, turn, doc)`; a closed item is never handed, and an unchanged one is counted
checked and written nowhere.

Run over the fake page reader, write stub and test-kind revalidator of
`tests/unit/test_revalidation_core.py`.

A defect these fail on: a closed item re-read, a changed child record left unwritten or
written with another call shape or turn, an unchanged one written again, or a child edit
counted as a removal."""

from __future__ import annotations

from datetime import timedelta

from server.knowledge.app.revalidation import RevalidationCopy
from tests.unit.test_revalidation_core import (
    NOW,
    _entry,
    _handed,
    _phase,
    _registered,
    _source,
    _uri,
    _World,
)
from tests.unit.test_revalidation_core import world as world  # the fixture


def _open(copy: RevalidationCopy) -> bool:
    return copy.metadata.get("source_change_state") == "open"


async def test_an_open_items_changed_child_record_is_written_and_a_closed_item_is_not_read(
    world: _World,
) -> None:
    # Items 0 and 2 are open, item 1 closed; every parent revision is r1 and stays r1.
    for i, state in enumerate(("open", "closed", "open")):
        world.pages.add(i, written=NOW - timedelta(days=30), source_change_state=state)
    rv = _registered(world, admits=_open, outcomes={"item-2": "changed"})
    src = _source()
    turn, state = await _phase(src=src)
    assert _handed(rv) == [_uri(0), _uri(2)]
    assert all(c.revision == "r1" for c in rv.handed[0])
    # The changed child record, through the kind's write path and nothing else.
    [(called_src, called_turn, doc)] = world.write.calls
    assert called_src is src and called_turn is turn
    assert doc == {"id": "item-2", "uri": _uri(2)}
    last = _entry(state)["last"]
    assert last == {
        "pass": "complete",
        "checked": 2,
        "changed": 1,
        "skipped": 0,
        "gone": 0,
        "moved": 0,
        "retired": 0,
        "relocated": 0,
        "held": 0,
    }
    assert world.retired == [] and turn.removed == 0
    assert world.counter.added == {"checked": 2, "changed": 1}
