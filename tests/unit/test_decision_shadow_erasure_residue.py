"""The rows an erasure-cause decision purge of the namespace's name alone (one a build N-1
replica ran, or one that ran before the purge took both names) left in the namespace's
derived shadow (docs/architecture/decision-lineage.md, "Residue in the derived shadow").

Such a purge deleted every edge of the key and wrote no address-less `deleted` row, so
the key has no edge at all, as a decision whose edges the cascade dropped with no privacy
cause, which stays. The lineage worker's residue pass reads three records of such a
purge, on clickhouse-local: a completed speaker erasure's `decision` item, whose saga
purged every version and copy, frozen ones included, a speaker erasure's wait row for a
held document, and the cascade's `decision.cascade` audit row of its purge under the
erasure cause. A key written since, and one an erasure still running or an audit under
another cause names, stay; a key whose head there is a move's tombstone is judged where
the memory lives on."""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core import ch as ch_mod
from server.core import pg
from server.core.ch_params import FIELD_BYTES
from server.core.hashing import sha256_value
from server.erasure.app import ledger_reads
from server.erasure.app.ledger_reads import Erased
from server.erasure.domain.ledger_sql import LIVE_LEDGER_DAYS
from server.erasure.store import ledger, speaker_items
from server.erasure.store.speaker_items import key_text
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_cascade as dc
from server.memory.app import (
    decision_cascade_acts,
    decision_lineage,
    decision_purge,
    decision_residue,
    past_time,
)
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import CASCADE_ACTOR, EXTRACTOR_AGENT
from server.memory.store import decision_sources
from server.memory.store.decision_sources import HereHistory
from server.memory.store.rows import build_first_version_row
from server.observability import audit
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, ddl_less_vector_codec
from tests.unit.test_decision_shadow_residue import (
    CONTENT_AUTHORS_OF,
    KEPT,
    M1,
    M2,
    M3,
    M4,
    M5,
    MINED,
    MOVED_AT,
    NS,
    OLD,
    ORG,
    SHADOW,
    WRITTEN,
    _edge,
    _erase_recorded,
    _Pass,
    _version,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

E1 = "00000000-0000-0000-0000-0000000000e1"
E2 = "00000000-0000-0000-0000-0000000000e2"
E3 = "00000000-0000-0000-0000-0000000000e3"
# A request a day ago, inside the 90 days the ledger and the items keep it; its
# decisions step started ten minutes later, and it completed an hour after the request.
REQUESTED = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0, tzinfo=None)
STARTED = REQUESTED + timedelta(minutes=10)
# A late extraction the saga recorded, and purged, after its decisions step started.
LATE = STARTED + timedelta(minutes=30)
COMPLETED = REQUESTED + timedelta(hours=1)
# a worker's version of a decision, neither the extractor's nor a person's
WORKER = "worker:consolidate"


def _ns(at: datetime) -> int:
    return int(at.replace(tzinfo=UTC).timestamp()) * 10**9


# a version under the namespace's name written after the saga's purge
SINCE = _ns(COMPLETED) + 1


EVIDENCE = (
    ddl("speaker_erasure_items"),
    ddl("erasure_requests"),
    ddl("erasure_hold_waits"),
    ddl("audit_log"),
)
# A person's version of the row, such as a restore's, which no edge records once the
# erasure's purge deleted them.
PERSON = "human:user:u-1"


def _key(memory_key: str) -> str:
    return key_text((NS, EXTRACTOR_AGENT, "-", "-", memory_key))


def _item(
    erasure_id: str, memory_key: str, *, kind: str = "decision", at: datetime = STARTED
) -> str:
    """The saga's write-ahead item of a decision it purges (`speaker_items.decision_item`),
    recorded in ClickHouse at `at`."""
    return (
        "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, value,"
        f" requested_at, version) VALUES ('{ORG}', '{erasure_id}', '{kind}', '{NS}',"
        f" '{_key(memory_key)}', '', '{REQUESTED:%Y-%m-%d %H:%M:%S}', {_ns(at)})"
    )


def _wait(
    erasure_id: str,
    memory_keys: Sequence[str],
    *,
    at: datetime = COMPLETED,
    scope_type: str = "speaker",
    state: str = "done",
) -> str:
    """A speaker erasure's wait row for a held document whose release purged
    `memory_keys`, written last at `at` (`hold_waits.note_decision_keys`)."""
    keys = ", ".join(f"'{_key(k)}'" for k in memory_keys)
    return (
        "INSERT INTO loom.erasure_hold_waits (org, namespace, erasure_id, source_uri,"
        " scope_type, hold_ids, state, decision_keys, version) VALUES"
        f" ('{ORG}', '{NS}', '{erasure_id}', 'docs/a.md', '{scope_type}', [1], '{state}',"
        f" [{keys}], {_ns(at)})"
    )


def _ledger(
    erasure_id: str,
    *,
    status: str = "completed",
    scope_type: str = "speaker",
    started: str | None = STARTED.isoformat(timespec="milliseconds"),
    requested: datetime = REQUESTED,
) -> str:
    """ClickHouse's ledger row of an erasure requested at `requested`, its `detail` as the
    saga saves it, with the decisions step's start (`started`, the store's clock as the
    saga writes it; None: a build before the step recorded it)."""
    at = f"'{COMPLETED:%Y-%m-%d %H:%M:%S}'" if status == "completed" else "NULL"
    detail = json.dumps({} if started is None else {"decisions_started_at": started})
    return (
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
        f" status, requested_at, completed_at, detail, version) VALUES ('{erasure_id}',"
        f" '{ORG}', '{scope_type}', '', '', '{status}', '{requested:%Y-%m-%d %H:%M:%S}', {at},"
        f" '{detail}', 1)"
    )


def _cascade_audit(
    memory_id: str, *, cause: str = "erasure", action: str = "deleted", at: datetime = COMPLETED
) -> str:
    """The audit row the cascade writes for a key its purge confirmed
    (`decision_cascade_acts.Batch.audit`) at `at`, built by the audit's own row builder."""
    subject = {
        "memory_id": memory_id,
        "action": action,
        "reason": f"source_removed:{cause}",
        "cause": cause,
        "address_sha256": "0" * 64,
        "doc_namespace": "docs",
        "pass_id": "p1",
    }
    row = audit.audit_row("decision.cascade", ORG, NS, CASCADE_ACTOR, subject, request_id="", ts=at)
    text = str(row["subject"]).replace("\\", "\\\\").replace("'", "\\'")
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id)"
        f" VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'decision.cascade', '{ORG}', '{NS}',"
        f" '{CASCADE_ACTOR}', '{text}', '')"
    )


def _world(monkeypatch: pytest.MonkeyPatch, *rows: str, records: Sequence[str] = ()) -> _Pass:
    """The residue pass over the shadow's versions `rows`, with no edge unless `rows` holds
    one, and the erasure records `records`."""
    world = _Pass(monkeypatch, *rows)
    world.local.setup += [*EVIDENCE, *records]
    return world


def _subjects(world: _Pass) -> list[tuple[str, str, str]]:
    return [(s["memory_id"], s["action"], s["reason"]) for s in world.audited]


async def test_a_pass_takes_whole_the_rows_of_a_decision_a_completed_speaker_erasure_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saga recorded the decision for its purge, then purged it under the namespace's
    name alone and deleted every edge; a person had pinned its row in the shadow. Fails
    when the pass leaves the key (no edge reads `deleted`, so the row stays served to the
    shadow's readers and may quote the erased person, and the person's next erasure,
    which starts from edges, never finds it), when it keeps the pinned row (the erasure
    asked for every version and copy, frozen ones included), or when the turn does not
    confirm the key it took, so the next reads its page again."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1),
        records=[_item(E1, "decision:k1"), _ledger(E1)],
    )
    world.head("decision:k1", M1, pinned=True)
    counts = await world.run()
    assert world.purged == [["decision:k1"]]
    assert world.held == [{"decision:k1": OLD}]
    assert world.author_reads == [] and world.redacted == []
    assert _subjects(world) == [(M1, "deleted", "source_removed:erasure")]
    assert counts["deleted"] == 1
    # The purge confirmed the key: no key is left, so the next turn waits.
    await world.run()
    assert world.pages == [""] and world.failures == []


