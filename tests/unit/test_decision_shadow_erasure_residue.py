"""The rows an erasure-cause decision purge of the namespace's name alone (one a build N-1
replica ran, or one that ran before the purge took both names) left in the namespace's
derived shadow (docs/architecture/decision-lineage.md, "Residue in the derived shadow").

Such a purge deleted every edge of the key and wrote no address-less `deleted` row, so
the key has no edge at all, as a decision whose edges the cascade dropped with no privacy
cause, which stays. The lineage worker's residue pass reads two records of such a purge,
on clickhouse-local: a completed speaker erasure's `decision` item, whose saga purged
every version and copy, frozen ones included, and the cascade's `decision.cascade` audit
row of its purge under the erasure cause. A key written since, one an erasure still
running, one a reversed erasure or an audit under another cause names, and one whose
head there is a label move's tombstone stay."""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import ch as ch_mod
from server.core import pg
from server.erasure.app import ledger_reads
from server.erasure.store.speaker_items import key_text
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_residue
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import CASCADE_ACTOR, EXTRACTOR_AGENT
from server.memory.store import decision_sources
from server.observability import audit
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_decision_shadow_residue import (
    KEPT,
    M1,
    M2,
    M3,
    M4,
    M5,
    MINED,
    NS,
    OLD,
    ORG,
    SHADOW,
    _edge,
    _Pass,
    _version,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

E1 = "00000000-0000-0000-0000-0000000000e1"
E2 = "00000000-0000-0000-0000-0000000000e2"
# A request a day ago, inside the 90 days the ledger and the items keep it.
REQUESTED = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0, tzinfo=None)
COMPLETED = REQUESTED + timedelta(hours=1)
COMPLETED_S = int(COMPLETED.replace(tzinfo=UTC).timestamp())
EVIDENCE = (
    ddl("speaker_erasure_items"),
    ddl("erasure_requests"),
    ddl("erasure_reversals"),
    ddl("audit_log"),
)
# A person's restore of the row, a version no edge records once the erasure's purge
# deleted them.
PERSON = "human:user:u-1"


def _key(memory_key: str) -> str:
    return key_text((NS, EXTRACTOR_AGENT, "-", "-", memory_key))


def _item(erasure_id: str, memory_key: str, *, kind: str = "decision") -> str:
    """The saga's write-ahead item of a decision it purges (`speaker_items.decision_item`)."""
    return (
        "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, value,"
        f" requested_at, version) VALUES ('{ORG}', '{erasure_id}', '{kind}', '{NS}',"
        f" '{_key(memory_key)}', '', '{REQUESTED:%Y-%m-%d %H:%M:%S}', 1)"
    )


def _ledger(erasure_id: str, *, status: str = "completed", scope_type: str = "speaker") -> str:
    at = f"'{COMPLETED:%Y-%m-%d %H:%M:%S}'" if status == "completed" else "NULL"
    return (
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
        f" status, requested_at, completed_at, version) VALUES ('{erasure_id}', '{ORG}',"
        f" '{scope_type}', '', '', '{status}', '{REQUESTED:%Y-%m-%d %H:%M:%S}', {at}, 1)"
    )


def _reversal(erasure_id: str) -> str:
    return (
        "INSERT INTO loom.erasure_reversals (erasure_id, org, scope_type, scope_value,"
        f" memory_id, memory_key) VALUES ('{erasure_id}', '{ORG}', 'speaker', '', '{M1}',"
        " 'decision:k1')"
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
    which starts from edges, never finds it), or when it keeps the pinned row: the
    erasure asked for every version and copy, frozen ones included."""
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
        pytest.param([_item(E1, "decision:k1"), _ledger(E1), _reversal(E1)], id="reversed"),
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
    one of an erasure a restore reversed, one another scope's erasure or a found item
    names, and one the cascade audited under another cause or kept. Fails when the pass
    takes any: its row stays served, as the cascade left it."""
    world = _world(monkeypatch, _version("decision:k1", M1), records=records)
    world.head("decision:k1", M1)
    counts = await world.run()
    assert world.purged == [] and world.audited == [] and world.redacted == []
    assert counts["deleted"] == 0


@pytest.mark.parametrize(
    "records",
    [
        pytest.param([_item(E1, "decision:k1"), _ledger(E1)], id="saga"),
        pytest.param([_cascade_audit(M1)], id="cascade"),
    ],
)
async def test_a_key_written_since_the_erasure_s_purge_stays(
    monkeypatch: pytest.MonkeyPatch, records: list[str]
) -> None:
    """The key's newest version in the shadow was written after the erasure completed, or
    after the cascade audited its purge: a write the purge never saw. Fails when the pass
    takes it."""
    since = (COMPLETED_S + 1) * 10**9
    world = _world(monkeypatch, _version("decision:k1", M1, version=since), records=records)
    world.head("decision:k1", M1, version=since)
    await world.run()
    assert world.purged == [] and world.audited == []


@pytest.mark.parametrize(
    "records",
    [
        pytest.param([_item(E1, "decision:k1"), _ledger(E1)], id="saga"),
        pytest.param([_cascade_audit(M1)], id="cascade"),
    ],
)
async def test_a_label_move_s_tombstone_stays(
    monkeypatch: pytest.MonkeyPatch, records: list[str]
) -> None:
    """The shadow's head is the tombstone a label move left there: the key's line lives
    under the namespace's name, which the pass does not read, so it cannot tell a write
    there since the erasure. Fails when the pass takes the key."""
    world = _world(monkeypatch, _version("decision:k1", M1), records=records)
    world.head(
        "decision:k1",
        M1,
        tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC),
        source_trace=SUPERSEDED_TRACE,
    )
    await world.run()
    assert world.purged == [] and world.audited == []


