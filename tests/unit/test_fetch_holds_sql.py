"""What `fetch_holds` answers on clickhouse-local: the hold of the newest version at each
identity, which decides whether search boosts a row and whether the boost decays."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core import label_scope
from server.memory.store.reads import Hold, HoldKey, fetch_holds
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
    return "a", "-", session_id, key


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