async def test_a_pass_takes_the_rows_of_a_decision_the_cascade_purged_for_an_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure removed the document; the cascade purged the decision mined from it
    under the erasure cause, the namespace's name alone, and audited it. No one stands
    behind its row in the shadow. Fails when the pass leaves it."""
    world = _world(
        monkeypatch,
        _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR),
        records=[_cascade_audit(M2)],
    )
    world.head("decision:k2", M2)
    counts = await world.run()
    assert world.purged == [["decision:k2"]]
    assert world.author_reads == [["decision:k2"]]
    assert _subjects(world) == [(M2, "deleted", "source_removed:erasure")]
    assert counts["deleted"] == 1


async def test_under_the_cascade_s_record_a_row_a_person_stands_behind_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cascade's purge confirmed and audited three keys whose rows in the shadow are
    served: one a person pinned, one a person restored (its `kept` edge, which said so,
    went with the purge; its version stays), and one whose author is not read. A fourth's
    row is a tombstone whose history a person wrote in. Fails when the pinned or the
    restored row is purged (the cascade keeps such a row), when either keeps the texts
    the extractor wrote in its history (a keep under a privacy cause redacts them), when
    the row whose author is not read is purged rather than left (the frozen rule is never
    guessed), or when the tombstone stays."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR, sha=KEPT),
        _version("decision:k2", M2, version=OLD - 2, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k2", M2, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=KEPT),
        _version("decision:k2", M2, actor=PERSON, sha=KEPT),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
        _version("decision:k4", M4, version=OLD - 1, actor=PERSON),
        _version("decision:k4", M4, actor=SYNC_WORKER_ACTOR),
        records=[_cascade_audit(m) for m in (M1, M2, M3, M4)],
    )
    world.head("decision:k1", M1, pinned=True, content_sha256=KEPT, value="Decided pin.")
    world.head("decision:k2", M2, content_sha256=KEPT, value="Decided pin.")
    world.head("decision:k3", M3)
    world.authors.pop("decision:k3")
    world.head("decision:k4", M4, tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC))
    await world.run()
    assert world.purged == [["decision:k4"]]
    assert sorted(world.redacted) == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 1]),
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k2"), [OLD - 2]),
    ]
    assert _subjects(world) == [(M4, "deleted", "source_removed:erasure")]
    assert "decision:k1" in world.heads and "decision:k2" in world.heads


@pytest.mark.parametrize(
    "records",
    [
        pytest.param([], id="no record"),
        pytest.param([_item(E2, "decision:k1"), _ledger(E2, status="in_progress")], id="running"),
        pytest.param([_item(E1, "decision:k1"), _ledger(E1, scope_type="user_id")], id="user"),
        pytest.param([_item(E1, "decision:k1", kind="decision_found"), _ledger(E1)], id="found"),
        pytest.param([_cascade_audit(M1, cause="retention")], id="another cause"),
        pytest.param([_cascade_audit(M1, action="kept")], id="kept"),
    ],
)
async def test_a_key_no_completed_erasure_purged_stays(
    monkeypatch: pytest.MonkeyPatch, records: list[str]
) -> None:
    """A decision with no edge and no record of an erasure's purge (its edges went with no
    privacy cause), one an erasure still running recorded (its own purge is not done),
    one another scope's erasure or a found item names, and one the cascade audited under
    another cause or kept. Fails when the pass takes any (its row stays served, as the
    cascade left it), or when a read of the records fails, which the leg notes and the
    pass would otherwise read as nothing found."""
    world = _world(monkeypatch, _version("decision:k1", M1), records=records)
    world.head("decision:k1", M1)
    counts = await world.run()
    assert world.purged == [] and world.audited == [] and world.redacted == []
    assert counts["deleted"] == 0 and world.failures == []


@pytest.mark.parametrize(
    ("records", "since"),
    [
        pytest.param([_item(E1, "decision:k1"), _ledger(E1)], STARTED, id="saga"),
        pytest.param(
            [_item(E1, "decision:k1", at=REQUESTED), _ledger(E1, started=None)],
            REQUESTED,
            id="saga, no start",
        ),
        pytest.param(
            [_item(E1, "decision:k1", at=LATE), _ledger(E1)], LATE, id="saga, late extraction"
        ),
        pytest.param([_wait(E1, ["decision:k1"])], COMPLETED, id="wait row"),
        pytest.param([_cascade_audit(M1)], COMPLETED, id="cascade"),
    ],
)
async def test_a_key_written_since_its_record_stays(
    monkeypatch: pytest.MonkeyPatch, records: list[str], since: datetime
) -> None:
    """The key's newest version in the shadow was written a second after the saga recorded
    it and its decisions step started (before the erasure completed), after the request
    where its ledger row records no start and the item is no later, after the saga
    recorded a late extraction, after a wait row's newest write, or after the cascade
    audited its purge: a write the purge may never have seen. Fails when the pass takes
    it, or when a read of the records fails."""
    version = _ns(since) + 10**9
    world = _world(monkeypatch, _version("decision:k1", M1, version=version), records=records)
    world.head("decision:k1", M1, version=version)
    await world.run()
    assert world.purged == [] and world.audited == [] and world.failures == []


async def test_of_several_erasures_that_recorded_a_key_the_latest_step_start_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two completed speaker erasures recorded the key: the first's decisions step started
    before its newest version in the shadow was written, the second's after it. Fails when
    the pass bounds the key by the first (the earliest), which leaves a row the second
    erasure's purge saw."""
    second = (STARTED + timedelta(minutes=20)).isoformat(timespec="milliseconds")
    version = _ns(STARTED) + 10**9
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=version),
        records=[
            _item(E1, "decision:k1"),
            _ledger(E1),
            _item(E2, "decision:k1"),
            _ledger(E2, started=second),
        ],
    )
    world.head("decision:k1", M1, version=version)
    await world.run()
    assert world.purged == [["decision:k1"]] and world.failures == []


async def test_a_late_extraction_the_saga_recorded_after_its_step_started_is_taken_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saga found a decision mined after its decisions step started (a late
    extraction, `speaker_decisions.late_edges`), recorded it half an hour after the start
    and purged it whole under the namespace's name alone; a person pinned its copy in the
    shadow, written a second after the start. Fails when the pass bounds the key by the
    step's start alone, which leaves the copy the saga's purge took."""
    version = _ns(STARTED) + 10**9
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=version),
        records=[_item(E1, "decision:k1", at=LATE), _ledger(E1)],
    )
    world.head("decision:k1", M1, version=version, pinned=True)
    await world.run()
    assert world.purged == [["decision:k1"]] and world.failures == []
    assert _subjects(world) == [(M1, "deleted", "source_removed:erasure")]


async def test_under_postgres_a_late_extraction_is_judged_as_a_privacy_cause_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, where a build before this one stamped an item it wrote
    back to ClickHouse at that read: the saga recorded k1 and k2, mined after its
    decisions step started, half an hour after the start, and k3 at the start. k3's copy,
    older than the start, pinned, goes whole; k1's and k2's, a second after the start, are
    judged as a privacy cause's: k1's, with nothing freezing it, goes, and k2's, pinned,
    stays. Fails when the pass bounds every key by the step's start alone, which leaves
    k1's copy served, or takes k2's pinned copy whole by a time that may follow the
    purge."""
    version = _ns(STARTED) + 10**9
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=version),
        _version("decision:k2", M2, version=version),
        _version("decision:k3", M3),
        records=[
            _item(E1, "decision:k1", at=LATE),
            _item(E1, "decision:k2", at=LATE),
            _item(E1, "decision:k3"),
            _ledger(E1),
        ],
    )
    world.head("decision:k1", M1, version=version)
    world.head("decision:k2", M2, version=version, pinned=True)
    world.head("decision:k3", M3, pinned=True)
    deliveries = _Deliveries(monkeypatch, world, [])
    items = [{"eid": E1, "key": _key(f"decision:k{i}")} for i in "123"]

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "erasure_ledger" in sql:
            return [{"eid": E1, "done": True, "requested_s": _ns(REQUESTED) // 10**9}]
        return [r for r in items if r["eid"] in args[1] and r["key"] in args[3]]

    monkeypatch.setattr(pg, "fetch", fetch)
    await world.run()
    assert [sorted(g) for g in world.purged] == [["decision:k1", "decision:k3"]]
    assert deliveries.waits == [_BOTH]
    assert world.failures == [] and sorted(_subjects(world)) == [
        (M1, "deleted", "source_removed:erasure"),
        (M3, "deleted", "source_removed:erasure"),
    ]


async def test_a_wait_row_s_keys_are_judged_as_a_privacy_cause_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker erasure's release of a held document purged k1 and k2 under the
    namespace's name alone and named them on its wait row; a person pinned k2's copy in
    the shadow. A wait row of another scope (a namespace erasure's label reach, whose keys
    are versions and drafts) names k3. Fails when the pass leaves k1 (no other record
    names it), takes the pinned copy (a wait row's newest write may follow its purge, so
    a person's version stays), or takes k3."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR),
        _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
        records=[
            _wait(E1, ["decision:k1", "decision:k2"]),
            _wait(E2, ["decision:k3"], scope_type="namespace"),
        ],
    )
    world.head("decision:k1", M1)
    world.head("decision:k2", M2, pinned=True)
    world.head("decision:k3", M3)
    await world.run()
    assert world.purged == [["decision:k1"]] and world.failures == []
    assert _subjects(world) == [(M1, "deleted", "source_removed:erasure")]
    assert "decision:k2" in world.heads and "decision:k3" in world.heads


async def test_a_key_mined_within_the_settle_window_stays_under_a_later_wait_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor mined k1 into the shadow less than `SETTLE_NS` before the turn, and
    its edge is not written yet; a speaker erasure's wait row names the key, written last
    after that mining (a hold's change follows the release's last purge). Fails when the
    pass reads the erasure's records for a key that new: it judges the row as a privacy
    cause's, no one stands behind it, and purges a mining no erasure asked to delete."""
    mined = time.time_ns() - decision_residue.SETTLE_NS // 2
    written = datetime.now(UTC).replace(microsecond=0, tzinfo=None) + timedelta(seconds=1)
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=mined, actor=SYNC_WORKER_ACTOR),
        records=[_wait(E1, ["decision:k1"], at=written)],
    )
    world.head("decision:k1", M1, version=mined)
    await world.run()
    assert world.purged == [] and world.audited == [] and world.redacted == []
    assert "decision:k1" in world.heads and world.failures == []


