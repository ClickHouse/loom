"""A code link's mark time and changed callees on the real table: a row written, read back
and written again holds the same four columns, the times of the tuple array in UTC."""

from __future__ import annotations

import os
import uuid
from datetime import datetime

import pytest

from server.memory.store import code_links as store
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

COLUMNS = ("changed_at", "deps_changed", "deps_more", "deps_checked_commit")
MARKED, CHECKED = datetime(2026, 5, 6, 7, 8, 9), datetime(2026, 5, 7)


async def test_a_link_row_read_and_written_again_keeps_the_columns() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    org, memory_id = unique_org("link-columns"), str(uuid.uuid4())
    callees: list[store.ChangedCallee] = [
        {"path": "src/a.py", "name": "a::load", "commit": "c" * 40, "at": MARKED},
        {"path": "src/b.py", "name": "b::save", "commit": "d" * 40, "at": CHECKED},
    ]
    first = store.link_row(
        org=org,
        code_namespace="code-a",
        path="src/main.py",
        qualified_name="main::run",
        namespace="team",
        memory_id=memory_id,
        state="changed",
        changed_since="c" * 40,
        checked_at=CHECKED,
        changed_at=MARKED,
        deps_changed=callees,
        deps_more=3,
        deps_checked_commit="e" * 40,
    )
    written = {c: first[c] for c in COLUMNS}  # type: ignore[literal-required]
    async with stores() as ch:
        await store.insert([first], ch=ch)
        (read,) = await store.for_memories(org, [memory_id], ch=ch)
        assert {c: read[c] for c in COLUMNS} == written  # type: ignore[literal-required]
        await store.insert([store.link_row(read, follows=read["version"])], ch=ch)
        (again,) = await store.for_memories(org, [memory_id], ch=ch)
        assert again["version"] == read["version"] + 1
        assert {c: again[c] for c in COLUMNS} == written  # type: ignore[literal-required]
        await store.insert(store.tombstones([again]), ch=ch)
        assert await store.for_memories(org, [memory_id], ch=ch) == []
