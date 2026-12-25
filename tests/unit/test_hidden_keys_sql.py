"""The two reads behind an evidence export's links and chunks, as real SQL on
clickhouse-local over the production `loom.memory`: `hidden_keys` hides a key only when no
live row of it is read, and `withheld_writer_keys` withholds a writer's key when any of that
writer's rows of it is not read. A row stored with '' for no user answers as '-', and the
writer read groups both spellings as one writer. Under a read scope bound to one user, a key
another user also holds under the same label set is still read; under one bound to one
session, a writer's key with a row in another session is withheld while the key is read."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import WriterKey, reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# A removal the caller does not hold: a row of the target that carries it is left out.
_LAPSED = "ops#1:public"
_SHADOW = shadow_of("team")
_AT = datetime(2026, 10, 1, 10)


def _stored(
    user: str,
    session: str,
    key: str,
    *,
    namespace: str = "team",
    removed: tuple[str, ...] = (),
    label_set_id: int = 0,
    gone: bool = False,
) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "session_id": session,
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"{key} of {user or 'no user'}",
        "version": 1,
        "created_at": _AT,
        "tombstoned_at": _AT if gone else None,
        "label_set_id": label_set_id,
        "reach_removed": list(removed),
    }


_ROWS = [
    # Two users at `prefs`: u2's row carries the removal.
    _stored("u1", "s1", "prefs"),
    _stored("u2", "s1", "prefs", removed=(_LAPSED,)),
    # Two users at `shared` under one label set.
    _stored("u1", "s1", "shared"),
    _stored("u2", "s2", "shared"),
    # One writer's rows of `plan` in two sessions, and of `later` in s2 alone.
    _stored("u1", "s1", "plan"),
    _stored("u1", "s2", "plan"),
    _stored("u1", "s2", "later"),
    # No user, stored as '' and as '-': the '' row carries the removal.
    _stored("", "s1", "notes", removed=(_LAPSED,)),
    _stored("-", "s2", "notes"),
    # No user under both spellings and one label set.
    _stored("", "s1", "draft"),
    _stored("-", "s2", "draft"),
    # Only a row with the removal, only a shadow row of a set the caller does not read, a
    # shadow row of one it reads, and only a deleted row.
    _stored("u2", "s2", "lapsed", removed=(_LAPSED,)),
    _stored("u1", "s1", "labelled", namespace=_SHADOW, label_set_id=9),
    _stored("u1", "s1", "derived", namespace=_SHADOW, label_set_id=7),
    _stored("u1", "s1", "gone", gone=True),
]
# Every key a row holds.
_KEYS = list(dict.fromkeys(r["memory_key"] for r in _ROWS))
_U1 = ReadFilters(scope="own_user", user_id="u1", session_id=None)
_S1 = ReadFilters(scope="own_session", user_id="u1", session_id="s1")


class _Answers(KeptCH):
    """A `KeptCH` that keeps the rows each read answered."""

    answers: list[list[dict[str, Any]]]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append(rows)
        return rows


@pytest.fixture
async def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Answers:
    """The rows in a kept database, read by a caller that reads label set 7 of the shadow
    and not 9, and does not hold `_LAPSED`."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={_SHADOW: (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        assert list(targets) == ["team"]
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)
    ch = _Answers(tmp_path, ddl("memory"))
    ch.answers = []
    await ch.insert("loom.memory", _ROWS)
    return ch


async def _hidden(ch: _Answers, scope: ReadFilters) -> set[str]:
    return await reads.hidden_keys("acme", "team", _KEYS, scope=scope, ch=ch)  # type: ignore[arg-type]


async def _withheld(ch: _Answers, scope: ReadFilters, *asked: WriterKey) -> set[WriterKey]:
    return await reads.withheld_writer_keys("acme", "team", asked, scope=scope, ch=ch)  # type: ignore[arg-type]


async def test_a_key_is_hidden_when_no_live_row_of_it_is_read(local: _Answers) -> None:
    assert await _hidden(local, WHOLE_NAMESPACE) == {"lapsed", "labelled"}
    # Bound to u1: `shared` is read through u1's row, though u2 holds it under the same set.
    assert await _hidden(local, _U1) == {"lapsed", "labelled", "notes", "draft"}
    # Bound to u1's session s1: `plan` is read through its s1 row, `later` is in s2 alone.
    assert await _hidden(local, _S1) == {"lapsed", "labelled", "notes", "draft", "later"}


async def test_a_writers_key_is_withheld_when_any_of_its_rows_is_not_read(
    local: _Answers,
) -> None:
    writers = [
        WriterKey("a", "u1", "prefs"),
        WriterKey("a", "u2", "prefs"),
        WriterKey("a", "u1", "plan"),
        WriterKey("a", "u2", "shared"),
        WriterKey("a", "-", "notes"),
        WriterKey("a", "-", "draft"),
        WriterKey("a", "u1", "gone"),
    ]
    whole = await _withheld(local, WHOLE_NAMESPACE, *writers)
    # The '' row of `notes` is bound by the '-' key and answers as '-'.
    assert whole == {WriterKey("a", "u2", "prefs"), WriterKey("a", "-", "notes")}
    # `draft`'s '' and '-' rows, under one label set, answer as one row.
    (answer,) = local.answers[-1:]
    assert [(r["uid"], r["memory_key"]) for r in answer].count(("-", "draft")) == 1
    bound_to_u1 = await _withheld(local, _U1, *writers)
    assert bound_to_u1 == {
        WriterKey("a", "u2", "prefs"),
        WriterKey("a", "u2", "shared"),
        WriterKey("a", "-", "notes"),
        WriterKey("a", "-", "draft"),
    }
    # Bound to s1, u1's `plan` has a row in s2, which may be the one a chunk was cut from.
    bound_to_s1 = await _withheld(local, _S1, *writers)
    assert bound_to_s1 == bound_to_u1 | {WriterKey("a", "u1", "plan")}