async def test_the_records_are_read_a_form_field_s_worth_of_erasure_ids_a_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org with 4,000 completed speaker erasures, the last of which recorded k1: more
    ids than one ClickHouse form field holds (`http_max_field_value_size`), which refuses
    the read, and the residue leg of the org with it, at every pass. Fails when a read of
    the items or of the steps' starts binds a list parameter wider than a field, or when
    the key is not found."""
    ids = [f"00000000-0000-0000-0000-{n:012x}" for n in range(4000)]
    started = STARTED.isoformat(timespec="milliseconds")
    local = LocalCH(
        *EVIDENCE,
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
        " status, requested_at, completed_at, detail, version) SELECT"
        " toUUID(concat('00000000-0000-0000-0000-', leftPad(lower(hex(number)), 12, '0'))),"
        f" '{ORG}', 'speaker', '', '', 'completed', '{REQUESTED:%Y-%m-%d %H:%M:%S}',"
        f" '{COMPLETED:%Y-%m-%d %H:%M:%S}', '{json.dumps({'decisions_started_at': started})}', 1"
        " FROM numbers(4000)",
        _item(ids[-1], "decision:k1"),
    )
    reads = 0
    read = local.query_all

    async def spy(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        nonlocal reads
        reads += 1
        for name, value in (params or {}).items():
            if isinstance(value, list):
                width = len(format_bind_value(value, top_level=False).encode())
                assert width <= FIELD_BYTES, f"{name}: {width} bytes in one form field"
        return await read(sql, params, **kw)

    monkeypatch.setattr(local, "query_all", spy)
    monkeypatch.setattr(ch_mod, "get_client", lambda: local)
    assert await ledger_reads.decisions_erased(ORG, NS, ["decision:k1"]) == {
        "decision:k1": Erased(_ns(STARTED), _ns(STARTED))
    }
    assert len(await ledger.decisions_started(ORG, ids)) == 4000
    assert reads > 3


async def test_an_item_written_back_from_postgres_is_stamped_at_the_request_where_none_is(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a page of a saga's items writes back to ClickHouse the
    items Postgres holds another way: k1 kept with a value ClickHouse holds an older one
    of (its insert failed after Postgres's), k2 only Postgres holds (a ClickHouse restore
    lost it). Fails when k2's copy is stamped at the read, which may follow the saga's
    purge (the lineage worker would then count a version written after that purge as one
    it saw), or when k1's is stamped at the request, older than the value it replaces,
    which `FINAL` then keeps reading. Each copy is read back whole."""
    local = KeptCH(tmp_path, ddl("speaker_erasure_items"))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    old, new = '{"clear":false}', '{"clear":true}'
    await local.insert(
        "loom.speaker_erasure_items",
        [
            {
                "org": ORG,
                "erasure_id": E1,
                "kind": "decision_kept",
                "namespace": NS,
                "key": _key("decision:k1"),
                "value": old,
                "requested_at": REQUESTED,
                "version": _ns(STARTED),
            }
        ],
    )

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return [
            {"namespace": NS, "key": _key("decision:k1"), "value": new},
            {"namespace": NS, "key": _key("decision:k2"), "value": new},
        ]

    async def execute(sql: str, *args: Any) -> None:
        return None

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "execute", execute)
    before = time.time_ns()
    rows = await speaker_items.page(
        ORG, E1, "decision_kept", None, None, 10, requested_at=REQUESTED, ch=local
    )
    read = time.time_ns()
    assert [(r[2], r[3]) for r in rows] == [(_key("decision:k1"), new), (_key("decision:k2"), new)]
    stored = await local.query_all(
        "SELECT org, toString(erasure_id) AS erasure_id, kind, namespace, key, value,"
        " toString(requested_at) AS requested_at, version"
        " FROM loom.speaker_erasure_items FINAL ORDER BY key"
    )
    copy = {
        "org": ORG,
        "erasure_id": E1,
        "kind": "decision_kept",
        "namespace": NS,
        "value": new,
        "requested_at": f"{REQUESTED:%Y-%m-%d %H:%M:%S}",
    }
    assert [{c: v for c, v in r.items() if c != "version"} for r in stored] == [
        copy | {"key": _key("decision:k1")},
        copy | {"key": _key("decision:k2")},
    ]
    assert before <= int(stored[0]["version"]) <= read
    assert int(stored[1]["version"]) == _ns(REQUESTED)


# k2's history in the shadow: a worker's text, then the extractor's, which the move's
# tombstone carries; every text of it but the row's own under a saga's record, the
# extractor's alone under the cascade's
_K2_SHADOW = (
    _version("decision:k2", M2, version=OLD - 2, actor=WORKER, sha=WRITTEN),
    _version("decision:k2", M2, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=MINED),
    _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR, sha=MINED),
)


@pytest.mark.parametrize(
    ("records", "shadow_redacted"),
    [
        pytest.param(
            [*(_item(E1, f"decision:k{i}") for i in "123"), _ledger(E1)],
            [OLD - 2, OLD - 1, OLD],
            id="saga",
        ),
        pytest.param([_cascade_audit(m) for m in (M1, M2, M3)], [OLD - 1, OLD], id="cascade"),
    ],
)
async def test_a_move_s_tombstone_is_judged_where_the_memory_lives_on(
    monkeypatch: pytest.MonkeyPatch, records: list[str], shadow_redacted: list[int]
) -> None:
    """Keys whose head in the shadow is a move's tombstone, older than the purge of the
    namespace's name alone. That name holds no row of k1's memory: the purge took it there
    after the move, and the tombstone goes with the history under it. It holds a row with
    the memory id of k2, pinned, which a person wrote a version of there, and of k3, with
    nothing freezing it, whose one version there the extractor wrote, both written after
    the purge, which took every version there. k2 stays, a speaker erasure's record too,
    read as restored, so its author is not read, and k3 goes with the key's rows under both
    names. k2's history loses the extractor's text under both names, in place, and in the
    shadow, where a saga's record asked for every version, every text but the row's own
    too. Fails when the pass leaves k1's tombstone (the decision's text stays in the
    shadow's history), takes k2 whole (a row a person stands behind, written since the
    erasure), leaves a text of k2 in the shadow a saga's purge asked for, or purges k2's
    rows there, after which no key leads the pass back to k2's row."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1),
        *_K2_SHADOW,
        _version("decision:k2", M2, namespace=NS, version=SINCE, actor=PERSON, sha=MINED),
        _version("decision:k3", M3),
        _version("decision:k3", M3, namespace=NS, version=SINCE, actor=SYNC_WORKER_ACTOR),
        records=records,
    )
    world.head("decision:k1", M1, tombstoned_at=MOVED_AT, source_trace=SUPERSEDED_TRACE)
    world.moved_here(
        "decision:k2", M2, pinned=True, content_sha256=KEPT, value="Decided pin."
    ).version = SINCE + 1
    world.moved_here("decision:k3", M3).version = SINCE
    await world.run()
    assert world.purged == [["decision:k1"]]
    assert world.purged_both == [(["decision:k3"], "erasure", {"decision:k3": SINCE})]
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k2"), shadow_redacted),
        ((NS, EXTRACTOR_AGENT, "-", "-", "decision:k2"), [SINCE]),
    ]
    assert world.author_reads == [["decision:k3"]]
    assert sorted(s["memory_id"] for s in world.audited) == [M1, M3]
    assert set(world.here) == {"decision:k2"} and world.failures == []


# A saga's record of k1, and k1's history in the shadow before it: a person's text, then
# the extractor's, which the tombstone of a move under the namespace's name carries
_SAGA_K1 = (
    _item(E1, "decision:k1"),
    _ledger(E1),
    _version("decision:k1", M1, version=OLD - 2, actor=PERSON, sha=WRITTEN),
    _version("decision:k1", M1, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=MINED),
    _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR, sha=MINED),
)
# a text written under the namespace's name after the saga, neither the extractor's
# nor the row's own
OTHER = "d" * 64


def _whole_living_on(
    monkeypatch: pytest.MonkeyPatch, *here: str, sha: str, actor: str = PERSON, pinned: bool = True
) -> _Pass:
    """k1 of `_SAGA_K1`, whose memory `actor` brought back under the namespace's name after
    the saga (the saga's purge took every version there), as a namespace's restore of a
    snapshot taken before it does, keeping the memory id, then wrote the texts `here`
    there, one version each from SINCE on; the row holds `sha`, written by `actor`, pinned
    or not, and its authors are read from the history on clickhouse-local."""
    rows = [
        _version("decision:k1", M1, namespace=NS, version=SINCE + i, actor=actor, sha=text)
        for i, text in enumerate(here)
    ]
    world = _world(monkeypatch, records=[*_SAGA_K1, *rows])
    monkeypatch.setattr(decision_lineage, "content_authors_of", CONTENT_AUTHORS_OF)
    row = world.moved_here(
        "decision:k1", M1, pinned=pinned, content_sha256=sha, value="Decided pin."
    )
    row.version, row.actor = SINCE + len(here) - 1, actor
    return world


async def test_a_row_a_person_brought_back_after_a_saga_took_its_key_whole_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole; a person then brought its memory back under the namespace's
    name with the extractor's text, wrote another text there and reverted it. Nothing
    freezes the row. The turn keeps it, as a row a person brought back, and the key's
    history in the shadow loses every text it holds, the person's and the row's own too,
    in place, while the person's text under the namespace's name stays; the next walk
    keeps it again. Fails when the pass takes the row (no edge records the restore, and the
    row's author, read from the shadow first, is the extractor), when a text the saga
    asked for stays readable in the shadow, or when the person's text is redacted."""
    world = _whole_living_on(monkeypatch, MINED, OTHER, MINED, sha=MINED, pinned=False)
    await world.run()
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2, OLD - 1, OLD])
    ]
    assert world.author_reads == [] and "decision:k1" in world.here
    assert world.pages == ["", ""] and world.failures == []


