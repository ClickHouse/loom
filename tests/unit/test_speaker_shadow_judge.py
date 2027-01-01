"""A completed person erasure's decisions stored in a derived shadow, judged again once by
the recovery worker (`recovery._judge_shadows`, `speaker_saga.judge_shadow`).

A build whose finder read a decision's row under the namespace's name alone never found a
decision a labelled write moved into the namespace's derived shadow: the row there is the
move's tombstone, which no read serves. Such a decision kept its serving edges, and its
texts kept quoting the person, after the erasure completed. Nothing found it later: the
rewrite took the person's words out of its documents, the lineage worker's residue pass
takes only keys whose edges read `deleted` or are gone, and the cascade judges a decision
only once its document leaves every read. The judgement here reads the documents the
erasure's preview record listed, the runs it recorded of the person's words in them, and
the edges citing them.

A defect these fail on: a recovery pass that leaves such a decision; a judgement that
purges one written or restored since the erasure completed, one that quotes another
person, another writer's, or one stored under the namespace's name; one that marks the
erasure while a purge waits, or loses the key whose purge a run left unconfirmed; one
that purges a decision outside the erasure's reach rather than record it; one that
judges an erasure again once it is marked; a listing that answers an erasure marked,
unfinished, superseded, reversed, of another scope or past its days.
"""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.naming import shadow_of
from server.erasure.app import ledger_reads, speaker_saga
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import speaker_items
from server.erasure.workers import recovery
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.lineage import RESTORED, LineageEdge
from server.memory.store import decision_sources
from tests.unit import speaker_world as sw
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

URI = "zoom://acme/meetings/planning"
SHADOW = shadow_of(sw.NS)
# When the erasure completed, after it was requested (`sw.WHEN`).
COMPLETED_S = int(datetime(2026, 10, 3, 9, 0, tzinfo=UTC).timestamp())
COMPLETED_NS = COMPLETED_S * 10**9
BEFORE_NS = COMPLETED_NS - 3600 * 10**9


@asynccontextmanager
async def _claim(org: str, erasure_id: str) -> AsyncIterator[None]:
    yield


def _world(monkeypatch: pytest.MonkeyPatch) -> sw.World:
    """After the erasure: the preview record of the planning meeting copied under the
    erasure's id (Ana's turn and the runs of her words), its head rewritten to Ben's turn
    alone. The edges keep the quotes mined from revision 2 (`below_head`)."""
    w = sw.World().install(monkeypatch)
    said = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    w.copied_preview(said)
    w.below_head(said)
    w.add(sw.meeting(URI, [("Ben Ode", sw.DEMO)], (sw.BEN,), revision=3))
    monkeypatch.setattr(speaker_saga, "saga_claim", _claim)
    return w


def _mined(
    w: sw.World,
    key: str,
    turn: int,
    text: str,
    *,
    ns: str = sw.NS,
    stored: str | None = None,
    written: int = BEFORE_NS,
    writer: tuple[str, str, str] | None = None,
) -> FoundDecision:
    """A decision mined from turn `turn` of revision 2 of the meeting, whose one version
    states `text`, stored in `ns`'s derived shadow (`stored` names another place) by a
    write at `written`; `writer` another writer's (agent, user, session)."""
    f = sw.decision(key, URI, ns=ns)
    if writer is not None:
        f = dataclasses.replace(f, key=(ns, *writer, key))
    w.mined.setdefault((sw.NS, URI), []).append((f, 2, turn))
    w.decision_stored[f.key] = (shadow_of(ns) if stored is None else stored, 7)
    w.decision_versions[f.key] = [sw.version("r1", text, current=True)]
    w.decision_written[f.key] = written
    return f


def _row() -> dict[str, Any]:
    """The erasure's completed ledger row, as the listing answers it."""
    return {
        "org": sw.ORG,
        "eid": sw.ERASURE_ID,
        "scope_value": sw.stored(sw.request(preview_id=sw.PREVIEW_ID)),
        "requested_at": sw.WHEN,
        "actor": "human:ada",
        "reference": "T-1",
        "detail": "",
    }


def _purged(w: sw.World) -> list[Any]:
    return [k for keys in w.purged_keys for k in keys]


def _marked(w: sw.World) -> bool:
    return (sw.ERASURE_ID, speaker_items.SHADOW_JUDGED, "", "") in w.item_store


async def _judge(w: sw.World) -> bool:
    return await speaker_saga.judge_shadow(sw.ORG, sw.ERASURE_ID, _row(), COMPLETED_S)


