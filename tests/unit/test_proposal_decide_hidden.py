"""`memory.proposal_decide` decides only a pending proposal its caller's label scope
admits, on clickhouse-local against the real table and under the Postgres authority: a key
whose pending rows carry a removal entry the caller does not hold answers field for field
as a key no row holds, whatever hash, decider or number of rows, the scan cap counts none
of those rows, and none of them is decided. The server passes and the team publication
still act on such rows, whatever the request's caller reads."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.app import proposals as p
from server.memory.domain import proposal_triage as triage
from tests.unit.proposal_caller import decide_as_caller
from tests.unit.test_proposal_decide import (
    _REMOVAL,
    _Bench,
    _id,
    _replaced_before_the_whole_read,
    _row,
    needs_clickhouse,
)
from tests.unit.test_proposal_decide import bench as bench  # the fixture

_TEXT = "a fact on trial"
_WRITER = "process:writer"


def _hidden(*rows: tuple[int, str, str]) -> Callable[[str], list[str]]:
    """The rows (id, text, user) a key holds, each carrying the removal the caller lacks,
    in the status a decision reads (`rejected` for a reopen)."""

    def seeded(decision: str) -> list[str]:
        status = "rejected" if decision == "reopen" else "proposed"
        return [
            _row(n, "k", text, user=user, status=status, actor="process:other", removed=[_REMOVAL])
            for n, text, user in rows
        ]

    return seeded


# Each shape: the hidden rows at the key, the hash sent (None: none), and whether a writer
# that decides in its own namespace decides (else an administrator and reviewer).
_SHAPES = {
    "no hash": (_hidden((1, _TEXT, "-")), None, False),
    "writer only": (_hidden((1, _TEXT, "-")), _TEXT, True),
    "two rows of the text": (_hidden((1, _TEXT, "u1"), (2, _TEXT, "u2")), _TEXT, False),
    "two rows, other text": (
        _hidden((1, _TEXT, "u1"), (2, "another fact", "u2")),
        "a third text",
        False,
    ),
    "wrong hash": (_hidden((1, _TEXT, "-")), "the text that was read", False),
    "matching hash": (_hidden((1, _TEXT, "-")), _TEXT, False),
}


def _hides_the_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller's label scope holds no entry `_REMOVAL`: a row carrying it is hidden."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    async def scope(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={t: (_REMOVAL,) for t in targets or ()})

    monkeypatch.setattr(label_scope, "_loader", scope)


async def _decide(
    bench: _Bench, decision: str, sent: str | None, writer: bool
) -> list[p.DecideResult]:
    hashes = {} if sent is None else {"k": sha256_value(sent)}
    if writer:
        decider = p.Decider(own_actor=_WRITER)
        return await p.decide(
            "o",
            "n",
            ["k"],
            decision,
            actor=_WRITER,
            decider=decider,  # type: ignore[arg-type]
            approved_sha256=hashes,
            ch=bench.ch,
        )
    return await decide_as_caller(
        "o", "n", ["k"], decision, actor="human:t", approved_sha256=hashes, ch=bench.ch
    )


async def _as_missing(
    bench: _Bench, shape: str, decision: str
) -> tuple[list[p.DecideResult], list[p.DecideResult]]:
    """The answer for the key while no row holds it, then once the shape's hidden rows do.
    Checks that the second call wrote nothing: the table, the audit and the mirror."""
    rows, sent, writer = _SHAPES[shape]
    missing = await _decide(bench, decision, sent, writer)
    await bench.seed(*rows(decision))
    before = await bench.table()
    hidden = await _decide(bench, decision, sent, writer)
    assert await bench.table() == before
    assert bench.audits == [] and bench.mirrored == []
    return missing, hidden


@needs_clickhouse
@pytest.mark.parametrize("decision", ["reject", "accept", "reopen"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
async def test_a_hidden_proposal_answers_as_a_key_no_row_holds(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch, shape: str, decision: str
) -> None:
    """Fails when a key whose only pending rows the caller may not read answers otherwise
    than a key that holds nothing (a code, a status or an id of the hidden row), or when
    the call decides one of them."""
    _hides_the_removal(monkeypatch)
    missing, hidden = await _as_missing(bench, shape, decision)
    assert [r.code for r in missing] == ["not_found"]
    assert hidden == missing


@needs_clickhouse
async def test_the_scan_cap_counts_no_hidden_proposal(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key holds a proposal the caller reads and one of the same text it may not read,
    under a scan cap of one row. Fails when the hidden row counts toward the cap or makes
    the key ambiguous, or is decided."""
    from server.settings import settings

    _hides_the_removal(monkeypatch)
    monkeypatch.setattr(settings, "memory_proposals_scan_cap", 1)
    await bench.seed(
        _row(1, "k", _TEXT, user="u1"), _row(2, "k", _TEXT, user="u2", removed=[_REMOVAL])
    )
    [out] = await bench.decide("reject", {"k": sha256_value(_TEXT)})
    assert (out.decided, out.code, out.status, out.memory_id) == (True, "", "rejected", _id(1))
    table = await bench.table()
    assert (table[("k", _id(1))][0], table[("k", _id(2))]) == ("rejected", ("proposed", 1))