async def test_a_row_living_on_that_a_saga_took_whole_is_judged_again_once_its_pin_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole; its memory is back under the namespace's name, where only a
    worker wrote its versions: the extractor's text, another, then the extractor's again
    twice. No person's version there marks it restored. The row is pinned: the turn keeps
    it, and the key's history in the shadow loses every text it holds, the person's and
    the row's own too, in place, while the worker's text under the namespace's name, which
    the extractor never wrote, stays. Then the pin is removed, and the next turn, which
    reads the row's author from the shadow's history, takes the row with the key's rows
    under both names. Fails when a text the saga asked for stays readable in the shadow,
    when the worker's text is redacted, or when the shadow's rows are purged while the row
    stays: the shadow's history is what leads the pass to the key, so the row would stay
    served once nothing keeps it."""
    world = _whole_living_on(monkeypatch, MINED, OTHER, MINED, MINED, sha=MINED, actor=WORKER)
    await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2, OLD - 1, OLD])
    ]
    world.here["decision:k1"].pinned = False
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    counts = await world.run()
    assert world.purged_both == [(["decision:k1"], "erasure", {"decision:k1": SINCE + 3})]
    assert _subjects(world) == [(M1, "deleted", "source_removed:erasure")]
    assert counts["deleted"] == 1 and world.here == {} and len(world.redacted) == 1


async def test_a_version_written_in_the_shadow_after_the_turn_judged_a_whole_key_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole; a person brought its memory back under the namespace's name,
    so the turn keeps the row, and the key's history in the shadow loses every text the
    saga asked for. After the turn judged the key and before its redaction, the person
    moves the memory back into the shadow and edits it there: two versions no erasure asked
    for, the first no longer the head. Fails when the redaction reads past the version of
    the head the page read (the person's texts are redacted), or when its read after the
    redaction does (the key is left, and the next turn reads the page again)."""
    world = _whole_living_on(monkeypatch, MINED, OTHER, MINED, sha=MINED, pinned=False)
    settle = decision_cascade_acts.settle_in_shadow
    moved_back = time.time_ns()

    async def moved_back_and_edited(**kw: Any) -> Any:
        world.local.setup += [
            _version("decision:k1", M1, version=moved_back, actor=PERSON, sha=OTHER),
            _version("decision:k1", M1, version=moved_back + 1, actor=PERSON, sha=KEPT),
        ]
        head = world.head("decision:k1", M1, content_sha256=KEPT)
        head.version, head.actor = moved_back + 1, PERSON
        return await settle(**kw)

    monkeypatch.setattr(decision_cascade_acts, "settle_in_shadow", moved_back_and_edited)
    await world.run()
    await world.run()
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2, OLD - 1, OLD])
    ]
    kept = await world.local.query_all(
        "SELECT version FROM loom.memory_versions WHERE namespace = {ns:String}"
        " AND redacted_at IS NULL ORDER BY version",
        {"ns": SHADOW},
    )
    assert [r["version"] for r in kept] == [moved_back, moved_back + 1]
    assert world.pages == [""] and world.purged == [] and world.purged_both == []
    assert world.failures == []


async def test_a_redaction_left_under_the_namespace_s_name_is_made_at_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """k1, whose row a person brought back, edited to a text of their own and pinned, so
    the extractor's text the restore carried is redacted under the namespace's name;
    that redaction is left at the first turn (a version not in ClickHouse's history yet).
    Fails when the turn purges the key's rows in the shadow: the extractor's texts the
    redaction matches live in that history alone, so no later turn finds the version under
    the namespace's name, which keeps the text for good; or when the next turn does not
    redact it."""
    world = _whole_living_on(monkeypatch, MINED, KEPT, KEPT, sha=KEPT)
    redact = decision_purge._redact_versions
    held_back: list[Any] = []

    async def redact_once_left(org: str, key: Any, versions: Any, **kw: Any) -> Any:
        if key[0] == NS and not held_back:
            held_back.append(sorted(versions))
            return decision_purge._Redacted(0, 0)
        return await redact(org, key, versions, **kw)

    monkeypatch.setattr(decision_purge, "_redact_versions", redact_once_left)
    await world.run()
    assert held_back == [[SINCE]] and world.purged == [] and world.purged_both == []
    await world.run()
    assert world.pages == ["", ""]
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2, OLD - 1, OLD]),
        ((NS, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [SINCE]),
    ]
    assert world.purged == [] and world.purged_both == [] and world.audited == []


def _on_a_trailing_replica(
    monkeypatch: pytest.MonkeyPatch, world: _Pass, fresh: Sequence[str]
) -> None:
    """`world`'s reads not at sequential consistency answered as by a replica that trails,
    which holds none of the statements `fresh` yet (a replica fetches parts in no fixed
    order)."""
    local, read = world.local, world.local.query_all

    async def trailing(sql: str, params: Any = None, **kw: Any) -> Any:
        if ch_mod.sequential_reads_active():
            return await read(sql, params, **kw)
        setup = local.setup
        local.setup = [st for st in setup if st not in fresh]
        try:
            return await read(sql, params, **kw)
        finally:
            local.setup = setup

    monkeypatch.setattr(local, "query_all", trailing)


async def test_a_row_a_person_brought_back_seconds_before_the_turn_stays_on_a_trailing_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole; a person brought its memory back under the namespace's name
    seconds before the turn, with the extractor's text, and wrote another text there,
    which a worker then reverted, writing the row. Nothing freezes the row. A replica that
    trails holds the worker's version but not yet the person's (a replica fetches parts in
    no fixed order), so a read of them not at sequential consistency misses them, as the
    row's own read (`_heads_here`) does not. Fails when the pass reads the history under
    the namespace's name off such a replica: it finds the row's version and no person's,
    reads the row's author from the shadow, the extractor, and takes the row a person
    brought back."""
    world = _whole_living_on(monkeypatch, MINED, OTHER, sha=MINED, pinned=False)
    fresh = [
        st
        for st in world.local.setup
        if st.startswith("INSERT INTO loom.memory_versions") and f"'{NS}'" in st
    ]
    world.local.setup.append(
        _version("decision:k1", M1, namespace=NS, version=SINCE + 2, actor=WORKER, sha=MINED)
    )
    row = world.here["decision:k1"]
    row.version, row.actor = SINCE + 2, WORKER
    _on_a_trailing_replica(monkeypatch, world, fresh)
    await world.run()
    assert len(fresh) == 2
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.author_reads == [] and "decision:k1" in world.here
    assert world.failures == []


@pytest.mark.parametrize(("age_days", "taken"), [(40, True), (10, False)])
async def test_a_row_whose_history_the_retention_window_removed_is_judged_by_what_is_left(
    monkeypatch: pytest.MonkeyPatch, age_days: int, taken: bool
) -> None:
    """A saga took k1 whole, and its memory lives on under the namespace's name, in a row
    the extractor wrote, nothing freezing it, first written `age_days` ago; the history
    there holds none of its versions, and the memory retention window is 30 days. Past the
    window, which removed the versions while the row's own expiry keeps it, the row is
    judged by its writer and the shadow's history, and goes with the key's rows under both
    names; within it, a history that lacks the row's version holds the key. Fails when the
    pass holds a key whose versions the window removed, which no walk would ever judge, or
    judges one whose history should hold its version."""
    world = _whole_living_on(monkeypatch, sha=MINED, actor=SYNC_WORKER_ACTOR, pinned=False)
    world.here["decision:k1"].created_at = datetime.now(UTC) - timedelta(days=age_days)
    _window_of_30_days(monkeypatch)
    counts = await world.run()
    assert [names for names, _cause, _held in world.purged_both] == (
        [["decision:k1"]] if taken else []
    )
    assert counts["residue_waiting"] == (0 if taken else 1) and world.failures == []


def _window_of_30_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory retention window of 30 days on the namespace."""

    async def window_days(org: str, namespace: str) -> int:
        assert (org, namespace) == (ORG, NS)
        return 30

    monkeypatch.setattr(past_time, "window_days", window_days)


