"""memory.record.query at a past time under the fence of an unfinished erasure, on
clickhouse-local against the production tables (`past_time_records.query_at`).

The fence drops a record by its writer (`past_time.Fence.drops_writer`): a user erasure's
user's, and under an erasure of a person's words whose decisions reach the namespace the
decision extractor's. The content statement leaves those records out before its `LIMIT`
(`record_query._unfenced`), so a page holds every record the fence keeps up to the limit,
and `truncated` says whether more of those follow. About a world time the term applies to
the record chosen for each key, so a fenced record that decides a key gives it to no other
and the key serves nothing. The ledger is read after the statement, and when it holds an
erasure the statement did not leave out, the statement is sent again without that
erasure's records.

A defect these fail on: the statement takes `limit` + 1 records whatever the fence holds and
the fence drops its records from that page afterwards, so while an erasure is unfinished a
past-time decision query answers a short or empty page with `truncated: true`, and the
records the fence keeps past that window cannot be reached until the erasure ends.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.api.models_records import MemoryRecordQueryInput
from server.memory.app import past_time, past_time_records
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA = "o", "n", "decision"
PLAIN = LabelScope(targets=(NS,))
# When each record is written, the world time and the record time asked, and now.
_WRITTEN = tuple(datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3))
_ASKED, _NOW = datetime(2026, 1, 10, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
_KEPT = "00000000-0000-0000-0000-0000000000a1"
_FENCED = ("00000000-0000-0000-0000-0000000000b2", "00000000-0000-0000-0000-0000000000b3")
_COLUMNS = (
    "record_id, org, namespace, schema_id, schema_name, memory_key, identity_agent, user_id,"
    " session_id, record_json, status, created_at, updated_at, version"
)
# Each fence, with the writer of the records it holds.
_FENCES = {
    "speaker": (past_time.Fence(extractor=True), (EXTRACTOR_AGENT, "-", "-")),
    "user": (past_time.Fence(users=frozenset({"u1"})), ("agent-b", "U1", "-")),
}


def _tables(
    fenced_writer: tuple[str, str, str], keys: tuple[str, str, str] = ("k0", "k1", "k2")
) -> list[str]:
    """The record tables holding agent-a's decision, written first, and two later decisions
    of `fenced_writer`, at `keys` in that order (each of its own key by default), as their
    current rows and their one version."""
    written = [("agent-a", "-", "-"), fenced_writer, fenced_writer]
    rows = []
    for at, (rid, (agent, user, session), key) in enumerate(
        zip((_KEPT, *_FENCED), written, keys, strict=True)
    ):
        stamp = _WRITTEN[at].strftime("%Y-%m-%d %H:%M:%S")
        rows.append(
            f"('{rid}', '{ORG}', '{NS}', '11111111-1111-1111-1111-111111111111', '{SCHEMA}',"
            f" '{key}', '{agent}', '{user}', '{session}', '{{}}', 'active', '{stamp}',"
            f" '{stamp}', {record_bound_ns(_WRITTEN[at])})"
        )
    values = ", ".join(rows)
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_records"),
        ddl("memory_record_versions"),
        ddl("memory_record_fields"),
        f"INSERT INTO loom.memory_record_versions ({_COLUMNS}) VALUES {values}",
        f"INSERT INTO loom.memory_records ({_COLUMNS}) VALUES {values}",
    ]


class _Ledger:
    """The erasure fence each reading of the ledger answers: the n-th reading the n-th of
    `fences`, the last one from then on."""

    def __init__(self, *fences: past_time.Fence) -> None:
        self.fences = fences or (past_time.Fence(),)
        self.readings = 0

    async def __call__(self, *_: Any) -> past_time.Fence:
        self.readings += 1
        return self.fences[min(self.readings, len(self.fences)) - 1]


async def _query(
    monkeypatch: pytest.MonkeyPatch, ch: RecordedCH, ledger: _Ledger, *, limit: int, asked: str
) -> Any:
    """memory.record.query of the decision schema at `asked` (`known_as_of` or `as_of`),
    every statement run on `ch`, the ledger read from `ledger`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(PLAIN, targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", ledger)
    monkeypatch.setattr(past_time_records, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    instants = resolve_instants(**{asked: _ASKED}, now=_NOW)
    assert instants is not None
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, limit=limit)
    return await past_time_records.query_at(query, instants)


def _content(ch: RecordedCH) -> list[dict[str, Any]]:
    """The parameters of each content statement `ch` ran, in order."""
    return [params for _, params, _ in ch.answers if "lim" in params]


@pytest.mark.parametrize("asked", ["known_as_of", "as_of"])
@pytest.mark.parametrize("fenced", sorted(_FENCES))
async def test_a_page_holds_the_records_the_fence_keeps(
    monkeypatch: pytest.MonkeyPatch, fenced: str, asked: str
) -> None:
    """agent-a's decision is the oldest, and the two later ones are of a writer the fence
    holds: the extractor under an erasure of a person's words, or a user erasure's user,
    whose stored id a capital spells. With a limit of one, the page serves agent-a's
    decision and says no more follow, as a namespace that never held the fenced records
    answers. With no erasure the page is the newest record and more follow. Fails when the
    fence drops its records after the statement's `LIMIT`, which leaves an empty page that
    says more follow."""
    fence, writer = _FENCES[fenced]
    ch = RecordedCH(*_tables(writer))
    out = await _query(monkeypatch, ch, _Ledger(), limit=1, asked=asked)
    assert ([r.record_id for r in out.rows], out.truncated) == ([_FENCED[1]], True)
    out = await _query(monkeypatch, ch, _Ledger(fence), limit=1, asked=asked)
    assert ([r.record_id for r in out.rows], out.truncated) == ([_KEPT], False)


@pytest.mark.parametrize("fenced", sorted(_FENCES))
async def test_a_fenced_record_that_decides_a_key_gives_it_to_no_other(
    monkeypatch: pytest.MonkeyPatch, fenced: str
) -> None:
    """agent-a's decision of `k0` is the oldest; the fenced writer's later decision of
    `k0` decides that key about a world time after both, and its other decision is the only
    one of `k1`. While the erasure runs, `k0` serves nothing about that time: the fence
    applies to the record chosen for the key, as the label condition does, so agent-a's
    record never stands in, and the page says nothing follows. With no erasure each key
    serves the fenced writer's record. Fails when the fence term applies before each key's
    record is chosen, which serves agent-a's record for `k0`."""
    fence, writer = _FENCES[fenced]
    ch = RecordedCH(*_tables(writer, ("k0", "k0", "k1")))
    out = await _query(monkeypatch, ch, _Ledger(), limit=5, asked="as_of")
    assert (sorted(r.record_id for r in out.rows), out.truncated) == (sorted(_FENCED), False)
    out = await _query(monkeypatch, ch, _Ledger(fence), limit=5, asked="as_of")
    assert ([r.record_id for r in out.rows], out.truncated) == ([], False)


async def test_the_fence_is_read_after_the_statement_that_it_then_sends_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger is read after the content statement, so an erasure that started while it
    ran is seen. With none, one statement is sent. When the ledger holds the extractor the
    statement did not leave out, the statement is sent again without the extractor's
    records and the ledger read again, and so again when a later reading holds a user as
    well. A ledger that holds a new erasure at each of `_PAGE_READINGS_MAX` readings
    answers 503, and one that holds an erasure of the namespace answers an empty page that
    says nothing follows, as an erased namespace does. Fails when the ledger is read once,
    after a statement that left nothing out."""
    speaker, _ = _FENCES["speaker"]
    ch = RecordedCH(*_tables((EXTRACTOR_AGENT, "-", "-")))
    ledger = _Ledger()
    await _query(monkeypatch, ch, ledger, limit=5, asked="known_as_of")
    assert ledger.readings == 1 and len(_content(ch)) == 1

    ch.answers.clear()
    ledger = _Ledger(speaker)
    out = await _query(monkeypatch, ch, ledger, limit=5, asked="known_as_of")
    assert [r.record_id for r in out.rows] == [_KEPT]
    assert ledger.readings == 2
    assert [p.get("fenced_agent") for p in _content(ch)] == [None, EXTRACTOR_AGENT]

    ch.answers.clear()
    ledger = _Ledger(speaker, replace(speaker, users=frozenset({"u9"})))
    await _query(monkeypatch, ch, ledger, limit=5, asked="known_as_of")
    assert ledger.readings == 3
    assert [p.get("users") for p in _content(ch)] == [None, None, ["u9"]]

    ch.answers.clear()
    readings = range(1, past_time._PAGE_READINGS_MAX + 1)
    ledger = _Ledger(
        *(past_time.Fence(users=frozenset(f"u{n}" for n in range(m))) for m in readings)
    )
    with pytest.raises(BackendUnavailableError):
        await _query(monkeypatch, ch, ledger, limit=5, asked="known_as_of")
    assert ledger.readings == past_time._PAGE_READINGS_MAX

    ch.answers.clear()
    ledger = _Ledger(past_time.Fence(whole=True))
    out = await _query(monkeypatch, ch, ledger, limit=1, asked="known_as_of")
    assert (out.rows, out.truncated) == ([], False)
    assert ledger.readings == 1 and len(_content(ch)) == 1
