"""The upstream rule reads another person's kept version as no version of the key, as a
read at a past time does; on clickhouse-local against the production tables.

A person's kept version of a key lies in the shadow beside the shared version, under the
same identity (docs/architecture/labels.md, kept versions and sharing). The rule reads an
identity's versions under both names as one run (`upstream_reads.ladder_versions`), and
ends the list above a version the request may not read, so the identity reads as cut and
the rule answers unknown where it needs the versions below. A reader who does not read the
kept set reads the identity's versions as a namespace that never held the kept version
gives them, with the same statements, so the kept version neither cuts the list nor hides
the shared run. Its holder reads both. Under the Postgres authority the heads read beside
the ladder (`upstream_reads.pg_head_versions`) leave the kept head out the same way.

A defect these fail on: a ladder or head read that judges another person's kept version as
a hidden version of the identity, so the rule answers unknown for a cut the reader cannot
see, and `memory.ask` leaves the key out of the upstream keys that changed.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import upstream
from server.memory.store import upstream_reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

ORG, NS, KEY = "acme", "team", "plan"
SHADOW = naming.shadow_of(NS)
KEY_ID = ("a", "-", "-", KEY)
MEMORY_ID = "00000000-0000-0000-0000-00000000000a"
# A person's kept set in the shadow, and a labelled set of the shadow.
KEPT, LABELLED = 21, 23
# A reader reads the labelled set and not the kept one; the kept set's person reads both.
READER = LabelScope(targets=(NS,), shadows={SHADOW: (LABELLED,)}, kept={SHADOW: frozenset({KEPT})})
HOLDER = replace(READER, shadows={SHADOW: (KEPT, LABELLED)})
START = datetime(2026, 1, 1, tzinfo=UTC)
V1, V2, V3 = (int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in range(3))
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, last_reinforced_at, label_set_id"
)
_WRITTEN = "'2026-01-01 00:00:00'"
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d+)?$")


def _row(namespace: str, version: int, value: str, *, label: int = 0) -> str:
    """A version of `KEY` under the identity of `KEY_ID`, in `namespace` under `label`."""
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', '{MEMORY_ID}', 'semantic',"
        f" '{value}', '{value.lower() * 64}', {version}, {_WRITTEN}, {_WRITTEN}, {_WRITTEN},"
        f" {label})"
    )


class _Local(LocalCH):
    """A `LocalCH` that answers a time as the naive datetime the server's client answers,
    and keeps each statement it is sent."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append(sql)
        rows = await super().query_all(sql, params, **kw)
        return [{k: _timed(v) for k, v in r.items()} for r in rows]


def _timed(value: Any) -> Any:
    if isinstance(value, str) and _TIME.match(value):
        return datetime.fromisoformat(value)
    return value


def _store(*history: str) -> _Local:
    """`history` in `loom.memory_versions`, and in `loom.memory`, which `FINAL` reduces to
    the newest row under each name."""
    rows = ", ".join(history)
    return _Local(
        ddl("memory_versions"),
        ddl("memory"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {rows}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {rows}",
    )


@pytest.fixture
def served_by(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Installs a store and a label scope for the reads that follow."""

    def install(ch: _Local, label: LabelScope) -> _Local:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return replace(label, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        return ch

    return install


SHARED = _row(NS, V1, "A")
# Another person's kept version above the shared one, and one below a newer shared one.
KEPT_ABOVE = (SHARED, _row(SHADOW, V2, "B", label=KEPT))
KEPT_BELOW = (_row(SHADOW, V1, "B", label=KEPT), _row(NS, V2, "A"))


async def _ladder(ch: _Local, label: LabelScope, served_by: Any) -> tuple[Any, ...]:
    """The identity's versions the ladder lists, as (namespace, version), the identities it
    reads as cut, those the rule's read cuts, and the statements the ladder sent."""
    served_by(ch, label)
    versions, cut = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, states=False
    )
    sent = list(ch.sent)
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    listed = [(v.namespace, v.version) for v in versions[KEY]]
    return listed, cut, read.cut, sent


@pytest.mark.parametrize(
    ("history", "without"),
    [(KEPT_ABOVE, (SHARED,)), (KEPT_BELOW, (_row(NS, V2, "A"),))],
    ids=["kept_above_shared", "kept_below_shared"],
)
async def test_a_reader_reads_the_ladder_as_if_no_kept_version_were_held(
    history: tuple[str, ...], without: tuple[str, ...], served_by: Any
) -> None:
    """Fails when another person's kept version ends the identity's list: above the shared
    version it leaves the identity cut with no version, below it cut after the shared one."""
    with_kept = await _ladder(_store(*history), READER, served_by)
    absent = await _ladder(_store(*without), READER, served_by)
    assert with_kept == absent
    listed, cut, rule_cut, _ = with_kept
    assert len(listed) == 1 and listed[0][0] == NS
    assert cut == rule_cut == set()


async def test_the_holder_reads_the_kept_version_and_the_shared_one_as_one_run(
    served_by: Any,
) -> None:
    """The kept set's person reads both versions, newest first, in one list."""
    listed, cut, rule_cut, _ = await _ladder(_store(*KEPT_ABOVE), HOLDER, served_by)
    assert listed == [(SHADOW, V2), (NS, V1)]
    assert cut == rule_cut == set()


@pytest.mark.parametrize("history", [KEPT_ABOVE, KEPT_BELOW], ids=["kept_above", "kept_below"])
async def test_under_the_postgres_authority_the_kept_head_is_no_head_of_the_identity(
    history: tuple[str, ...], served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the heads beside the ladder are read by the names alone
    (`pg_memory.head_versions_at_keys`, which `tests/integration/` runs on a Postgres) and
    judged by their label fields. Another person's kept head is no head of the identity for
    a reader: the shared head is the one the history must hold, and the identity is neither
    hidden nor cut. Fails when the kept head reads as a hidden head of the identity."""
    ch = served_by(_store(*history), READER)
    heads = await ch.query_all(
        "SELECT namespace, agent, user_id, session_id, memory_key,"
        " toString(memory_id) AS memory_id, version, label_set_id, reach_removed"
        " FROM loom.memory FINAL ORDER BY namespace"
    )

    async def authority(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        assert (org, namespace, list(keys)) == (ORG, NS, [KEY])
        return heads

    monkeypatch.setattr(upstream_reads, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(upstream_reads.pg_memory, "head_versions_at_keys", authority)
    shared = next(int(h["version"]) for h in heads if h["namespace"] == NS)
    assert await upstream_reads.pg_head_versions(ORG, NS, [KEY], scope=WHOLE_NAMESPACE) == (
        {KEY_ID: (MEMORY_ID, shared)},
        set(),
    )
    read = await upstream.read_keys(ORG, NS, [KEY], scope=WHOLE_NAMESPACE)
    assert read.cut == set()
    assert upstream.lagging_ids(read.versions, read.heads) == set()