async def test_a_row_a_worker_wrote_over_a_restore_the_retention_window_removed_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole; a person's restore of a snapshot brought its memory back under
    the namespace's name with the snapshot's `created_at`, 40 days ago, and a worker then
    wrote the row, which keeps it. The memory retention window, 30 days, removed both
    versions there while the row's own expiry keeps it, so the history there holds none.
    The turn keeps the row as restored, and the key's history in the shadow loses every
    text. Fails when the pass judges the row by its writer and the shadow's history: the
    worker is no person, the text's author read from the shadow is the extractor, and the
    row a person brought back goes with the key's rows under both names."""
    world = _whole_living_on(monkeypatch, sha=MINED, actor=WORKER, pinned=False)
    world.here["decision:k1"].created_at = datetime.now(UTC) - timedelta(days=40)
    _window_of_30_days(monkeypatch)
    counts = await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == _KEPT_K1 and counts["residue_waiting"] == 0
    assert "decision:k1" in world.here and world.failures == []


async def test_a_row_mined_again_after_the_page_s_read_is_held_with_its_new_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole, and its memory lives on under the namespace's name. The
    extractor mines the decision again there, writing its row before the page's read,
    within `SETTLE_NS`, and its standing edge after it, which the page did not see. Fails
    when the turn judges that row, whose author is the extractor's, and purges it with the
    key's rows under both names under the erasure cause, whose confirm deletes the new
    edge: no erasure asked for either. The turn holds the key, counted, and the next walk
    reads it again, finds the edge and leaves the key to the cascade."""
    world = _whole_living_on(monkeypatch, MINED, sha=MINED, actor=SYNC_WORKER_ACTOR, pinned=False)
    # the world's read of the rows under the namespace's name
    rows_here = decision_residue.memory_rows_by_identity_keys  # type: ignore[attr-defined]

    async def mined_again(identities: Any, **kw: Any) -> Any:
        mined = world.here["decision:k1"].version = time.time_ns() - decision_residue.SETTLE_NS // 2
        world.local.setup += [
            _version(
                "decision:k1", M1, namespace=NS, version=mined, actor=SYNC_WORKER_ACTOR, sha=MINED
            ),
            _edge("decision:k1", M1, state="live", uri="docs/b.md"),
        ]
        return await rows_here(identities, **kw)

    monkeypatch.setattr(decision_residue, "memory_rows_by_identity_keys", mined_again)
    counts = await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert counts["residue_waiting"] == 1
    monkeypatch.setattr(decision_residue, "memory_rows_by_identity_keys", rows_here)
    await _next_walk(world)
    assert world.pages == ["", ""] and world.purged_both == [] and world.failures == []
    edges = await world.local.query_all("SELECT memory_key, state FROM loom.decision_sources")
    assert [(e["memory_key"], e["state"]) for e in edges] == [("decision:k1", "live")]
    assert "decision:k1" in world.here


class _Deliveries:
    """The memory rows the Postgres authority committed that ClickHouse's history does not
    hold yet (`owed`, statements on clickhouse-local), and the wait at the delivery barrier
    of the namespace's name and its shadow (`pg_validation.admit_review_rows`) a turn
    makes: it publishes them, or refuses while one is `parked`. With `sends` False the
    wait passes and they stay owed. `waits`: the names each wait was for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, world: _Pass, owed: list[str]) -> None:
        self.world, self.owed = world, owed
        self.parked, self.sends = False, True
        self.waits: list[list[str]] = []
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_validation, "admit_review_rows", self.admit_review_rows)

    async def admit_review_rows(self, org: str, namespaces: Sequence[str], **kw: Any) -> bool:
        assert org == ORG and "scope" not in kw  # every revision: the pass has no caller
        self.waits.append(list(namespaces))
        if self.parked:
            raise ProjectionBehindError("A memory delivery is parked.")
        if self.sends:
            self.world.local.setup += self.owed
            self.owed = []
        return False


def _restored_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    *,
    first: str = PERSON,
    owed: Sequence[int] = (0, 1),
) -> tuple[_Pass, _Deliveries]:
    """Under the Postgres authority: k1 of `_SAGA_K1`, whose memory `first`, a person
    unless named, brought back under the namespace's name after the saga took it whole, a
    version at SINCE, then a version by `actor` at SINCE + 1, the row in Postgres, nothing
    freezing it. The versions `owed` names (by position) are not in ClickHouse's history
    there yet."""
    versions = [
        _version("decision:k1", M1, namespace=NS, version=SINCE, actor=first, sha=MINED),
        _version("decision:k1", M1, namespace=NS, version=SINCE + 1, actor=actor, sha=MINED),
    ]
    held = [v for i, v in enumerate(versions) if i in owed]
    world = _world(monkeypatch, records=[*_SAGA_K1, *(v for v in versions if v not in held)])
    monkeypatch.setattr(decision_lineage, "content_authors_of", CONTENT_AUTHORS_OF)
    row = world.moved_here("decision:k1", M1, content_sha256=MINED, value="Decided.")
    row.version, row.actor = SINCE + 1, actor
    _saga_in_postgres(monkeypatch)
    return world, _Deliveries(monkeypatch, world, held)


