"""What `fetch_holds` answers on clickhouse-local: the hold of the newest version of each
row, by its namespace and identity, which decides whether search boosts a row and whether
the boost decays."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

import pytest

from server.core import label_scope, naming, per_item_scope
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory.store.reads import Hold, HoldKey, fetch_holds, hold_key
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

TEXT, OLDER = "a" * 64, "b" * 64
FREE = Hold(pinned=False, held=False)
HELD = Hold(pinned=False, held=True)

# memory_key: the columns of each of its versions, oldest first, and the hold it reads as
ROWS: dict[str, tuple[list[dict[str, str]], Hold]] = {
    "plain": ([{}], FREE),
    "pinned": ([{"pinned": "1"}], Hold(pinned=True, held=False)),
    "unpinned": ([{"pinned": "1"}, {}], FREE),
    "locked": ([{"lock_mode": "'soft'"}], HELD),
    "locked_until": ([{"lock_mode": "'soft'", "lock_until": "now() + 3600"}], HELD),
    "lapsed": ([{"lock_mode": "'soft'", "lock_until": "now() - 3600"}], FREE),
    "attested": ([{"verified_by": "'user:a'", "verified_sha256": f"'{TEXT}'"}], HELD),
    "restated": ([{"verified_by": "'user:a'", "verified_sha256": f"'{OLDER}'"}], FREE),
    "pinned_and_locked": (
        [{"pinned": "1", "lock_mode": "'hard'"}],
        Hold(pinned=True, held=True),
    ),
}


def _ident(key: str, session_id: str = "-") -> HoldKey:
    return "n", "a", "-", session_id, key


async def _write(
    kept: KeptCH, key: str, version: int, columns: dict[str, str], *, at: tuple[str, str]
) -> None:
    namespace, session_id = at
    row = {
        "org": "'o'",
        "namespace": f"'{namespace}'",
        "agent": "'a'",
        "user_id": "'-'",
        "session_id": f"'{session_id}'",
        "memory_key": f"'{key}'",
        "value": "'v'",
        "content_sha256": f"'{TEXT}'",
        "version": str(version),
        **columns,
    }
    await kept.execute(
        f"INSERT INTO loom.memory ({', '.join(row)}) SELECT {', '.join(row.values())}"
    )


async def test_each_identity_reads_the_hold_of_its_newest_version(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, ddl("memory"))
    for key, (versions, _) in ROWS.items():
        for version, columns in enumerate(versions, start=1):
            await _write(kept, key, version, columns, at=("n", "-"))
    # The key in another session is another identity, and in another namespace another row.
    await _write(kept, "plain", 1, {"pinned": "1"}, at=("n", "s1"))
    await _write(kept, "plain", 9, {"pinned": "1"}, at=("elsewhere", "-"))
    asked = [*(_ident(key) for key in ROWS), _ident("plain", "s1"), _ident("absent")]
    assert await fetch_holds("o", label_scope.every_row("n"), asked, ch=kept) == {
        **{_ident(key): hold for key, (_, hold) in ROWS.items()},
        _ident("plain", "s1"): Hold(pinned=True, held=False),
    }


async def test_a_row_reads_the_hold_of_its_own_namespace_not_its_shadow(tmp_path: Path) -> None:
    """A key under one identity in the namespace and, newer and pinned, in its shadow under
    a label set the reader does not hold: the namespace's row reads its own hold, so a row
    the reader's labels hide never moves the rank of one it is served. The shadow's row,
    under a set the reader holds, reads its own. Fails when the holds are grouped across
    the namespace and its shadow."""
    shadow = naming.shadow_of("n")
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, "k", 1, {}, at=("n", "-"))
    await _write(kept, "k", 2, {"pinned": "1", "label_set_id": "9"}, at=(shadow, "-"))
    await _write(kept, "own", 1, {}, at=("n", "-"))
    await _write(kept, "own", 2, {"lock_mode": "'soft'", "label_set_id": "7"}, at=(shadow, "-"))
    reader = LabelScope(targets=("n",), shadows={shadow: (7,)})
    rows = [
        {"namespace": "n", "agent": "a", "user_id": "-", "session_id": "-", "memory_key": "k"},
        {"namespace": "n", "agent": "a", "user_id": "-", "session_id": "-", "memory_key": "own"},
        {"namespace": shadow, "agent": "a", "user_id": "-", "session_id": "-", "memory_key": "own"},
    ]
    holds = await fetch_holds("o", reader, map(hold_key, rows), ch=kept)
    assert [holds.get(hold_key(r)) for r in rows] == [FREE, FREE, HELD]


@pytest.mark.parametrize("own", ["own_only", "per_item_under_own"])
async def test_a_shadow_read_on_the_readers_own_rows_reads_their_holds(
    tmp_path: Path, own: str
) -> None:
    """A shadow whose one readable set the reader reads on its own rows alone: a set every
    list admits, which the reader holds on its own rows (`own_only`), or a set that carries
    items under a request that serves its own per-item rows (`own`). The fact leg serves
    the reader's row there, so its hold is read there too. Fails when the names are
    rendered for no table, where a set read on the reader's own rows reads as none and the
    row reads no hold."""
    shadow = naming.shadow_of("n")
    kept = KeptCH(tmp_path, ddl("memory"))
    columns = {"pinned": "1", "label_set_id": "7", "actor": "'me'"}
    await _write(kept, "mine", 1, columns, at=(shadow, "-"))
    reader, rows = _own_reader(own, shadow)
    row = {"namespace": shadow, "agent": "a", "user_id": "-", "session_id": "-"}
    asked = hold_key({**row, "memory_key": "mine"})
    with rows:
        assert await fetch_holds("o", reader, [asked], ch=kept) == {
            asked: Hold(pinned=True, held=False)
        }


def _own_reader(own: str, shadow: str) -> tuple[LabelScope, AbstractContextManager[None]]:
    """A reader of `shadow`'s set 7 on its own rows alone, writer `me`, and the block its
    request reads in: its set read on those rows alone (`own_only`), or a set that carries
    items read under `own`."""
    if own == "own_only":
        return (
            LabelScope(targets=("n",), own_only={shadow: frozenset({7})}, own_actor="me"),
            nullcontext(),
        )
    reader = LabelScope(
        targets=("n",), shadows={shadow: (7,)}, per_item={shadow: frozenset({7})}, own_actor="me"
    )
    return reader, per_item_scope.bound(PerItemScope(Items.NONE, Rows.OWN, own_actor="me"))