async def test_a_later_turn_reads_the_audit_since_the_last_read_and_no_key_it_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first turn reads the audit for both keys with no edge from the older one's
    version: it names k2, whose pinned row stays. The cascade then audits its purge of k1,
    an hour before the next turn. Fails when the next turn reads the audit from the keys'
    versions again (the whole of the namespace's cascade rows at each turn), when it reads
    it again for k2, which the audit named, or when it misses k1's audit row."""
    world = _world(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 1, actor=SYNC_WORKER_ACTOR),
        _version("decision:k2", M2, actor=SYNC_WORKER_ACTOR),
        records=[_cascade_audit(M2)],
    )
    world.head("decision:k1", M1, version=OLD - 1)
    world.head("decision:k2", M2, pinned=True)
    reads: list[tuple[list[str], int]] = []
    read = decision_sources.erasure_purges_audited

    async def spy(org: str, ns: str, ids: Any, since_ns: int, **kw: Any) -> dict[str, int]:
        reads.append((sorted(ids), since_ns))
        return await read(org, ns, ids, since_ns, **kw)

    monkeypatch.setattr(decision_sources, "erasure_purges_audited", spy)
    first = time.time_ns()
    await world.run()
    assert world.purged == [] and reads == [([M1, M2], OLD - 1)]
    at = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    world.local.setup.append(_cascade_audit(M1, at=at))
    world.clock.wall += 7 * 3600  # past the leg's six hours
    await world.run()
    [(ids, since)] = reads[1:]
    assert ids == [M1]
    assert first - decision_residue.AUDIT_MARGIN_NS <= since <= time.time_ns()
    assert world.purged == [["decision:k1"]] and "decision:k2" in world.heads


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
    assert world.purged == [] and world.audited == []


async def test_the_records_name_the_erasure_s_keys_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the real schema: k1 an item of a completed erasure, k2 one of an erasure still
    running, k3 one of a reversed erasure, k4 the cascade's erasure audit, k5 an audit
    under another cause. Fails when a read names a key the records do not."""
    local = LocalCH(
        ddl("memory_versions"),
        *EVIDENCE,
        _item(E1, "decision:k1"),
        _item(E2, "decision:k2"),
        _ledger(E1),
        _ledger(E2, status="in_progress"),
        _cascade_audit(M4),
        _cascade_audit(M5, cause="retention"),
        _version("decision:k1", M1, actor=PERSON),
        _version("decision:k2", M2, actor="worker:decision-cascade"),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR),
    )
    monkeypatch.setattr(ch_mod, "get_client", lambda: local)
    keys = [(NS, EXTRACTOR_AGENT, "-", "-", f"decision:k{i}") for i in (1, 2, 3)]
    assert await ledger_reads.decisions_erased(ORG, keys) == {keys[0]: COMPLETED_S}
    audited = await decision_sources.erasure_purges_audited(ORG, NS, [M4, M5, M1], OLD)
    assert audited == {M4: COMPLETED_S * 10**9}
    late = await decision_sources.erasure_purges_audited(ORG, NS, [M4], (COMPLETED_S + 1) * 10**9)
    assert late == {}
    people = await decision_sources.written_by_people(ORG, NS, ["decision:k1", "decision:k2"])
    assert people == {"decision:k1"}
    local.setup.append(_reversal(E1))
    assert await ledger_reads.decisions_erased(ORG, keys) == {}


async def test_under_postgres_both_ledgers_and_both_copies_of_the_items_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a completed erasure Postgres's ledger holds and whose
    items only Postgres holds records its keys (a ClickHouse restore lost them), the
    earlier completion of the two ledgers counts, and one Postgres's ledger holds
    unfinished (running again) records none. Fails when the pass reads ClickHouse's
    ledger and items alone, or takes an erasure one ledger holds unfinished as done."""
    local = LocalCH(*EVIDENCE, _ledger(E1), _ledger(E2))
    monkeypatch.setattr(ch_mod, "get_client", lambda: local)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    e3 = "00000000-0000-0000-0000-0000000000e3"
    ledger = [
        {"eid": E1, "completed_s": COMPLETED_S - 60},
        {"eid": E2, "completed_s": None},
        {"eid": e3, "completed_s": COMPLETED_S},
    ]
    items = [{"eid": eid, "key": _key("decision:k1")} for eid in (E1, E2)]
    items.append({"eid": e3, "key": _key("decision:k2")})
    reads: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        reads.append(re.findall(r"FROM (loom\.\w+)", sql)[0])
        if "erasure_ledger" in sql:
            return ledger
        return [r for r in items if r["eid"] in args[1] and r["key"] in args[3]]

    monkeypatch.setattr(pg, "fetch", fetch)
    keys = [(NS, EXTRACTOR_AGENT, "-", "-", f"decision:k{i}") for i in (1, 2)]
    found = await ledger_reads.decisions_erased(ORG, keys)
    assert found == {keys[0]: COMPLETED_S - 60, keys[1]: COMPLETED_S}
    assert reads == ["loom.erasure_ledger", "loom.speaker_erasure_items"]