async def test_a_recovery_pass_purges_a_quoting_decision_the_erasure_left_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The erasure completed; the decision quoting Ana's turn sits in the shadow with its
    edges serving. A recovery pass purges it under the erasure, records it, and marks the
    erasure, so the next pass judges it no more."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    listed: list[str] = []

    async def unjudged(kind: str, days: int, limit: int, **_kw: Any) -> list[dict[str, Any]]:
        listed.append(kind)
        return [] if (sw.ERASURE_ID, kind, "", "") in w.item_store else [_row()]

    async def completed(org: str, **_kw: Any) -> dict[str, int]:
        return {sw.ERASURE_ID: COMPLETED_S}

    async def none(**_kw: Any) -> list[Any]:
        return []

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(erasure_ledger, "list_stuck_in_progress", none)
    monkeypatch.setattr(erasure_ledger, "list_unabandoned_exhausted", none)
    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged, raising=False)
    monkeypatch.setattr(ledger_reads, "completed_speaker_erasures", completed, raising=False)
    monkeypatch.setattr(
        recovery, "record_pass", lambda name: contextlib.nullcontext(SimpleNamespace())
    )
    for part in ("_keep_pg_ledger", "_publish_saga_states", "_settle_owner_notices"):
        monkeypatch.setattr(recovery, part, nothing)
    first = await recovery.run_pass()
    assert _purged(w) == [f.key]
    assert w.decisions() == {f.key} and _marked(w)
    assert first.shadow_judged == 1
    second = await recovery.run_pass()
    assert _purged(w) == [f.key] and second.shadow_judged == 0
    assert listed == [speaker_items.SHADOW_JUDGED] * 2


@pytest.mark.parametrize("since", ["written", "restored"])
async def test_a_decision_written_or_restored_since_the_erasure_completed_is_left(
    monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """A write since the completion (a person's edit, or a restore, whose `kept` edge
    records it) stores the row at a later version: the erasure never saw that row, and
    its writer did not ask for this. A row written at the completion's second goes."""
    w = _world(monkeypatch)
    at = _mined(w, "d0", 1, sw.SHIP, written=COMPLETED_NS)
    later = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 1)
    if since == "restored":
        world_edges = decision_sources.edges_of_documents

        async def edges(*a: Any, **kw: Any) -> list[LineageEdge]:
            return [
                dataclasses.replace(e, state="kept", kept_by=RESTORED) if e.key == later.key else e
                for e in await world_edges(*a, **kw)
            ]

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges)
    assert await _judge(w)
    assert _purged(w) == [at.key] and w.decisions() == {at.key}
    assert speaker_items.key_text(later.key) not in w.recorded(speaker_items.SHADOW_JUDGED)
    assert _marked(w)


@pytest.mark.parametrize("whose", ["another-persons-words", "another-writer", "name-here"])
async def test_a_decision_the_erasure_does_not_own_stays(
    monkeypatch: pytest.MonkeyPatch, whose: str
) -> None:
    """Beside the one quoting Ana, a decision that quotes Ben's turn, another writer's
    decision quoting Ana (the erasure purges only the extractor's, and it has no earlier
    version to scrub), and one whose row serves under the namespace's name (the erasure
    that completed read it there and judged it) are not purged."""
    w = _world(monkeypatch)
    hers = _mined(w, "d1", 1, sw.SHIP)
    if whose == "another-persons-words":
        other = _mined(w, "d2", 2, sw.DEMO)
    elif whose == "another-writer":
        other = _mined(w, "d2", 1, sw.SHIP, writer=("bot", "u1", "-"))
    else:
        other = _mined(w, "d2", 1, sw.SHIP, stored=sw.NS)
    assert await _judge(w)
    assert _purged(w) == [hers.key] and w.decisions() == {hers.key}
    assert w.kept_changes == []
    judged = w.recorded(speaker_items.SHADOW_JUDGED)
    assert (speaker_items.key_text(other.key) in judged) is (whose != "name-here")


async def test_a_kept_decisions_earlier_quoting_version_is_scrubbed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision whose earlier version quotes Ana and whose current one does not is
    kept, as the erasure keeps one, its earlier version scrubbed."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(3,)),
        sw.version("r1", "Ship it later", current=True),
    ]
    assert await _judge(w)
    assert _purged(w) == [] and w.decisions() == set()
    assert w.kept_changes == [("restamp", f.key, (["r0"], [])), ("scrub", f.key, {"r0": [3]})]
    assert speaker_items.key_text(f.key) in w.recorded(speaker_items.DECISION_KEPT)