def _saga_in_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Postgres's ledger and its copy of the items hold the saga of `_SAGA_K1`."""
    items = [{"eid": E1, "key": _key("decision:k1")}]

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "erasure_ledger" in sql:
            return [{"eid": E1, "done": True, "requested_s": _ns(REQUESTED) // 10**9}]
        return [r for r in items if r["eid"] in args[1] and r["key"] in args[3]]

    monkeypatch.setattr(pg, "fetch", fetch)


# What the turn keeps of k1 of `_restored_under_postgres`: every version in the shadow
# redacted, a saga having taken the key whole
_KEPT_K1 = [((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2, OLD - 1, OLD])]
# the names the turn's wait for publication is for
_BOTH = [NS, SHADOW]


def _holds(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines the turns logged for the keys they held for the next walk, at most one a
    turn."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == decision_residue.__name__ and "for the next walk" in r.getMessage()
    ]


def _holds_line(*, behind: int = 0, settling: int = 0, unpublished: int = 0) -> str:
    return (
        f"decision residue: {ORG}/{NS} holds keys for the next walk: {behind} at another"
        f" version than the page read, {settling} written within the settle window,"
        f" {unpublished} left unread by a refused wait"
    )


async def _next_walk(world: _Pass) -> Counter[str]:
    """A turn with no walk owed reads no page; the next walk, at the forced interval,
    reads the shadow's first page again."""
    pages = list(world.pages)
    await world.run()
    assert world.pages == pages
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    return await world.run()


async def test_under_postgres_a_row_a_person_brought_back_before_its_publication_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restore's row, the person's, is in Postgres, and its delivery to ClickHouse is
    parked, so the history under the namespace's name holds none of its versions. Fails
    when the pass reads the row as no person's, reads its author from the shadow, the
    extractor, and purges it; or when it holds it rather than keeps it, its history in the
    shadow left unredacted: the row's own writer is a person, and no wait is needed."""
    world, deliveries = _restored_under_postgres(monkeypatch, PERSON)
    deliveries.parked = True
    await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == _KEPT_K1 and deliveries.waits == []
    assert world.author_reads == [] and "decision:k1" in world.here and world.failures == []


async def test_under_postgres_a_worker_s_row_over_a_restore_is_judged_once_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker wrote the row over the person's restore, and ClickHouse's history under the
    namespace's name holds neither version. The turn waits at the delivery barrier of both
    names, which publishes both versions, then reads the person's version and keeps the
    row. Fails when the turn makes no such wait: the history then lacks the row's version,
    and the key is held rather than judged."""
    world, deliveries = _restored_under_postgres(monkeypatch, WORKER)
    await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == _KEPT_K1 and deliveries.waits == [_BOTH]
    assert "decision:k1" in world.here and world.failures == []


async def test_under_postgres_a_history_that_lacks_the_row_s_version_holds_the_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Workers alone wrote the row under the namespace's name, and ClickHouse's history
    there holds their older version, not the row's, though the wait passed. The turn holds
    the key, counted, and the walk goes on: the next turn reads no page. Once the version
    is published, the next walk judges the row, which no one stands behind, and takes it
    with the key's rows under both names. Fails when the pass judges the row by the history
    it has, when the held key holds the walk on the shadow's last page, or when the turn
    does not log the key it held."""
    caplog.set_level(logging.INFO, logger=decision_residue.__name__)
    world, deliveries = _restored_under_postgres(monkeypatch, WORKER, first=WORKER, owed=(1,))
    deliveries.sends = False
    counts = await world.run()
    assert world.purged == [] and world.purged_both == [] and world.redacted == []
    assert counts["residue_waiting"] == 1 and deliveries.waits == [_BOTH]
    assert _holds(caplog) == [_holds_line(behind=1)]
    deliveries.sends = True
    counts = await _next_walk(world)
    assert world.pages == ["", ""] and counts["residue_waiting"] == 0
    assert world.purged_both == [(["decision:k1"], "erasure", {"decision:k1": SINCE + 1})]
    assert world.failures == []


async def test_under_postgres_a_restore_whose_delivery_is_parked_keeps_the_row_a_worker_wrote(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A person's restore of the row under the namespace's name, whose delivery to
    ClickHouse is parked, then a worker's version of the row, published: ClickHouse's
    history there holds the row's version and not the person's. The wait at the delivery
    barrier refuses while the delivery is parked, so the key is held, counted, and nothing
    is purged; once the delivery is released, the next walk publishes it, reads the
    person's version and keeps the row. Fails when the pass judges the history it has: the
    row's version is there and no person's, so the row reads as the extractor's and is
    purged; or when the turn does not log the key it held."""
    caplog.set_level(logging.INFO, logger=decision_residue.__name__)
    world, deliveries = _restored_under_postgres(monkeypatch, WORKER, owed=(0,))
    deliveries.parked = True
    counts = await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == [] and world.author_reads == [] and world.failures == []
    assert counts["residue_waiting"] == 1
    assert _holds(caplog) == [_holds_line(unpublished=1)]
    deliveries.parked = False
    await _next_walk(world)
    assert world.pages == ["", ""] and world.purged_both == [] and world.audited == []
    assert world.redacted == _KEPT_K1 and deliveries.waits == [_BOTH, _BOTH]
    assert "decision:k1" in world.here and world.failures == []


# a person's restore in the shadow of `_restored_in_the_shadow`, owed to ClickHouse
_RESTORE_THERE = _version("decision:k1", M1, version=OLD - 1, actor=PERSON, sha=KEPT)


def _restored_in_the_shadow(monkeypatch: pytest.MonkeyPatch) -> tuple[_Pass, _Deliveries]:
    """Under the Postgres authority, in the shadow: the extractor's text, a person's
    restore not in ClickHouse's history yet (`_RESTORE_THERE`), then a worker's version,
    published, which is the head; the cascade's purge under the erasure cause audited the
    key, and Postgres's ledger holds no erasure."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 2, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k1", M1, actor=WORKER, sha=KEPT),
        records=[_cascade_audit(M1)],
    )
    world.head("decision:k1", M1, content_sha256=KEPT, value="Decided pin.")

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    return world, _Deliveries(monkeypatch, world, [_RESTORE_THERE])


# what the turn keeps of k1 of `_restored_in_the_shadow`: its history there loses the
# extractor's text
_KEPT_THERE = [((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2])]


async def test_under_postgres_a_restore_in_the_shadow_whose_delivery_is_parked_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's restore in the shadow whose delivery to ClickHouse is parked, under a
    worker's head (`_restored_in_the_shadow`): ClickHouse's history there holds the head's
    version and not the person's. The wait at the delivery barrier refuses, so the key is
    held, counted, and nothing is purged; once the delivery is released, the next walk
    publishes it, reads the person's version, and keeps the row, its history losing the
    extractor's text. Fails when the pass reads the shadow's history without that wait:
    no person's version shows, the row's author is the extractor, and the row is
    purged."""
    world, deliveries = _restored_in_the_shadow(monkeypatch)
    deliveries.parked = True
    counts = await world.run()
    assert world.purged == [] and world.redacted == [] and world.audited == []
    assert counts["residue_waiting"] == 1 and deliveries.waits == [_BOTH]
    deliveries.parked = False
    await _next_walk(world)
    assert world.pages == ["", ""] and world.purged == [] and world.audited == []
    assert world.redacted == _KEPT_THERE
    assert "decision:k1" in world.heads and world.failures == []


async def test_under_postgres_a_shadow_restore_the_wait_publishes_stays_on_a_trailing_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's restore in the shadow under a worker's head (`_restored_in_the_shadow`),
    which the turn's wait at the delivery barrier publishes. A replica that trails holds the
    head's version but not yet the person's, which was published after it. Fails when the
    pass reads the shadow's history for a person's version off such a replica: it finds
    none, reads the row's author, the extractor, and purges a row a person restored."""
    world, deliveries = _restored_in_the_shadow(monkeypatch)
    _on_a_trailing_replica(monkeypatch, world, [_RESTORE_THERE])
    counts = await world.run()
    assert world.purged == [] and world.audited == [] and world.redacted == _KEPT_THERE
    assert deliveries.waits == [_BOTH] and counts["residue_waiting"] == 0
    assert "decision:k1" in world.heads and world.failures == []


async def test_under_postgres_a_text_s_author_the_wait_publishes_is_read_on_a_trailing_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga took k1 whole, and its memory lives on under the namespace's name in a row
    the extractor wrote there, nothing freezing it, whose text a person first wrote in the
    shadow before the saga. That version reaches ClickHouse's history there only at the
    turn's wait at the delivery barrier, and a replica that trails holds the other versions
    but not yet that one. The turn keeps the row, whose text's author is the person, and the
    key's history in the shadow loses every text. Fails when the pass reads the text's
    author off such a replica: it misses the person's version, reads the extractor's under
    the namespace's name as the author, and takes a row whose text a person wrote."""
    world = _whole_living_on(
        monkeypatch, WRITTEN, sha=WRITTEN, actor=SYNC_WORKER_ACTOR, pinned=False
    )
    person = _SAGA_K1[2]
    world.local.setup.remove(person)
    _saga_in_postgres(monkeypatch)
    deliveries = _Deliveries(monkeypatch, world, [person])
    _on_a_trailing_replica(monkeypatch, world, [person])
    counts = await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == _KEPT_K1 and deliveries.waits == [_BOTH]
    assert counts["residue_waiting"] == 0 and "decision:k1" in world.here
    assert world.failures == []


async def test_a_row_living_on_written_within_the_settle_window_does_not_hold_the_walk(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A saga took k3 whole, the one key of the shadow's last page, of two; its memory lives
    on under the namespace's name in a row written less than `SETTLE_NS` before the turn
    (an agent that rewrites it within every hour). The turn holds the key, counted and
    logged, purges nothing, and the walk moves on: the next turn reads no page, and the
    next walk starts from the shadow's first key. Fails when the key holds the walk, the
    last page read again at each turn while the row keeps being rewritten, so the residue
    on the shadow's other pages is never read again."""
    caplog.set_level(logging.INFO, logger=decision_residue.__name__)
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR),
        _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
        records=[_item(E1, "decision:k3"), _ledger(E1)],
    )
    world.head("decision:k1", M1)
    world.head("decision:k2", M2)
    world.moved_here("decision:k3", M3).version = time.time_ns() - decision_residue.SETTLE_NS // 2
    await world.run()  # the first page, cut: the pass owes the next at the next pass
    counts = await world.run()
    assert world.pages == ["", "decision:k2"] and counts["residue_waiting"] == 1
    assert world.purged == [] and world.purged_both == [] and world.redacted == []
    assert _holds(caplog) == [_holds_line(settling=1)]
    await _next_walk(world)
    assert world.pages == ["", "decision:k2", ""] and world.failures == []


async def test_a_key_taken_whole_whose_head_is_ahead_of_the_history_does_not_hold_the_walk(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A saga took k3 whole, the one key of the shadow's last page, of two; its head there
    stands at a version the history the page read does not hold (under the Postgres
    authority, a write since the saga whose delivery to ClickHouse is parked). The turn
    holds the key, counted, purges nothing, and the walk moves on: the next turn reads no
    page, and the next walk starts from the shadow's first key. Fails when the key holds
    the walk, the last page read again at each turn while the delivery is parked, so the
    residue on the shadow's other pages waits for the delivery's release, or when the turn
    does not log the key it held."""
    caplog.set_level(logging.INFO, logger=decision_residue.__name__)
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR),
        _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
        records=[_item(E1, "decision:k3"), _ledger(E1)],
    )
    world.head("decision:k1", M1)
    world.head("decision:k2", M2)
    world.head("decision:k3", M3, version=OLD + 1)
    await world.run()  # the first page, cut: the pass owes the next at the next pass
    counts = await world.run()
    assert world.pages == ["", "decision:k2"] and counts["residue_waiting"] == 1
    assert world.purged == [] and world.audited == [] and world.redacted == []
    assert _holds(caplog) == [_holds_line(behind=1)]
    await _next_walk(world)
    assert world.pages == ["", "decision:k2", ""] and world.failures == []


# `decision_purge._redact_versions` as the server runs it, which the turn's world fakes
_REDACT_VERSIONS = decision_purge._redact_versions


async def _real_redactions(
    monkeypatch: pytest.MonkeyPatch, world: _Pass, tmp_path: Path, *rows: dict[str, Any]
) -> tuple[KeptCH, list[Any]]:
    """The turn's world moved to a kept clickhouse-local with the tables `memory.redact`
    reads and writes, the memory rows `rows` and `loom.memory_change_requests` among them,
    its redactions the server's (`decision_purge._redact_versions`, then
    `curation.redact_version`), still recorded in `redacted`. The steps that read or write
    neither the versions nor the change requests are left out: the governance record, the
    shared copies, the link inputs and suggestions, the drafts, the cached answers and
    precedents. Answers the client and the webhook announcements."""
    import server.code.domain.index.repos as repos
    import server.memory.store as memory_repo
    from server.core import authority_copy, governance_journal
    from server.memory.app import curation, definition_review, link_suggestions, webhooks

    ch = KeptCH(
        tmp_path,
        *world.local.setup,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl_less_vector_codec("memory_embeddings"),
        ddl("memory_chunks"),
        ddl("memory_code_links"),
        ddl("memory_vector_state"),
        ddl("derived_facts"),
        ddl("memory_records"),
        ddl("memory_record_versions"),
        ddl("memory_change_requests"),
    )
    for row in rows:
        await ch.insert("loom.memory", [row])
    world.local = ch  # type: ignore[assignment]
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)

    async def redact_versions(org: str, key: Any, versions: Any, **kw: Any) -> Any:
        world.redacted.append((tuple(key), sorted(versions)))
        return await _REDACT_VERSIONS(org, key, versions, **kw)

    def removal(op: str, **kw: Any) -> Any:
        @asynccontextmanager
        async def held() -> AsyncIterator[list[str]]:
            yield []

        return held()

    announced: list[Any] = []

    async def announce(changes: list[Any]) -> bool:
        announced.extend(changes)
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    async def no_copies(*_: Any, **__: Any) -> tuple[bool, set[str]]:
        return False, set()

    async def none_deleted(*_: Any, **__: Any) -> int:
        return 0

    async def no_links(*_: Any) -> str:
        return ""

    monkeypatch.setattr(decision_purge, "_redact_versions", redact_versions)
    monkeypatch.setattr(governance_journal, "removal", removal)
    monkeypatch.setattr(curation, "gate_row", nothing)
    monkeypatch.setattr(curation, "_live_link_inputs", no_links)
    monkeypatch.setattr(curation, "_scrub_shared_copies", no_copies)
    monkeypatch.setattr(webhooks, "announce", announce)
    monkeypatch.setattr(definition_review, "redact_candidates", nothing)
    monkeypatch.setattr(link_suggestions, "scrub_redacted", nothing)
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", none_deleted)
    monkeypatch.setattr(memory_repo, "delete_code_answers_by_key", none_deleted)
    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", none_deleted)
    monkeypatch.setattr(authority_copy, "marker", nothing)
    monkeypatch.setattr(repos, "require_registry_read", lambda: None)
    return ch, announced


def _request(namespace: str, memory_key: str, requester: str) -> dict[str, Any]:
    """A change request `requester` filed on the extractor's `memory_key` under `namespace`."""
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_id": M1,
        "memory_key": memory_key,
        "fingerprint": sha256_value(requester),
        "requester": requester,
        "action": "update",
        "asked_at": REQUESTED,
        "version": 1,
    }


