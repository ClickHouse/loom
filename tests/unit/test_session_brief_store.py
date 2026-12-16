"""The workstream reads and the mark write of `server.memory.store.session_briefs`: each
statement filters on its table's sort-key prefix, binds every value, carries a LIMIT and
uses FINAL only for the newest mark. CH-free."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime

import pytest

from server.memory.store import session_briefs as repo
from tests.unit.ch_fake import RecordingCH


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def test_marks_for_and_branch_rows_filter_on_the_sort_key_prefix_and_bind_every_value() -> None:
    at = datetime(2026, 1, 2, 3, 4, 5)
    mark = {"brief_key": "work/x", "state": "closed", "actor": "human:a", "at": at, "version": 7}
    branch = {"brief_key": "work/x", "repo": "r", "branch": "main", "first_at": at, "last_at": at}
    ch = RecordingCH().on("FROM loom.session_brief_marks", [mark])
    ch.on("FROM loom.session_brief_revisions", [branch])
    keys = ["work/x", "~u~work/y"]

    assert asyncio.run(repo.marks_for(ch, "o", "ns", keys)) == {"work/x": mark}
    assert asyncio.run(repo.branch_rows(ch, "o", "ns", keys)) == [branch]

    marks = ch.statements("FROM loom.session_brief_marks")[0]
    history = ch.statements("FROM loom.session_brief_revisions")[0]
    for stmt, lim in ((marks, 2), (history, 128)):
        sql = _flat(stmt.sql)
        where = "WHERE org = {org:String} AND namespace = {ns:String} AND "
        assert where + "brief_key IN {keys:Array(String)}" in sql
        assert sql.endswith("LIMIT {lim:UInt32}")
        assert stmt.params == {"org": "o", "ns": "ns", "keys": keys, "lim": lim}
        # every literal is a fixed one: values travel as parameters
        assert set(re.findall(r"'[^']*'", sql)) <= {"''", "'HEAD'"}
    assert "FROM loom.session_brief_marks FINAL" in _flat(marks.sql)
    assert "FINAL" not in history.sql
    assert "GROUP BY brief_key, repo, branch" in _flat(history.sql)
    # a page of keys is bounded however many branches each holds
    asyncio.run(repo.branch_rows(ch, "o", "ns", [f"work/k{i}" for i in range(80)]))
    assert ch.statements("FROM loom.session_brief_revisions")[-1].params["lim"] == 3200


def test_a_mark_is_written_whole_with_a_version() -> None:
    ch = RecordingCH()
    at = datetime(2026, 1, 2, 3, 4, 5)
    row = {"org": "o", "namespace": "ns", "brief_key": "work/x", "state": "open", "at": at}
    row |= {"actor": "human:a", "agent": "a", "user_id": "-", "session_id": "-"}
    asyncio.run(repo.insert_mark(ch, row))
    [written] = ch.inserted(repo.MARKS)
    assert written == {**row, "version": written["version"]} and written["version"] > 0
    assert list(written) == list(repo.MARK_COLUMNS)
    with pytest.raises(KeyError):  # a mark missing a column is refused, not defaulted
        asyncio.run(repo.insert_mark(ch, {k: v for k, v in row.items() if k != "actor"}))
    assert [c.kind for c in ch.calls] == ["insert"]