@needs_clickhouse
async def test_a_row_rewritten_under_a_hidden_label_between_the_reads_answers_as_missing(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picked proposal gets a newer version carrying the removal the caller lacks after
    the heads were located, and the located version is merged away before the whole read.
    Fails when the key names the hidden row instead of answering as a key no row holds."""
    _hides_the_removal(monkeypatch)
    await bench.seed(_row(1, "k", _TEXT))
    newer = _row(1, "k", _TEXT, version=7, removed=[_REMOVAL])
    _replaced_before_the_whole_read(bench, monkeypatch, newer)
    out = await bench.decide("reject", {"k": sha256_value(_TEXT)})
    assert out == [p.DecideResult("k", False, "", triage.REASONS["not_found"], "not_found")]
    assert await bench.table() == {("k", _id(1)): ("proposed", 7)}
    assert bench.audits == [] and bench.mirrored == []


def _postgres_authority(bench: _Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Postgres authority over the bench's table: its heads read at the keys with no
    label condition (`live_key_heads`) or under the request's (`heads_for_identity`, whose
    statement takes `label_scope.where_pg`), each whole. A write fails the test."""
    from server.core import label_scope, pg
    from server.memory import store as memory_repo
    from server.memory.store import pg_memory

    async def rows(keys: Sequence[str], kept: str) -> list[dict[str, Any]]:
        return await bench.ch.query_all(
            "SELECT * FROM loom.memory FINAL WHERE org = 'o' AND namespace = 'n' "
            "AND memory_key IN {keys:Array(String)} AND tombstoned_at IS NULL" + kept,
            params={"keys": list(keys)},
        )

    async def live_key_heads(
        org: str, namespace: str, keys: Sequence[str], *, status: str = "", **_: Any
    ) -> list[dict[str, Any]]:
        return await rows(keys, f" AND status = '{status}'" if status else "")

    async def heads_for_identity(
        identity: tuple[str, ...], keys: Sequence[str], **_: Any
    ) -> dict[str, dict[str, Any]]:
        label = await label_scope.scope(identity[0], [identity[1]])
        return {
            str(r["memory_key"]): r for r in await rows(keys, "") if label_scope.admits(r, label)
        }

    async def written(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a decision was written")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_key_heads", live_key_heads)
    monkeypatch.setattr(pg_memory, "heads_for_identity", heads_for_identity)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", written)


@needs_clickhouse
@pytest.mark.parametrize("decision", ["reject", "accept", "reopen"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
async def test_under_postgres_a_hidden_proposal_answers_as_a_key_no_row_holds(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch, shape: str, decision: str
) -> None:
    """The same, under the Postgres authority, whose heads are whole. Fails when the key
    answers otherwise than a key that holds nothing, or a decision is written over the
    hidden row."""
    _hides_the_removal(monkeypatch)
    _postgres_authority(bench, monkeypatch)
    missing, hidden = await _as_missing(bench, shape, decision)
    assert [r.code for r in missing] == ["not_found"]
    assert hidden == missing


def _whole_head(key: str, removed: list[str]) -> dict[str, Any]:
    """A pending copy as the Postgres authority holds its head: whole, with its removals."""
    return {
        "memory_id": _id(1),
        "org": "o",
        "namespace": "n",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": _TEXT,
        "confidence": 0.5,
        "pinned": 0,
        "created_at": "2026-01-01T00:00:00",
        "status": "proposed",
        "version": 1,
        "content_sha256": sha256_value(_TEXT),
        "reach_removed": removed,
    }


async def test_the_team_publication_reads_a_copy_hidden_from_the_request_s_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, the team publication rule judges a key whose pending
    copy carries a removal entry the request's caller does not hold. Its selection
    (`candidates`) and its guard under the rule's claim (`publication`) both read that
    copy, as they read every copy of the namespace. Fails when either read leaves the copy
    out by the caller's label scope, which leaves the group unpublished."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from server.core import pg
    from server.memory.app import team_promotion as team
    from server.memory.domain.proposal_policy import TeamPromotion
    from server.memory.store import pg_memory

    _hides_the_removal(monkeypatch)
    head = _whole_head("tips/a", [_REMOVAL])
    digest = head["content_sha256"]

    async def live_key_heads(
        org: str, namespace: str, keys: Sequence[str], *, status: str = "", **_: Any
    ) -> list[dict[str, Any]]:
        return [dict(head)] if head["memory_key"] in keys and status == head["status"] else []

    @asynccontextmanager
    async def claimed(*_a: Any, **_k: Any) -> Any:
        yield True

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_key_heads", live_key_heads)
    monkeypatch.setattr(team, "permitted", AsyncMock(return_value=True))
    monkeypatch.setattr(team, "_groups", AsyncMock(return_value={digest: ["tips/a"]}))
    monkeypatch.setattr(team, "_supported", AsyncMock(return_value={_id(1)}))
    monkeypatch.setattr(team.team_contribution, "qualifies", lambda *_: True)
    monkeypatch.setattr(team.team_contribution, "enough_contributors", lambda *_: True)
    monkeypatch.setattr(team.leases, "holding", claimed)
    rule = TeamPromotion(topic="lesson", key_prefix="tips/", min_contributors=2)
    located = [
        {"memory_key": "tips/a", "memory_id": _id(1), "version": 1, "content_sha256": digest}
    ]
    groups = await team.candidates("o", "n", rule, located, {"tips/a"}, object())
    assert {key: [r.memory_id for r in rows] for key, rows in groups.items()} == {
        "tips/a": [_id(1)]
    }
    async with team.publication("o", "n", groups, object()) as guards:
        assert guards == {}  # None when the guard's read misses the copy


_CAPTURE_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_id, memory_key, value, value_json, "
    "status, requires_review, actor, content_sha256, version, source_class, reach_removed, "
    "created_at"
)


@needs_clickhouse
async def test_capture_expiry_rejects_a_capture_hidden_from_the_request_s_caller(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer's waiting capture carries a removal entry the request's caller does not
    hold. Its expiry, a server pass that chose the capture from the writer's queue, rejects
    it all the same. Fails when the pass reads the capture under the caller's label scope
    and leaves it waiting."""
    from server.memory.app import capture_review
    from server.memory.domain.capture_review import EXPIRED, Queued

    _hides_the_removal(monkeypatch)
    sha = sha256_value(_TEXT)
    await bench.ch.execute(
        f"INSERT INTO loom.memory ({_CAPTURE_COLUMNS}) VALUES ('o', 'n', 'a', '-', 's1', "
        f"'{_id(1)}', 'k', '{_TEXT}', '{{}}', 'proposed', 1, '{_WRITER}', '{sha}', 1, "
        f"'extracted', ['{_REMOVAL}'], '2001-01-01 00:00:00')"
    )
    await capture_review._reject("o", "n", _WRITER, [(Queued("k", sha, 0), EXPIRED)], ch=bench.ch)
    assert (await bench.table())[("k", _id(1))][0] == "rejected"
    assert [[s["memory_key"] for s in batch] for batch in bench.audits] == [["k"]]