async def test_the_pass_s_redactions_of_a_kept_row_delete_the_key_s_change_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """k1, whose row a person brought back, edited to a text of their own and pinned; a
    change request on it is pending under each of the key's names, and one on another key.
    The turn keeps the row and redacts the key's history in the shadow and the extractor's
    text under the namespace's name, each through `memory.redact`'s scrub on
    clickhouse-local, and each announced. Fails when a request on the key stays under
    either name, as the live cascade's redactions of a kept row delete them: one can quote
    a text the redaction removed; or when the shadow's row, the move's tombstone, keeps the
    extractor's text it carries, or the row under the namespace's name loses its own."""
    world = _whole_living_on(monkeypatch, MINED, KEPT, KEPT, sha=KEPT)
    row = build_first_version_row(
        {
            "org": ORG,
            "namespace": NS,
            "agent": EXTRACTOR_AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_id": M1,
            "memory_key": "decision:k1",
            "memory_type": "decision",
            "value": "Decided pin.",
            "content_sha256": KEPT,
            "version": SINCE + 2,
            "pinned": 1,
            "actor": PERSON,
        },
        now=COMPLETED,
    )
    # the shadow's row: the move's tombstone, which carries the extractor's text
    tombstone = build_first_version_row(
        {
            "org": ORG,
            "namespace": SHADOW,
            "agent": EXTRACTOR_AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_id": M1,
            "memory_key": "decision:k1",
            "memory_type": "decision",
            "value": "Decided.",
            "content_sha256": MINED,
            "version": OLD,
            "tombstoned_at": MOVED_AT.replace(tzinfo=None),
            "source_trace": SUPERSEDED_TRACE,
            "actor": SYNC_WORKER_ACTOR,
        },
        now=COMPLETED,
    )
    ch, announced = await _real_redactions(monkeypatch, world, tmp_path, row, tombstone)
    filed = [
        (NS, "decision:k1", "asked under the namespace"),
        (NS, "decision:k9", "asked about another key"),
        (SHADOW, "decision:k1", "asked under the shadow"),
    ]
    await ch.insert("loom.memory_change_requests", [_request(*f) for f in filed])
    await world.run()
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2, OLD - 1, OLD]),
        ((NS, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [SINCE]),
    ]
    left = await ch.query_all(
        "SELECT namespace, memory_key, requester FROM loom.memory_change_requests"
        " ORDER BY namespace, memory_key"
    )
    assert [(r["namespace"], r["memory_key"], r["requester"]) for r in left] == [filed[1]]
    scrubbed = await ch.query_all(
        "SELECT namespace, version FROM loom.memory_versions WHERE redacted_at IS NOT NULL"
        " ORDER BY namespace, version"
    )
    assert [(r["namespace"], r["version"]) for r in scrubbed] == [
        (NS, SINCE),
        *((SHADOW, v) for v in (OLD - 2, OLD - 1, OLD)),
    ]
    assert [(event, change["version"]) for event, change in announced] == [
        ("memory.redacted", v) for v in (OLD - 2, OLD - 1, OLD, SINCE)
    ]
    rows = await ch.query_all(
        "SELECT namespace, version, value, redacted_at IS NOT NULL AS redacted"
        " FROM loom.memory FINAL ORDER BY namespace"
    )
    assert [(r["namespace"], r["version"], r["value"], r["redacted"]) for r in rows] == [
        (NS, SINCE + 2, "Decided pin.", 0),
        (SHADOW, OLD, '"[REDACTED]"', 1),
    ]
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert "decision:k1" in world.here and world.failures == []


