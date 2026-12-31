"""The refusals of a content namespace's move name its org and namespace quoted and
escaped (`server.core.listed_names`). tests/unit/test_refusal_name_ratchet.py counts the
refusals that write a scope name raw, and none of these two files is in its baseline."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.core import content_directory, pg
from server.core.cell import ORG_MAX_BYTES
from server.core.content_directory import ShardRefused
from server.core.datetimes import iso_utc_ms
from server.knowledge.app import content_move
from server.knowledge.store import content_moves as moves
from tests.unit.test_content_move import ENTRY, T0

ENDED = "the move of 'acme/docs' ended meanwhile"


def _move(namespace: str = "docs") -> moves.Move:
    return moves.Move("acme", uuid.uuid4(), namespace, 11, ENTRY.shards, 2, "started")


class _Conn:
    """A transaction whose one read answers `row`."""

    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row

    async def fetchrow(self, *_a: Any) -> dict[str, Any] | None:
        return self.row


async def _none(*_a: Any) -> None:
    return None


async def test_a_namespace_the_org_does_not_hold_is_named_quoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def org_entries(org: str, namespaces: list[str]) -> list[Any]:
        return []

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    with pytest.raises(ShardRefused) as refused:
        await content_move._entry("acme", "docs")
    assert str(refused.value) == "org 'acme' has no content namespace 'docs'"


async def test_a_namespace_that_is_not_active_is_named_as_one_quoted_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def entry(org: str, namespace: str) -> Any:
        return replace(ENTRY, state="dropping")

    monkeypatch.setattr(content_move, "_entry", entry)
    with pytest.raises(ShardRefused) as refused:
        await content_move._start("acme", "docs", 0, None)
    assert str(refused.value) == "namespace 'acme/docs' is dropping: retry after it"


async def test_a_namespace_whose_name_cannot_be_listed_is_named_by_its_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The longest org name a cell records leaves `<org>/<namespace>` past the bound on a
    listed name: the refusal writes the directory row's ids after `(name not shown)`."""

    async def entry(org: str, namespace: str) -> Any:
        return replace(ENTRY, org="o" * ORG_MAX_BYTES, state="dropping")

    monkeypatch.setattr(content_move, "_entry", entry)
    with pytest.raises(ShardRefused) as refused:
        await content_move._start("o" * ORG_MAX_BYTES, "docs", 0, None)
    assert str(refused.value) == (
        "namespace (name not shown) with (org_id, ns_id) (7, 11) is dropping: retry after it"
    )


@pytest.mark.parametrize(
    "step", ["finish", "finish_in_transaction", "sending", "check_open", "claim_drop"]
)
async def test_a_move_that_ended_meanwhile_is_named_as_one_quoted_scope(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Each write and read of a run's own row that finds the move ended."""
    monkeypatch.setattr(pg, "fetchrow_in_transaction", _none)
    monkeypatch.setattr(pg, "fetchval", _none)
    move = _move()
    with pytest.raises(moves.MoveEnded) as ended:
        if step == "finish":
            await moves.finish(move, "copied")
        elif step == "finish_in_transaction":
            await moves.finish(move, "copied", conn=_Conn())
        elif step == "sending":
            await moves.sending(move, T0)
        elif step == "check_open":
            await moves.check_open(move)
        else:
            await moves.claim_drop(_Conn(), move)
    assert str(ended.value) == ENDED


def _row(move: moves.Move, step: str, ended_at: datetime | None = None) -> dict[str, Any]:
    """The `loom.content_moves` row of `move` at `step`, flipped at T0 onto shard 2."""
    return {
        "org": move.org,
        "move_id": move.move_id,
        "namespace": move.namespace,
        "ns_id": move.ns_id,
        "source": [{"first": 0, "last": 1, "shard": 1}],
        "target": 2,
        "step": step,
        "t0": None,
        "t1": None,
        "sending_until": None,
        "started_at": T0,
        "flipped_at": T0,
        "ended_at": ended_at,
        "drop_before": None,
    }


async def test_a_backup_older_than_a_flip_names_the_moved_scope_quoted() -> None:
    with pytest.raises(ShardRefused) as refused:
        await moves.check_backup(_Conn(_row(_move(), "dropped", T0)), 2, "acme", "B0", T0)
    assert str(refused.value) == (
        f"backup B0 started before the move of 'acme/docs' flipped onto shard 2 "
        f"({iso_utc_ms(T0)}), whose source copy is not kept: restore from a backup taken since"
    )


async def test_a_split_whose_drop_has_not_begun_is_named_as_one_quoted_scope() -> None:
    with pytest.raises(ShardRefused) as refused:
        await moves.check_no_split(_Conn(_row(_move(), "flipped")), 1, "acme")
    assert str(refused.value) == (
        "namespace 'acme/docs' moved buckets off shard 1 and its drop has not begun: run its "
        "move until it does, which waits for a backup of the target, or restore the whole "
        "shard"
    )


async def test_a_split_whose_name_cannot_be_listed_is_named_by_its_move_id() -> None:
    """A restore of one org names no namespace: past the bound on a listed name, the
    move's id tells the operator which move to run."""
    move = replace(_move(), org="o" * ORG_MAX_BYTES)
    with pytest.raises(ShardRefused) as refused:
        await moves.check_no_split(_Conn(_row(move, "flipped")), 1, move.org)
    assert str(refused.value).startswith(
        f"namespace (name not shown) with move id {move.move_id} moved buckets off shard 1 "
    )


async def test_a_name_that_holds_a_quote_and_a_line_break_is_written_escaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refusal formats the namespace raw or as its `repr`: the name would
    start a line of its own in the operator's terminal and read as a second refusal."""
    monkeypatch.setattr(pg, "fetchval", _none)
    with pytest.raises(moves.MoveEnded) as ended:
        await moves.check_open(_move("docs' ended\nthe move of 'acme/other"))
    assert str(ended.value) == (
        r"the move of 'acme/docs\x27 ended\nthe move of \x27acme/other' ended meanwhile"
    )


async def test_a_move_whose_name_cannot_be_listed_is_named_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole-shard restore reaches these refusals for moves the operator did not name:
    past the bound on a listed name, the move's id tells it from every other."""
    monkeypatch.setattr(pg, "fetchval", _none)
    move = replace(_move(), org="o" * ORG_MAX_BYTES)
    with pytest.raises(moves.MoveEnded) as ended:
        await moves.check_open(move)
    assert str(ended.value) == (
        f"the move of (name not shown) with move id {move.move_id} ended meanwhile"
    )
