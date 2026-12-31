"""A read of memory at a past time under the fence of an unfinished speaker erasure, on
clickhouse-local against the production tables.

A speaker erasure purges the decision extractor's decisions that quote the person, and
its fence names no person: while it is unfinished, in a namespace its decision reach
covers, every key the extractor wrote, under its agent with no user and no session,
answers as a key that never existed (`past_time.Fence.drops_writer`), by key
(`memory.get`) and in a list (`memory.list`). Another writer's key is served, and so is a
key written under the extractor's agent for a user or a session, which is not the
extractor's.

A defect these fail on: the guards of a read by key and of a list judge the answers again
under the fence they read only when it holds a user or the whole namespace, so a fence
that holds the extractor alone serves its keys.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import past_time, past_time_list
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "n"
PLAIN = LabelScope(targets=(NS,))
# When the keys are written, the time asked and now.
_WRITTEN, _ASKED, _NOW = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 3, 20))
# The fence form the ledger read builds of a speaker scope over the namespace.
_SPEAKER = '{"v":"speaker:fence","namespaces":["n"],"decisions_reach":"scope"}'
# The extractor's identity, and the writers whose keys a speaker fence keeps: another
# agent, and the extractor's agent for a user and for a session.
_EXTRACTOR = (EXTRACTOR_AGENT, "-", "-")
_KEPT = (("a", "-", "-"), (EXTRACTOR_AGENT, "u1", "-"), (EXTRACTOR_AGENT, "-", "s1"))

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " created_at, updated_at, memory_id"
)


def _values(writer: tuple[str, str, str], key: str) -> str:
    """`writer`'s one version of `key`, written at `_WRITTEN`."""
    at = f"'{_WRITTEN:%Y-%m-%d %H:%M:%S}'"
    agent, user, session = writer
    return (
        f"('{ORG}', '{NS}', '{agent}', '{user}', '{session}', '{key}', 'semantic', 'v',"
        f" {record_bound_ns(_WRITTEN)}, {at}, {at},"
        f" '{uuid.uuid5(uuid.NAMESPACE_URL, '/'.join((*writer, key)))}')"
    )


@pytest.fixture
def fenced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[tuple[str, str]]]:
    """A namespace on clickhouse-local, under the ClickHouse authority and a scope that
    leaves nothing out, holding the key `k` of the extractor and of each writer of
    `_KEPT`, on a clock that stands still at `_NOW`. The list it answers holds the rows
    the erasure ledger reads, empty for no erasure."""
    rows = ", ".join(_values(w, "k") for w in (_EXTRACTOR, *_KEPT))
    store = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {rows}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {rows}",
    )
    ledger: list[list[tuple[str, str]]] = [[]]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(PLAIN, targets=targets)

    async def fence(org: str, namespace: str, started_s: int) -> past_time.Fence:
        return past_time._fence_of(ledger[0], namespace)

    async def ledger_and_sizes(
        _org: str, _ns: str, _since: int, _margin: int, probes: Any
    ) -> tuple[list[tuple[str, str]], list[list[int]]]:
        return ledger[0], [[] for _ in probes]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", fence)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", ledger_and_sizes)
    monkeypatch.setattr(past_time.time, "time", ManualClock(t=_NOW.timestamp()).time)
    monkeypatch.setattr(past_time, "utc_now", lambda: _NOW)
    monkeypatch.setattr(past_time, "get_client", lambda: store)
    monkeypatch.setattr(ch_module, "get_client", lambda: store)
    return ledger


async def _answer(writer: tuple[str, str, str], key: str = "k") -> tuple[str, bool]:
    """What memory.get of `writer`'s `key` at the time asked answers: its verdict, and
    whether it serves a row."""
    instants = resolve_instants(known_as_of=_ASKED, now=_NOW)
    assert instants is not None
    read = await past_time.read_keys(ORG, NS, writer, [key], instants)
    answer = read.answers[key]
    return answer.verdict, answer.found


async def _listed(writer: tuple[str, str, str]) -> list[str]:
    """The keys memory.list of `writer` lists at the time asked."""
    agent, user, session = writer
    input = MemoryListInput(
        org=ORG, namespace=NS, agent=agent, user_id=user, session_id=session, known_as_of=_ASKED
    )
    asked = past_time_list.asked(input)
    assert asked is not None
    out = await past_time_list.list_at(input, *asked)
    return [entry.memory_key for entry in out.entries]


async def test_a_speaker_fence_drops_the_extractors_key_by_key(
    fenced: list[list[tuple[str, str]]],
) -> None:
    """With no erasure, memory.get serves the extractor's key, as each other writer's.
    While a speaker erasure over the namespace is unfinished, the extractor's key answers
    as the key `never`, which no one wrote, and every other writer's key, the extractor's
    agent's for a user or a session among them, is served as before. Fails when the guards
    of a read by key leave the extractor's key served because the fence holds no user."""
    never = await _answer(_EXTRACTOR, "never")
    assert never == ("no_recorded_assertion", False)
    for writer in (_EXTRACTOR, *_KEPT):
        assert await _answer(writer) == ("value", True), writer
    fenced[0] = [("speaker", _SPEAKER)]
    assert await _answer(_EXTRACTOR) == never
    for writer in _KEPT:
        assert await _answer(writer) == ("value", True), writer


async def test_a_speaker_fence_drops_the_extractors_key_from_a_list(
    fenced: list[list[tuple[str, str]]],
) -> None:
    """With no erasure, memory.list lists the extractor's key, as each other writer's.
    While a speaker erasure over the namespace is unfinished, the extractor's list is
    empty, as that of a writer with no key, and every other writer's key, the extractor's
    agent's for a user or a session among them, is listed as before. Fails when the guards
    of a list leave the extractor's key listed because the fence holds no user."""
    for writer in (_EXTRACTOR, *_KEPT):
        assert await _listed(writer) == ["k"], writer
    fenced[0] = [("speaker", _SPEAKER)]
    assert await _listed(_EXTRACTOR) == []
    for writer in _KEPT:
        assert await _listed(writer) == ["k"], writer