async def test_an_edge_mined_after_the_page_s_read_stays_when_the_pass_takes_a_recorded_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cascade's audit names k2's row in the shadow, which no one stands behind, and
    the key holds no edge when the page is read. The extractor mines the decision again
    under the namespace's name before the pass purges the key's rows there, writing a
    standing edge. Fails when the pass, once the key's rows there are gone, erases its
    lineage links (`decision_lineage_links.erase_purged`) or its edges, as it does for a
    key whose edges recorded an erasure (`Residue.erased`): the erasure's purge left no
    edge of the key, so every link and edge it then holds is the new mining's, which no
    erasure asked to delete."""
    world = _world(
        monkeypatch,
        _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR),
        records=[_cascade_audit(M2)],
    )
    world.head("decision:k2", M2)
    erased = _erase_recorded(monkeypatch, world)
    purge = decision_purge.purge_other_name

    async def mined_then_purged(org: str, keys: Any, **kw: Any) -> list[Any]:
        world.local.setup.append(_edge("decision:k2", M5, state="live", uri="docs/b.md"))
        return await purge(org, keys, **kw)

    monkeypatch.setattr(decision_purge, "purge_other_name", mined_then_purged)
    await world.run()
    assert world.purged == [["decision:k2"]] and erased == [] and world.linked == []
    edges = await world.local.query_all("SELECT memory_key, state FROM loom.decision_sources")
    assert [(e["memory_key"], e["state"]) for e in edges] == [("decision:k2", "live")]
    assert _subjects(world) == [(M2, "deleted", "source_removed:erasure")]


async def test_a_walk_reads_the_audit_from_a_day_before_the_last_whole_walk_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three keys with no edge over two pages of two. The first walk reads the audit for
    each page from its keys' versions, since no walk is whole yet, and the audit names k2,
    whose pinned row stays. The cascade then audits its purge of k3, an hour before the
    second walk. Fails when the second walk reads the audit from the keys' versions again
    (all of the namespace's cascade rows at each turn), when it reads it for k2, which the
    audit named, when it starts other than a day before the first walk started, or when it
    misses k3's audit row."""
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 2, actor=SYNC_WORKER_ACTOR),
        _version("decision:k2", M2, version=OLD - 1, actor=SYNC_WORKER_ACTOR),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
        records=[_cascade_audit(M2)],
    )
    world.head("decision:k1", M1, version=OLD - 2)
    world.head("decision:k2", M2, version=OLD - 1, pinned=True)
    world.head("decision:k3", M3)
    reads: list[tuple[list[str], int]] = []
    read = decision_sources.erasure_purges_audited

    async def spy(org: str, ns: str, ids: Any, since_ns: int, **kw: Any) -> dict[str, int]:
        reads.append((sorted(ids), since_ns))
        return await read(org, ns, ids, since_ns, **kw)

    monkeypatch.setattr(decision_sources, "erasure_purges_audited", spy)
    started = time.time_ns()
    await world.run()  # the first page, cut: the pass owes the next at the next pass
    walked = time.time_ns()
    await world.run()
    assert reads == [([M1, M2], OLD - 2), ([M3], OLD)]
    assert world.pages == ["", "decision:k2"]
    assert world.purged == [] and world.failures == []
    at = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    world.local.setup.append(_cascade_audit(M3, at=at))
    world.clock.wall += 7 * 3600  # past the leg's six hours
    await world.run()
    await world.run()
    margin = decision_residue.AUDIT_MARGIN_NS
    [(first, since), (last, since_last)] = reads[2:]
    assert (first, last) == ([M1], [M3]) and since == since_last
    assert started - margin <= since <= walked - margin
    assert world.purged == [["decision:k3"]] and "decision:k2" in world.heads
    assert world.failures == []


async def test_a_key_with_an_edge_is_judged_by_its_edges_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed erasure recorded both keys, but one has an edge standing (the cascade
    judges its row there) and the other an address-less `deleted` edge of another cause
    (the residue pass judges it by that edge). Fails when either is read as an
    erasure's: the first would be purged, the second purged whole as frozen."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1),
        _edge("decision:k1", M1, state="live", cause="", uri="a.md"),
        _version("decision:k2", M2),
        _edge("decision:k2", M2, cause="retention"),
        records=[_item(E1, "decision:k1"), _item(E1, "decision:k2"), _ledger(E1)],
    )
    world.head("decision:k1", M1)
    world.head("decision:k2", M2, pinned=True)
    await world.run()
    assert world.purged == [] and world.audited == [] and world.failures == []


async def test_the_records_name_the_erasure_s_keys_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the real schema: k1 an item of a completed erasure whose ledger row records its
    decisions step's start, k2 one of an erasure still running, k3 one of a completed
    erasure whose row records no start, k6 one whose start carries an ISO offset, k4 the
    cascade's erasure audit, k5 an audit under another cause, k7 a speaker erasure's wait
    row, k8 another scope's; a person wrote a version of k1 in the shadow and of k2 under
    the namespace's name, where a worker wrote one of k1. Fails when a read names a
    key the records do not, or bounds one by anything but the later of its erasure's step
    start (the request where none is recorded) and its item's record, or a wait row's
    newest write, or when the read of the versions a person wrote names a key of the other
    name, or the read of the histories under the namespace's name answers another newest
    version or writer."""
    e4 = "00000000-0000-0000-0000-0000000000e4"
    local = LocalCH(
        ddl("memory_versions"),
        *EVIDENCE,
        _item(E1, "decision:k1"),
        _item(E2, "decision:k2"),
        _item(E3, "decision:k3", at=REQUESTED - timedelta(hours=3)),
        _item(e4, "decision:k6", at=REQUESTED - timedelta(hours=3)),
        _wait(E1, ["decision:k7"]),
        _wait(E2, ["decision:k8"], scope_type="namespace"),
        _ledger(E1),
        _ledger(E2, status="in_progress"),
        _ledger(E3, started=None),
        _ledger(e4, started=STARTED.isoformat(timespec="milliseconds") + "+02:00"),
        _cascade_audit(M4),
        _cascade_audit(M5, cause="retention"),
        _version("decision:k1", M1, actor=PERSON),
        _version("decision:k2", M2, actor="worker:decision-cascade"),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
        _version("decision:k2", M2, namespace=NS, version=SINCE, actor=PERSON),
        _version("decision:k1", M1, namespace=NS, version=SINCE + 1, actor=WORKER),
    )
    monkeypatch.setattr(ch_mod, "get_client", lambda: local)
    keys = [f"decision:k{i}" for i in (1, 2, 3, 6)]
    assert await ledger_reads.decisions_erased(ORG, NS, keys) == {
        "decision:k1": Erased(_ns(STARTED), _ns(STARTED)),
        "decision:k3": Erased(_ns(REQUESTED), _ns(REQUESTED)),
        "decision:k6": Erased(_ns(STARTED - timedelta(hours=2)), _ns(STARTED - timedelta(hours=2))),
    }
    released = await ledger_reads.decisions_released(
        ORG, NS, ["decision:k1", "decision:k7", "decision:k8"]
    )
    assert released == {"decision:k7": _ns(COMPLETED)}
    audited = await decision_sources.erasure_purges_audited(ORG, NS, [M4, M5, M1], OLD)
    assert audited == {M4: _ns(COMPLETED)}
    late = await decision_sources.erasure_purges_audited(ORG, NS, [M4], _ns(COMPLETED) + 10**9)
    assert late == {}
    people = await decision_sources.written_by_people(ORG, NS, ["decision:k1", "decision:k2"])
    assert people == {"decision:k1"}
    here = await decision_sources.histories_here(ORG, NS, [f"decision:k{i}" for i in (1, 2, 3)])
    assert here == {
        "decision:k1": HereHistory(SINCE + 1, False),
        "decision:k2": HereHistory(SINCE, True),
    }


async def test_a_speaker_erasure_past_the_ledger_s_live_days_is_read_by_neither_ledger_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the real schema: E1 a speaker erasure requested a day ago, E2 one requested past
    the ledger's live days and before its TTL's 90, so no merge of the TTL drops its row
    first. Fails when the erasures' read or the step starts' read answers E2: every ledger
    read but the fences leaves a row past the live days, which the TTL drops part by
    part."""
    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=LIVE_LEDGER_DAYS, hours=12)
    local = LocalCH(*EVIDENCE, _ledger(E1), _ledger(E2, requested=old))
    monkeypatch.setattr(ch_mod, "get_client", lambda: local)
    assert [r["eid"] for r in await ledger.speaker_erasures(ORG)] == [E1]
    assert await ledger.decisions_started(ORG, [E1, E2]) == {E1: _ns(STARTED) // 10**6}


async def test_under_postgres_both_ledgers_and_both_copies_of_the_items_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, which keeps no speaker run's detail: ClickHouse's
    record of a completed erasure's step start counts over Postgres's row of it, and its
    item's time in ClickHouse bounds only the versions judged as a privacy cause's (a
    build before this one stamped an item written back from Postgres at that read); a
    completed erasure only Postgres's ledger holds, whose items only Postgres holds (a
    ClickHouse restore lost them), counts from its request; and one Postgres's ledger
    holds unfinished (running again) records none. Fails when the pass reads ClickHouse's
    ledger and items alone, takes an erasure one ledger holds unfinished as done, or
    bounds the versions taken whole by its item's time there."""
    local = LocalCH(*EVIDENCE, _ledger(E1), _ledger(E2), _item(E1, "decision:k1", at=LATE))
    monkeypatch.setattr(ch_mod, "get_client", lambda: local)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    requested_s = _ns(REQUESTED) // 10**9
    ledger = [
        {"eid": E1, "done": True, "requested_s": requested_s},
        {"eid": E2, "done": False, "requested_s": requested_s},
        {"eid": E3, "done": True, "requested_s": requested_s - 60},
    ]
    items = [{"eid": eid, "key": _key("decision:k1")} for eid in (E1, E2)]
    items.append({"eid": E3, "key": _key("decision:k2")})
    reads: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        reads.append(re.findall(r"FROM (loom\.\w+)", sql)[0])
        if "erasure_ledger" in sql:
            return ledger
        return [r for r in items if r["eid"] in args[1] and r["key"] in args[3]]

    monkeypatch.setattr(pg, "fetch", fetch)
    found = await ledger_reads.decisions_erased(ORG, NS, ["decision:k1", "decision:k2"])
    only_pg = _ns(REQUESTED) - 60 * 10**9
    assert found == {
        "decision:k1": Erased(_ns(STARTED), _ns(LATE)),
        "decision:k2": Erased(only_pg, only_pg),
    }
    assert reads == ["loom.erasure_ledger", "loom.speaker_erasure_items"]