async def test_a_purge_left_unconfirmed_holds_the_mark_and_goes_at_the_next_judgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge that leaves its key unconfirmed has taken the decision's heads, so no read
    finds it again: the erasure stays unmarked, and the next judgement purges the key by
    its record."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.unconfirmed = {f.key}
    assert not await _judge(w)
    assert _purged(w) == [f.key] and not _marked(w)
    w.unconfirmed = set()
    assert await _judge(w)
    assert _purged(w) == [f.key, f.key] and _marked(w)


async def test_a_decision_outside_the_reach_is_recorded_for_a_later_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision of another namespace stored in its shadow, mined from the meeting and
    quoting Ana, is outside the erasure's reach: it is recorded with the shadow's name and
    its label set, as the erasure records one it leaves, and not purged."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, ns="sales")
    assert await _judge(w)
    assert _purged(w) == [] and w.decisions() == set()
    [row] = w.outside.values()
    assert (row.namespace, row.kind, row.basis, row.label_set_id) == (
        "sales",
        "decision",
        "quotes",
        7,
    )
    assert speaker_items.key_of(row.row_key) == (shadow_of("sales"), *f.key[1:])


async def test_a_marked_erasure_is_not_judged_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A marked erasure reads nothing more and only writes its mark again, which heals
    the ClickHouse copy the listing reads when only Postgres's insert landed."""
    w = _world(monkeypatch)
    _mined(w, "d1", 1, sw.SHIP)
    w.item_store[(sw.ERASURE_ID, speaker_items.SHADOW_JUDGED, "", "")] = ""
    reads = len(w.calls)
    assert await _judge(w)
    assert _purged(w) == [] and w.calls[reads:] == ["record"]


def _request(
    eid: str,
    *,
    org: str = sw.ORG,
    days_ago: int = 2,
    status: str = "completed",
    scope_type: str = "speaker",
    version: int = 1,
) -> str:
    at = (datetime.now(UTC) - timedelta(days=days_ago)).replace(microsecond=0, tzinfo=None)
    done = f"'{at + timedelta(hours=1):%Y-%m-%d %H:%M:%S}'" if status == "completed" else "NULL"
    return (
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
        f" status, requested_at, completed_at, version) VALUES ('{eid}', '{org}',"
        f" '{scope_type}', '', '', '{status}', '{at:%Y-%m-%d %H:%M:%S}', {done}, {version})"
    )


def _item(eid: str, namespace: str = "", key: str = "") -> str:
    at = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return (
        "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, value,"
        f" requested_at, version) VALUES ('{sw.ORG}', '{eid}', 'shadow_judged', '{namespace}',"
        f" '{key}', '', '{at:%Y-%m-%d %H:%M:%S}', 1)"
    )


def _eid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_listing_answers_the_completed_unmarked_speaker_erasures_oldest_first() -> None:
    """Listed: an unmarked completed speaker erasure, one whose judged keys are recorded
    but not its mark, and another org's, oldest request first. Not listed: a marked one,
    an unfinished one, one whose later version runs again, a reversed one, another
    scope's, and one requested before the days asked."""
    ch = LocalCH(
        ddl("erasure_requests"),
        ddl("erasure_reversals"),
        ddl("speaker_erasure_items"),
        _request(_eid(1)),
        _request(_eid(2)),
        _item(_eid(2), sw.NS, "a key it judged"),
        _request(_eid(3), org="other", days_ago=3),
        _request(_eid(4)),
        _item(_eid(4)),
        _request(_eid(5), status="in_progress"),
        _request(_eid(6)),
        _request(_eid(6), status="in_progress", version=2),
        _request(_eid(7)),
        "INSERT INTO loom.erasure_reversals (erasure_id, org, scope_type, scope_value,"
        f" memory_id, memory_key) VALUES ('{_eid(7)}', '{sw.ORG}', 'speaker', '', 'm1', 'k1')",
        _request(_eid(8), scope_type="user"),
        _request(_eid(9), days_ago=40),
    )
    listed = await erasure_ledger.unjudged_speaker_erasures("shadow_judged", 30, 20, ch=ch)
    assert [(r["org"], r["eid"]) for r in listed] == [
        ("other", _eid(3)),
        (sw.ORG, _eid(1)),
        (sw.ORG, _eid(2)),
    ]
    wider = await erasure_ledger.unjudged_speaker_erasures("shadow_judged", 89, 1, ch=ch)
    assert [r["eid"] for r in wider] == [_eid(9)]
