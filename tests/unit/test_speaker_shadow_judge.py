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

A defect these fail on: a recovery pass that leaves such a decision, or one a label's
removal moved back under the namespace's name since the request (within the writers' clock
margin), or writes no audit row of what it did; a judgement that purges one a person wrote
or restored since the erasure completed, under either name, or scrubs a version they
wrote, or leaves the quotes of one whose records it cannot judge by, or takes a record
from before the completion that no memory version states for one written since; one that
leaves one only a tag, a label or the extractor wrote since, a version mining placed since
or a record written with no row included, or keeps its earlier quoting versions
unscrubbed; one that purges a key written again between two judgements, or stops a purge
begun for a record written at the key since or for a delete that leaves no row of it, or
judges a key found again after its purge began by such a record, or records a purge a
replay of the step would run after a keep; one that purges, once the walk no longer finds
it, a key whose row lives in a status no read serves or that a person wrote since the
completion and then deleted, or counts one kept with its quotes of the person left; one
that purges one that quotes another person, another writer's, or one the erasure judged
under the namespace's name; one that marks the erasure while a purge waits, or loses the
key whose purge a run left unconfirmed; one that purges a decision outside the erasure's
reach rather than record it; one that judges an erasure again once it is marked; a walk
that misses a mirror's pages or a quote shorter than a run; a pass that one erasure's
failure stops, that a keep storage refuses fails, or that judges under Postgres an erasure
its ledger does not hold completed; a listing that answers an erasure marked, unfinished,
superseded, of another scope, past its days, outside the ids it is handed or judged within
the back-off, or that puts one whose judgement began before one no judgement began.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.core.naming import shadow_of
from server.erasure.app import speaker_saga
from server.erasure.app.saga import RECOVERY_WORKER_ACTOR
from server.erasure.app.saga_steps import ErasureStepError
from server.erasure.domain.failure_reason import (
    CUT_EVENTS,
    SHADOW_JUDGED_EVENT,
    caller_audit_subject,
)
from server.erasure.domain.step_claims import step_holder
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import pg_ledger, speaker_items
from server.erasure.workers import recovery
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.decision_verdicts import Judged
from server.memory.domain.decision_versions import EdgeRead
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources
from server.observability import audit
from server.observability.store.erasure_audit import SAGA_EVENTS, erasure_rows_shown
from server.settings import settings
from server.workers import pass_context
from tests.unit import speaker_world as sw
from tests.unit._pg_selected import outer_columns, selected
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

URI = "zoom://acme/meetings/planning"
SHADOW = shadow_of(sw.NS)
MIRROR = "acl-0123456789abcdef0123abcd"
# When the erasure completed, after it was requested (`sw.WHEN`).
COMPLETED_S = int(datetime(2026, 10, 3, 9, 0, tzinfo=UTC).timestamp())
COMPLETED_NS = COMPLETED_S * 10**9
BEFORE_NS = COMPLETED_NS - 3600 * 10**9
REQUESTED_NS = int(sw.WHEN.replace(tzinfo=UTC).timestamp()) * 10**9
# The version of the move's tombstone each decision leaves under the namespace's name.
TOMBSTONE = 5


@asynccontextmanager
async def _claim(org: str, erasure_id: str) -> AsyncIterator[None]:
    yield


@dataclasses.dataclass
class _Shadow(sw.World):
    """The world, with the audit rows written: (event type, keywords)."""

    audits: list[tuple[str, dict[str, Any]]] = dataclasses.field(default_factory=list)


def _world(monkeypatch: pytest.MonkeyPatch) -> _Shadow:
    """After the erasure: the preview record of the planning meeting copied under the
    erasure's id (Ana's turn and the runs of her words), its head rewritten to Ben's turn
    alone. The edges keep the quotes mined from revision 2 (`below_head`)."""
    w = _Shadow()
    w.install(monkeypatch)
    said = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    w.copied_preview(said)
    w.below_head(said)
    w.add(sw.meeting(URI, [("Ben Ode", sw.DEMO)], (sw.BEN,), revision=3))
    monkeypatch.setattr(speaker_saga, "saga_claim", _claim)

    async def emit_strict(event_type: str, **kw: Any) -> None:
        w.audits.append((event_type, kw))

    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    monkeypatch.setattr(recovery, "_shadow_listing_at", 0.0)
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
    states `text`, stored in `ns`'s derived shadow (`stored` names another place), its
    head there at `written`; `writer` another writer's (agent, user, session)."""
    f = sw.decision(key, URI, ns=ns)
    if writer is not None:
        f = dataclasses.replace(f, key=(ns, *writer, key))
    w.mined.setdefault((sw.NS, URI), []).append((f, 2, turn))
    w.decision_stored[f.key] = (shadow_of(ns) if stored is None else stored, 7)
    w.decision_versions[f.key] = [sw.version("r1", text, current=True)]
    w.decision_heads[f.key] = (TOMBSTONE, written)
    return f


def _row(eid: str = sw.ERASURE_ID, **request: Any) -> dict[str, Any]:
    """The erasure's completed ledger row, as the listing answers it."""
    return {
        "org": sw.ORG,
        "eid": eid,
        "scope_value": sw.stored(sw.request(preview_id=sw.PREVIEW_ID, **request)),
        "requested_at": sw.WHEN,
        "actor": "human:ada",
        "reference": "T-1",
        "detail": "",
        "completed_s": COMPLETED_S,
    }


def _purged(w: sw.World) -> list[Any]:
    return [k for keys in w.purged_keys for k in keys]


def _marked(w: sw.World, eid: str = sw.ERASURE_ID) -> bool:
    return (eid, speaker_items.SHADOW_JUDGED, "", "") in w.item_store


def _verdict(w: sw.World, f: FoundDecision) -> dict[str, Any]:
    return w.recorded(speaker_items.SHADOW_JUDGED)[speaker_items.key_text(f.key)]


def _counts(w: _Shadow) -> list[tuple[int, int, int]]:
    """The counts of each `erasure.shadow_judged` row written: purged, kept, outside."""
    return [
        (
            kw["subject"]["decisions_purged"],
            kw["subject"]["decisions_kept"],
            kw["subject"]["decisions_outside"],
        )
        for event, kw in w.audits
        if event == "erasure.shadow_judged"
    ]


async def _judge(w: sw.World, row: dict[str, Any] | None = None) -> bool:
    return await speaker_saga.judge_shadow(sw.ORG, sw.ERASURE_ID, row or _row())


def _quiet_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """A recovery pass with no saga to resume or abandon and no tail but the judgement."""

    async def none(**_kw: Any) -> list[Any]:
        return []

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(erasure_ledger, "list_stuck_in_progress", none)
    monkeypatch.setattr(erasure_ledger, "list_unabandoned_exhausted", none)
    monkeypatch.setattr(
        recovery, "record_pass", lambda name: contextlib.nullcontext(SimpleNamespace())
    )
    for part in ("_keep_pg_ledger", "_publish_saga_states", "_settle_owner_notices"):
        monkeypatch.setattr(recovery, part, nothing)


async def test_a_recovery_pass_purges_a_quoting_decision_the_erasure_left_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The erasure completed; the decision quoting Ana sits in the shadow with its edges
    serving. A recovery pass purges it under the erasure, records it, writes the worker's
    hash-only audit row with its counts, and marks the erasure, so the next pass lists it
    no more; a listing that finds none holds the next one back."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    listed: list[tuple[str, str, int, Any]] = []

    bounds: list[int] = []

    async def unjudged(
        kind: str, attempt: str, days: int, limit: int, *, tried_before: int, held: Any = None
    ) -> list[dict[str, Any]]:
        listed.append((kind, attempt, limit, held))
        bounds.append(tried_before)
        return [] if _marked(w) else [_row()]

    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged)
    _quiet_pass(monkeypatch)
    before = time.time_ns()
    first = await recovery.run_pass()
    assert _purged(w) == [f.key]
    # The verdict alone holds the purge: no `decision` item a later step purges by key.
    assert w.decisions() == set() and _marked(w)
    assert first.shadow_judged == 1
    [(event, kw)] = w.audits
    assert (event, kw["org"], kw["namespace"], kw["actor"], kw["request_id"]) == (
        "erasure.shadow_judged",
        sw.ORG,
        "-",
        RECOVERY_WORKER_ACTOR,
        sw.ERASURE_ID,
    )
    assert kw["subject"] == {
        "erasure_id": sw.ERASURE_ID,
        "scope_type": "speaker",
        "decisions_purged": 1,
        "decisions_kept": 0,
        "decisions_outside": 0,
    }
    second = await recovery.run_pass()
    third = await recovery.run_pass()
    assert _purged(w) == [f.key] and second.shadow_judged == third.shadow_judged == 0
    kind, attempt = speaker_items.SHADOW_JUDGED, speaker_items.SHADOW_ATTEMPT
    assert listed == [(kind, attempt, recovery.SHADOW_ERASURES, None)] * 2
    assert len(w.audits) == 1
    # The listing leaves an erasure whose last judgement began within SHADOW_IDLE_S.
    idle = int(recovery.SHADOW_IDLE_S * 10**9)
    assert before - idle <= bounds[0] <= time.time_ns() - idle


async def test_a_decision_only_a_tag_or_the_extractor_wrote_since_the_completion_is_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tag, label, pin or confirm write, or the extractor's, moves the row's version
    past the completion with no person standing behind its words: the decision quoting
    Ana is purged all the same, over the head versions the judgement read."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 5)
    assert await _judge(w)
    assert _purged(w) == [f.key] and _marked(w)
    assert _verdict(w, f) == {
        "purge": True,
        "at": TOMBSTONE,
        "there": COMPLETED_NS + 5,
        "purged": True,
        "rev": 2,
    }


@pytest.mark.parametrize(
    ("actor", "written", "kept"),
    [
        ("human:ada", COMPLETED_NS + 5, True),
        ("worker:decision-cascade", COMPLETED_NS + 5, False),
        ("human:ada", COMPLETED_NS, False),
    ],
)
async def test_a_persons_write_the_authority_holds_and_the_history_lacks_keeps_a_decision(
    monkeypatch: pytest.MonkeyPatch, actor: str, written: int, kept: bool
) -> None:
    """Under the Postgres authority a person's write reaches ClickHouse's history only once
    its delivery lands. The head the judgement reads from the authority is theirs and
    above the completion: the decision is kept, only its quoting version written before
    the completion scrubbed. A worker's head, or a person's at the completion's instant,
    keeps nothing: that decision, quoting Ana, goes."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, written=written)
    w.head_actors[f.key] = actor
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(BEFORE_NS,)),
        sw.version("r1", sw.SHIP, current=True, memory_versions=(written,)),
    ]
    assert await _judge(w)
    assert _purged(w) == ([] if kept else [f.key]) and _marked(w)
    if kept:
        assert w.kept_changes == [
            ("restamp", f.key, (["r0"], [])),
            ("scrub", f.key, {"r0": [BEFORE_NS]}),
        ]
    assert _counts(w) == [(0, 1, 0) if kept else (1, 0, 0)]


@pytest.mark.parametrize("current", ["edited", "restored"])
async def test_a_decision_a_person_wrote_since_the_completion_is_kept_its_earlier_versions_scrubbed(
    monkeypatch: pytest.MonkeyPatch, current: str
) -> None:
    """A person's write since the completion (an edit, or a restore of the quoting text)
    is theirs: the decision is kept whatever it quotes, and of its earlier versions that
    quote Ana only the one written before the completion is scrubbed, not the one the
    person wrote after it. A person's write at the completion's own instant is the
    erasure's to judge: that decision, quoting Ana, goes."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 5)
    text = "Ship it later" if current == "edited" else sw.SHIP
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(BEFORE_NS,)),
        sw.version("r1", sw.SHIP, memory_versions=(COMPLETED_NS + 3,)),
        sw.version("r2", text, current=True, memory_versions=(COMPLETED_NS + 5,)),
    ]
    w.people_written[f.key] = COMPLETED_NS + 5
    at = _mined(w, "d0", 1, sw.SHIP)
    w.people_written[at.key] = COMPLETED_NS
    assert await _judge(w)
    assert _purged(w) == [at.key] and w.decisions() == set()
    assert w.kept_changes == [
        ("restamp", f.key, (["r0"], [])),
        ("scrub", f.key, {"r0": [BEFORE_NS]}),
    ]
    assert _verdict(w, f)["purge"] is False
    assert _marked(w) and _counts(w) == [(1, 1, 0)]


@pytest.mark.parametrize("written", [BEFORE_NS, COMPLETED_NS + 7])
async def test_a_kept_decisions_earlier_quoting_version_is_scrubbed(
    monkeypatch: pytest.MonkeyPatch, written: int
) -> None:
    """A decision whose earlier version quotes Ana and whose current one does not is
    kept, as the erasure keeps one, its earlier version scrubbed: also when the extractor
    derived the key again since the completion."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, written=written)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(3,)),
        sw.version("r1", "Ship it later", current=True, memory_versions=(written,)),
    ]
    assert await _judge(w)
    assert _purged(w) == [] and w.decisions() == set()
    assert w.kept_changes == [("restamp", f.key, (["r0"], [])), ("scrub", f.key, {"r0": [3]})]
    assert speaker_items.key_text(f.key) in w.recorded(speaker_items.DECISION_KEPT)
    assert _counts(w) == [(0, 1, 0)]


@pytest.mark.parametrize("whose", ["another-persons-words", "another-writer", "name-here"])
async def test_a_decision_the_erasure_does_not_own_stays(
    monkeypatch: pytest.MonkeyPatch, whose: str
) -> None:
    """Beside the one quoting Ana, a decision that quotes Ben's turn, another writer's
    decision quoting Ana (the erasure purges only the extractor's, and it has no earlier
    version to scrub), and one whose row serves under the namespace's name are not
    purged: one served there that no label's removal moved back since the request is the
    erasure's own, which it judged."""
    w = _world(monkeypatch)
    hers = _mined(w, "d1", 1, sw.SHIP)
    if whose == "another-persons-words":
        other = _mined(w, "d2", 2, sw.DEMO)
    elif whose == "another-writer":
        other = _mined(w, "d2", 1, sw.SHIP, writer=("bot", "u1", "-"))
    else:
        other = _mined(w, "d2", 1, sw.SHIP, stored=sw.NS)
    assert await _judge(w)
    assert _purged(w) == [hers.key] and w.decisions() == set()
    assert w.kept_changes == []
    judged = w.recorded(speaker_items.SHADOW_JUDGED)
    assert (speaker_items.key_text(other.key) in judged) is (whose != "name-here")


async def test_a_purge_left_unconfirmed_holds_the_mark_and_goes_at_the_next_judgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge that leaves its key unconfirmed has taken the decision's heads, so no read
    finds it again: the erasure stays unmarked with its attempt recorded, and the next
    judgement purges the key by its record."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.unconfirmed = {f.key}
    assert not await _judge(w)
    assert _purged(w) == [f.key] and not _marked(w) and w.audits == []
    attempt = (sw.ERASURE_ID, speaker_items.SHADOW_JUDGED, "", speaker_items.SHADOW_ATTEMPT)
    assert attempt in w.item_store
    w.unconfirmed = set()
    assert await _judge(w)
    assert _purged(w) == [f.key, f.key] and _marked(w)
    assert _counts(w) == [(1, 0, 0)]


async def test_a_confirmed_purge_is_recorded_and_not_purged_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One judgement purges d1 and leaves d2's purge unconfirmed, so the erasure stays
    unmarked, and records d1's purge as confirmed. A write then stores d1 again: the next
    judgement purges d2 alone, leaves the new d1, marks the erasure, and counts both as
    purged, as the first judgement deleted d1's rows."""
    w = _world(monkeypatch)
    d1 = _mined(w, "d1", 1, sw.SHIP)
    d2 = _mined(w, "d2", 1, sw.SHIP)
    w.unconfirmed = {d2.key}
    assert not await _judge(w)
    assert w.purged_keys == [[d1.key, d2.key]] and not _marked(w)
    assert _verdict(w, d1)["purged"] is True and "purged" not in _verdict(w, d2)
    w.unconfirmed = set()
    w.decision_heads[d1.key] = (TOMBSTONE, COMPLETED_NS + 9)
    assert await _judge(w)
    assert w.purged_keys == [[d1.key, d2.key], [d2.key]] and _marked(w)
    assert w.decision_heads[d1.key] == (TOMBSTONE, COMPLETED_NS + 9)
    assert _counts(w) == [(2, 0, 0)]


async def test_a_key_stored_again_after_its_purge_was_left_unconfirmed_is_judged_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One judgement leaves d1's purge unconfirmed (its heads are gone, so the walk no
    longer finds it) and confirms d2's. The extractor then stores d1 again in the shadow:
    its edges still serve, so the next walk finds it, judges it again from its current row
    and purges it over the heads it read then, and the erasure is marked with both
    counted as purged."""
    w = _world(monkeypatch)
    d1 = _mined(w, "d1", 1, sw.SHIP)
    d2 = _mined(w, "d2", 1, sw.SHIP)
    w.unconfirmed = {d1.key}
    assert not await _judge(w)
    assert w.purged_keys == [[d1.key, d2.key]] and not _marked(w)
    w.unconfirmed = set()
    again = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 9)
    w.decision_heads[again.key] = (None, COMPLETED_NS + 9)
    assert await _judge(w)
    assert w.purged_keys == [[d1.key, d2.key], [d1.key]] and _marked(w)
    assert _verdict(w, d1) == {
        "purge": True,
        "at": None,
        "there": COMPLETED_NS + 9,
        "purged": True,
        "rev": 3,
    }
    assert _counts(w) == [(2, 0, 0)]


async def test_a_persons_write_between_the_walk_and_the_purge_keeps_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ana's colleague edits d1 in the shadow after the walk judged it for the purge: the
    purge finds the head there moved before it deletes anything under either name, so d1
    keeps its rows, records and edges, and is recorded as moved. The next walk finds it,
    judges it again as the colleague's since the completion, and keeps it with only its
    quoting version from before the completion scrubbed."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.settle_writes[f.key] = (COMPLETED_NS + 7, "human:ben")
    assert not await _judge(w)
    assert _purged(w) == [] and not _marked(w)
    assert _verdict(w, f) == {"moved": True, "rev": 2}
    # The edit, as the next walk reads the decision's versions and history.
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(3,)),
        sw.version("r1", "Ship it later", current=True, memory_versions=(COMPLETED_NS + 7,)),
    ]
    w.people_written[f.key] = COMPLETED_NS + 7
    assert await _judge(w)
    assert _purged(w) == [] and _marked(w)
    assert _verdict(w, f) == {
        "purge": False,
        "at": TOMBSTONE,
        "there": COMPLETED_NS + 7,
        "rev": 3,
    }
    assert w.kept_changes == [("restamp", f.key, (["r0"], [])), ("scrub", f.key, {"r0": [3]})]
    assert _counts(w) == [(0, 1, 0)]


async def test_a_persons_write_after_the_purge_took_its_records_is_kept_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's write of d1 in the shadow lands after the purge's deletes under the
    namespace's name, which took its records, beside a record written with no row:
    the purge keeps its rows there, leaves it unconfirmed and answers it as written
    since, recorded as moved. The next walk finds it written by a person since the
    completion with no record version reaching back to it, so it is judged over its
    texts: its edges' quotes of Ana's words are emptied and its memory versions up to the
    completion redacted, and it stays with the person's version."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    late = COMPLETED_NS + 60 * 10**9
    w.late_writes[f.key] = (late, "human:ben", "Ship it later")
    assert not await _judge(w)
    assert _purged(w) == [f.key] and not _marked(w)
    assert _verdict(w, f) == {"moved": True, "rev": 2}
    assert w.kept_changes == []
    assert await _judge(w)
    assert _purged(w) == [f.key] and _marked(w)
    assert w.kept_changes == [("whole", f.key, (COMPLETED_NS, [sw.SHIP]))]
    assert _verdict(w, f) == {"purge": False, "at": None, "there": late, "rev": 3}
    assert _counts(w) == [(0, 1, 0)]


async def test_a_replay_of_the_decisions_step_after_a_keep_leaves_the_persons_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first judgement meant to purge d1 and a person's write there stopped the purge;
    the next kept it as theirs. Fails when the judgement recorded a `decision` item for
    d1: a replay of `speaker.decisions` after a restore purges every such item by key,
    checking no head version, and the census counts d1's rows as residue. The purge
    lives in the verdict alone, so the replay purges nothing and the census finds
    nothing of d1."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.stored_keys.add(f.key)
    w.settle_writes[f.key] = (COMPLETED_NS + 7, "human:ben")
    assert not await _judge(w)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(3,)),
        sw.version("r1", "Ship it later", current=True, memory_versions=(COMPLETED_NS + 7,)),
    ]
    w.people_written[f.key] = COMPLETED_NS + 7
    assert await _judge(w)
    assert _verdict(w, f)["purge"] is False and w.decisions() == set()
    replay = sw.run_of(str(_row()["scope_value"]), replay=True, restored=True)
    await speaker_saga.step_decisions(replay)
    assert _purged(w) == [] and f.key in w.stored_keys
    residue: dict[str, int] = {}
    await speaker_saga._decision_residue(replay, residue)
    assert residue == {}


async def test_a_decision_moved_back_under_the_namespaces_name_since_the_request_is_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label's removal moved d1 back under the namespace's name after the erasure
    completed, and d0 after it was requested but before it completed: a build whose
    finder read that name alone may have read d0's page before the move, and found
    neither while it sat in the shadow; the move's tombstone there says so. Fails when the
    walk judges only the decisions stored in the shadow, or those moved back since the
    completion: both, quoting Ana, are purged over the heads read. d3, moved back before
    the request, was served under the namespace's name when the saga read its page."""
    w = _world(monkeypatch)
    back = _mined(w, "d1", 1, sw.SHIP, stored=sw.NS)
    w.moved_back[back.key] = COMPLETED_NS + 3
    w.decision_heads[back.key] = (COMPLETED_NS + 3, COMPLETED_NS + 3)
    during = _mined(w, "d0", 1, sw.SHIP, stored=sw.NS)
    w.moved_back[during.key] = BEFORE_NS
    w.decision_heads[during.key] = (BEFORE_NS, BEFORE_NS)
    before = _mined(w, "d3", 1, sw.SHIP, stored=sw.NS)
    w.moved_back[before.key] = REQUESTED_NS - 7200 * 10**9
    assert await _judge(w)
    assert _purged(w) == [during.key, back.key] and _marked(w)
    assert _verdict(w, back) == {
        "purge": True,
        "at": COMPLETED_NS + 3,
        "there": COMPLETED_NS + 3,
        "purged": True,
        "rev": 2,
    }
    assert _verdict(w, during)["purged"] is True
    assert speaker_items.key_text(before.key) not in w.recorded(speaker_items.SHADOW_JUDGED)
    assert _counts(w) == [(2, 0, 0)]


async def test_a_decision_moved_back_that_a_person_wrote_under_the_namespaces_name_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """d2 and d4, moved back under the namespace's name since the completion, are Ben's:
    he restored each to its quoting text there, d2 as the namespace's history holds it and
    d4 as the authority's head there holds it, which the history lacks yet. Fails when
    the judgement reads a person's writes in the shadow alone: each is kept, with only
    its quoting version from before the completion scrubbed."""
    w = _world(monkeypatch)
    history = _mined(w, "d2", 1, sw.SHIP, stored=sw.NS)
    head = _mined(w, "d4", 1, sw.SHIP, stored=sw.NS)
    for f, at in ((history, COMPLETED_NS + 5), (head, COMPLETED_NS + 6)):
        w.moved_back[f.key] = COMPLETED_NS + 3
        w.decision_heads[f.key] = (at, COMPLETED_NS + 3)
        w.decision_versions[f.key] = [
            sw.version("r0", sw.SHIP, memory_versions=(BEFORE_NS,)),
            sw.version("r1", sw.SHIP, current=True, memory_versions=(at,)),
        ]
    w.people_written_here[history.key] = COMPLETED_NS + 5
    w.head_actors_here[head.key] = "human:ben"
    assert await _judge(w)
    assert _purged(w) == [] and _marked(w)
    assert w.kept_changes == [
        ("restamp", history.key, (["r0"], [])),
        ("scrub", history.key, {"r0": [BEFORE_NS]}),
        ("restamp", head.key, (["r0"], [])),
        ("scrub", head.key, {"r0": [BEFORE_NS]}),
    ]
    assert _verdict(w, history)["purge"] is False and _verdict(w, head)["purge"] is False
    assert _counts(w) == [(0, 2, 0)]


async def test_a_record_written_with_no_row_since_the_completion_is_the_extractors_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ben wrote d1's record again, restating its quote of Ana in a text of his own, at
    the extractor's identity and with no row, after the completion: no head moved and no
    history holds his write, and d1's row still states its earlier version. Fails when
    the judgement keeps d1 as a person's write: it would stay served quoting Ana, a scrub
    of that version being refused as the row's live head. Judged as the extractor's
    version, as the saga's decisions step judges it, d1 is purged with the record."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    since = datetime.fromtimestamp(COMPLETED_S + 60, UTC)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(BEFORE_NS,)),
        sw.version("r1", f"{sw.SHIP}, as Ana said", current=True, written_at=since),
    ]
    assert await _judge(w)
    assert _purged(w) == [f.key] and _marked(w)
    assert _verdict(w, f)["purge"] is True and w.kept_changes == []
    assert _counts(w) == [(1, 0, 0)]


@pytest.mark.parametrize("edge", ["named", "re-pointed", "never-landed"])
async def test_a_version_mining_placed_since_the_completion_leaves_the_decision_the_extractors(
    monkeypatch: pytest.MonkeyPatch, edge: str
) -> None:
    """A document mined since the completion placed a change said before d1's current
    version: a version in d1's history, a record with no row written after the
    completion. Its document's edge names it, or names the version a later placement from
    the same document put in its place, or never landed. Fails when the judgement takes
    such a version for a record a person wrote: d1, moved back under the namespace's name
    since the request, would be kept with its current version quoting Ana. It is purged
    over the heads read."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, stored=sw.NS)
    w.moved_back[f.key] = COMPLETED_NS + 3
    w.decision_heads[f.key] = (COMPLETED_NS + 3, COMPLETED_NS + 3)
    placed = datetime.fromtimestamp(COMPLETED_S + 60, UTC)
    history = [sw.version("h1", "Hold the export until the audit", written_at=placed)]
    if edge == "named":
        history = [dataclasses.replace(history[0], edges=(_placed_edge("h1"),))]
    elif edge == "re-pointed":
        later = sw.version("h2", "Hold the export until the review", written_at=placed)
        history.append(dataclasses.replace(later, edges=(_placed_edge("h2"),)))
    w.decision_versions[f.key] = [
        *history,
        sw.version("r1", sw.SHIP, current=True, memory_versions=(BEFORE_NS,)),
    ]
    assert await _judge(w)
    assert _purged(w) == [f.key] and _marked(w)
    assert _verdict(w, f)["purge"] is True and w.kept_changes == []
    assert _counts(w) == [(1, 0, 0)]


def _placed_edge(record_id: str) -> EdgeRead:
    """The edge of a document whose change mining placed as the version `record_id`."""
    return EdgeRead(
        doc_namespace=sw.NS,
        source_uri="zoom://acme/meetings/review",
        origin="meeting",
        state="live",
        scope="",
        stance="changes",
        said_at=None,
        speaker="",
        speaker_keys=(),
        quotes=(),
        record_ids=(record_id,),
    )


@pytest.mark.parametrize("stored", ["shadow", "moved-back"])
async def test_a_record_written_after_the_purge_began_goes_with_the_key(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """d1's purge deleted its rows and records under the namespace's name, and its history
    there is still being deleted, so the key is left unconfirmed; Ben then wrote a record
    at the key with no row. Fails when the next judgement takes that record for a write
    that moves the key: it would count d1 kept with its edges live and its rows under the
    shadow's name left. The purge begun runs on to confirmation, the record with it: the
    key is purged, its heads under both names gone and its edges with them."""
    w = _world(monkeypatch)
    if stored == "shadow":
        f = _mined(w, "d1", 1, sw.SHIP)
    else:
        f = _mined(w, "d1", 1, sw.SHIP, stored=sw.NS)
        w.moved_back[f.key] = COMPLETED_NS + 3
        w.decision_heads[f.key] = (COMPLETED_NS + 3, COMPLETED_NS + 3)
    since = datetime.fromtimestamp(COMPLETED_S + 600, UTC)
    w.unconfirmed = {f.key}
    w.after_deletes[f.key] = [
        sw.version("r9", "Ship once the audit is done", current=True, written_at=since)
    ]
    assert not await _judge(w)
    assert _purged(w) == [f.key] and not _marked(w)
    assert _verdict(w, f)["purge"] is True and "moved" not in _verdict(w, f)
    w.unconfirmed = set()
    assert await _judge(w)
    assert _purged(w) == [f.key, f.key] and _marked(w)
    assert _verdict(w, f)["purged"] is True and w.kept_changes == []
    # No head under either name, and no edge the walk could find it by.
    assert f.key not in w.decision_heads
    assert all(m[0].key != f.key for m in w.mined[(sw.NS, URI)])
    assert _counts(w) == [(1, 0, 0)]


async def test_a_key_found_again_after_its_purge_began_is_judged_by_no_later_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """d1's purge deleted its head and records under the namespace's name and left its
    served row in the shadow, the key unconfirmed; Ben then wrote a record at the key
    with no row that quotes nobody. Fails when the next walk, which finds d1 again by that
    row, judges it by that record: d1 would be kept with its row in the shadow still
    quoting Ana, or kept whole as a person's write. With no record left that stood by the
    completion, it is judged over its row's texts and purged."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, current=True, memory_versions=(BEFORE_NS,))
    ]
    since = datetime.fromtimestamp(COMPLETED_S + 600, UTC)
    w.there_left = {f.key}
    w.after_deletes[f.key] = [
        sw.version("r9", "Ship once the audit is done", current=True, written_at=since)
    ]
    assert not await _judge(w)
    assert _purged(w) == [f.key] and not _marked(w)
    assert w.decision_heads[f.key] == (None, BEFORE_NS)
    assert await _judge(w)
    assert _purged(w) == [f.key, f.key] and _marked(w)
    assert _verdict(w, f)["purged"] is True and w.kept_changes == []
    assert _counts(w) == [(1, 0, 0)]


@pytest.mark.parametrize("write", ["delete", "edit"])
async def test_a_delete_in_the_shadow_after_the_purge_began_does_not_stop_it(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """d1's purge took its head and records under the namespace's name and left its row
    in the shadow, the key unconfirmed; Ben then deleted d1 there, or edited it. Either
    write moves the head there, so the next purge call leaves d1 as written since and
    records it as moved, and no walk finds it again: no read serves a tombstone, and the
    edited row's edges no longer serve the meeting. Fails when `moved` then stands for
    the delete: d1 would be counted kept, its edges live and its versions and tombstone
    under the shadow's name holding Ana's words. With no row of d1 left under either name
    and nothing Ben wrote in it, the judgement after it purges d1 over the heads it reads
    then. The edited row lives, so d1 is kept whole: its quotes of Ana's words emptied and
    its versions up to the completion redacted."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.decision_texts[f.key] = [sw.SHIP]
    w.there_left = {f.key}
    assert not await _judge(w)
    assert _purged(w) == [f.key] and not _marked(w)
    w.decision_heads[f.key] = (None, COMPLETED_NS + 9)
    w.head_actors[f.key] = "human:ben"
    if write == "delete":
        w.unserved.add(f.key)
        w.tombstones[f.key] = (True, True)
    else:
        w.edges_off.add(f.key)
    assert not await _judge(w)
    assert _purged(w) == [f.key] and _verdict(w, f) == {"moved": True, "rev": 2}
    assert await _judge(w)
    assert _marked(w)
    if write == "edit":
        assert _purged(w) == [f.key] and w.decision_heads[f.key] == (None, COMPLETED_NS + 9)
        assert w.kept_changes == [("whole", f.key, (COMPLETED_NS, [sw.SHIP]))]
        assert _counts(w) == [(0, 1, 0)]
        return
    assert _purged(w) == [f.key, f.key]
    assert _verdict(w, f) == {
        "purge": True,
        "at": None,
        "there": COMPLETED_NS + 9,
        "purged": True,
        "rev": 3,
    }
    assert f.key not in w.decision_heads and _counts(w) == [(1, 0, 0)]


async def test_a_persons_write_they_then_deleted_is_kept_when_the_walk_no_longer_finds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ben writes d1 in the shadow after the judgement read it for the purge, so the purge
    finds its head there moved and records it as moved; before the next walk he deletes
    it, and no walk finds a tombstone. Fails when the settlement purges d1 because no row
    of it lives: his version above the completion, which his delete left in the history,
    would go with the rest. Ben wrote content there since the completion, so d1 is kept
    whole, its quotes of Ana's words emptied and its versions up to the completion
    redacted, as a walk that found it between his write and his delete would keep it."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.decision_texts[f.key] = [sw.SHIP, "Ship it later"]
    w.settle_writes[f.key] = (COMPLETED_NS + 7, "human:ben")
    assert not await _judge(w)
    assert _purged(w) == [] and _verdict(w, f) == {"moved": True, "rev": 2}
    w.people_written[f.key] = COMPLETED_NS + 7
    w.decision_heads[f.key] = (TOMBSTONE, COMPLETED_NS + 9)
    w.tombstones[f.key] = (True, True)
    w.unserved.add(f.key)
    assert await _judge(w)
    assert _purged(w) == [] and _marked(w)
    assert w.kept_changes == [("whole", f.key, (COMPLETED_NS, [sw.SHIP]))]
    assert _counts(w) == [(0, 1, 0)]


@pytest.mark.parametrize(
    ("heads", "tombstones", "purged"),
    [
        ((COMPLETED_NS + 8, COMPLETED_NS + 7), (False, True), False),
        ((COMPLETED_NS + 8, COMPLETED_NS + 7), (True, True), True),
        ((TOMBSTONE, COMPLETED_NS + 8), (True, False), False),
        ((None, COMPLETED_NS + 8), (False, True), True),
    ],
    ids=["live-here", "deleted-here", "rejected-there", "deleted-there"],
)
async def test_a_moved_key_the_walk_no_longer_finds_is_purged_only_when_no_row_of_it_lives(
    monkeypatch: pytest.MonkeyPatch,
    heads: tuple[int | None, int],
    tombstones: tuple[bool, bool],
    purged: bool,
) -> None:
    """d1's purge found its head in the shadow moved, by no person's write, and recorded
    it as moved; the walk no longer finds it (its edges or its row no longer serve). Its
    heads then: a live row under the namespace's name beside the move's tombstone in the
    shadow, a delete's tombstone there beside it, a row in the shadow in a status no read
    serves (rejected), or a delete's tombstone in the shadow. Fails when the settlement
    reads one head alone, or purges a row that lives but no read serves: d1 is purged
    only when each head is a tombstone or gone, and kept whole otherwise."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.decision_texts[f.key] = [sw.SHIP]
    w.settle_writes[f.key] = (COMPLETED_NS + 7, "worker:decision-cascade")
    assert not await _judge(w)
    assert _verdict(w, f) == {"moved": True, "rev": 2}
    w.decision_heads[f.key] = heads
    w.tombstones[f.key] = tombstones
    w.unserved.add(f.key)
    w.edges_off.add(f.key)
    assert await _judge(w)
    assert _marked(w)
    if purged:
        assert _purged(w) == [f.key] and w.kept_changes == []
        assert _verdict(w, f)["purged"] is True and _counts(w) == [(1, 0, 0)]
    else:
        assert _purged(w) == [] and _verdict(w, f) == {"moved": True, "rev": 2}
        assert w.kept_changes == [("whole", f.key, (COMPLETED_NS, [sw.SHIP]))]
        assert _counts(w) == [(0, 1, 0)]


async def test_a_keep_storage_refuses_leaves_the_erasure_unmarked_and_fails_no_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """d1's current version quotes nobody, and the version its row still states quotes
    Ana, so the keep scrubs a version the row states as its live head, which a redaction
    refuses (as after a record written with no row replaced the current version). Fails
    when the refusal fails the recovery pass, which feeds the worker's failure streak on
    every pass until the erasure's records expire, or when the erasure is marked with the
    key unscrubbed: the pass notes no failure and counts the erasure as waiting, the
    erasure stays unmarked with the key's verdict as it was, and a later judgement whose
    scrub goes through marks it."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP, memory_versions=(BEFORE_NS,)),
        sw.version("r1", "Ship it later", current=True),
    ]
    w.stamp_left = 1
    failures: list[str] = []

    async def unjudged(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [_row()]

    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": failures.append(what))
    result = recovery.RecoveryResult()
    await recovery._judge_shadows(result)
    assert result.shadow_judged == 0 and result.shadow_waiting == 1 and failures == []
    assert not _marked(w) and w.audits == [] and _purged(w) == []
    assert _verdict(w, f) == {"purge": False, "at": TOMBSTONE, "there": BEFORE_NS, "rev": 1}
    w.stamp_left = 0
    assert await _judge(w)
    assert _marked(w) and _purged(w) == [] and _counts(w) == [(0, 1, 0)]
    assert w.kept_changes[-1] == ("scrub", f.key, {"r0": [BEFORE_NS]})


async def test_a_decision_moved_back_within_the_clock_margin_of_the_request_is_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """d1's move back under the namespace's name is stamped 30 seconds before the request
    by a writer whose clock runs behind the ledger's. Fails when the move back is bounded
    by the request itself, with no margin for the writers' clocks: d1, quoting Ana, is
    judged and purged."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, stored=sw.NS)
    moved = REQUESTED_NS - 30 * 10**9
    w.moved_back[f.key] = moved
    w.decision_heads[f.key] = (moved, moved)
    assert await _judge(w)
    assert _purged(w) == [f.key] and _marked(w)
    assert _counts(w) == [(1, 0, 0)]


async def test_a_version_no_memory_version_states_is_judged_by_when_its_record_was_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ben edited d1 in the shadow since the completion; its earlier version, quoting Ana,
    is a record a retention window left with no memory version. Fails when that version
    counts as written since for having none: d1 would be judged whole over its texts,
    which no longer quote her, and the record would keep her words. Its record was written
    before the completion, so d1 is judged version by version and that version scrubbed."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 7)
    w.decision_versions[f.key] = [
        sw.version("r0", sw.SHIP),
        sw.version("r1", "Ship it later", current=True, memory_versions=(COMPLETED_NS + 7,)),
    ]
    w.people_written[f.key] = COMPLETED_NS + 7
    assert await _judge(w)
    assert _purged(w) == [] and _marked(w)
    assert w.kept_changes == [("restamp", f.key, (["r0"], [])), ("scrub", f.key, {"r0": []})]
    assert _counts(w) == [(0, 1, 0)]


async def test_a_decision_with_no_record_version_a_person_wrote_is_kept_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision with no record version, whose row in the shadow a person wrote since the
    completion and whose edges quote Ana, is not purged: the quotes of Ana's words are
    emptied and its memory versions up to the completion redacted; one the extractor
    wrote is purged whole."""
    w = _world(monkeypatch)
    hers = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 5)
    mined = _mined(w, "d2", 1, sw.SHIP)
    for f in (hers, mined):
        w.decision_versions[f.key] = []
        w.decision_texts[f.key] = [sw.SHIP, "the team agreed"]
        w.judged[f.key] = Judged("", versioned=False)
    w.head_actors[hers.key] = "human:ada"
    assert await _judge(w)
    assert _purged(w) == [mined.key] and _marked(w)
    assert w.kept_changes == [("whole", hers.key, (COMPLETED_NS, [sw.SHIP]))]
    assert _verdict(w, hers) == {
        "purge": False,
        "at": TOMBSTONE,
        "there": COMPLETED_NS + 5,
        "rev": 1,
    }
    assert _counts(w) == [(1, 1, 0)]


async def test_a_whole_keep_storage_refuses_fails_no_pass_and_is_kept_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ada wrote d1, which has no record version, in the shadow since the completion, and
    its edges quote Ana: the walk keeps it whole, and storage leaves a quote of it (an
    edge rewritten since its read). Fails when that refusal fails the recovery pass: the
    pass notes no failure and counts the erasure as waiting, d1 recorded `whole`, and
    once its edges no longer serve the meeting, a later judgement keeps it whole again
    from every edge of it and marks the erasure."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP, written=COMPLETED_NS + 5)
    w.decision_versions[f.key] = []
    w.decision_texts[f.key] = [sw.SHIP, "the team agreed"]
    w.judged[f.key] = Judged("", versioned=False)
    w.head_actors[f.key] = "human:ada"
    w.stamp_left = 1
    failures: list[str] = []

    async def unjudged(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [_row()]

    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": failures.append(what))
    result = recovery.RecoveryResult()
    await recovery._judge_shadows(result)
    assert result.shadow_waiting == 1 and failures == [] and not _marked(w)
    assert _verdict(w, f) == {"whole": True, "rev": 1} and _purged(w) == []
    w.stamp_left = 0
    w.edges_off.add(f.key)
    assert await _judge(w)
    assert _marked(w) and _purged(w) == [] and _counts(w) == [(0, 1, 0)]
    assert w.kept_changes[-1] == ("whole", f.key, (COMPLETED_NS, [sw.SHIP]))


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
    assert _verdict(w, f) == {"outside": True, "rev": 1}
    assert _counts(w) == [(0, 0, 1)]


async def test_a_marked_erasure_is_not_judged_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """An erasure another process marked after both listed it: the judgement records its
    attempt, finds the mark, and reads and writes nothing more."""
    w = _world(monkeypatch)
    _mined(w, "d1", 1, sw.SHIP)
    w.item_store[(sw.ERASURE_ID, speaker_items.SHADOW_JUDGED, "", "")] = ""
    reads = len(w.calls)
    assert await _judge(w)
    assert _purged(w) == [] and w.calls[reads:] == ["record"]
    assert w.audits == []


async def test_a_mirrors_record_is_walked_a_page_of_runs_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror the request includes has no list of documents, only the runs of the
    person's copies there: the walk reads them RUNS_PAGE at a time and reads the edges of
    each page's documents in the mirror."""
    w = _world(monkeypatch)
    monkeypatch.setattr(speaker_items, "RUNS_PAGE", 1)
    runs = speaker_items.dumps({"runs": ["h"]})
    for uri in ("drive://a", "drive://b"):
        w.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_RUNS, MIRROR, uri)] = runs
    assert await _judge(w, _row(mirrors={MIRROR: "include"}))
    assert [c for c in w.calls if c.startswith("edges:")] == [
        f"edges:{sw.NS}:{URI}",
        f"edges:{MIRROR}:drive://a",
        f"edges:{MIRROR}:drive://b",
    ]
    pages = [r for r in w.item_reads if r[:2] == (speaker_items.PREVIEW_RUNS, MIRROR)]
    assert pages and all(limit == 1 for _k, _n, limit in pages)


async def test_a_quote_shorter_than_a_run_said_under_her_label_is_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision whose edge quotes Ana, by her label, in fewer words than a run holds is
    judged by the whole quote's keyed hash: its version stating those words goes."""
    w = _world(monkeypatch)
    short = "We ship the export"
    f = _mined(w, "d1", 1, short)
    world_edges = decision_sources.edges_of_documents

    async def edges(*a: Any, **kw: Any) -> list[LineageEdge]:
        quote = Quote(short, None, "Ana Ruiz", None, None, None, "")
        return [dataclasses.replace(e, quotes=(quote,)) for e in await world_edges(*a, **kw)]

    monkeypatch.setattr(decision_sources, "edges_of_documents", edges)
    assert await _judge(w)
    assert _purged(w) == [f.key] and _marked(w)


async def test_one_erasures_failure_leaves_it_unmarked_while_the_pass_judges_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first erasure listed cannot be judged (its stored scope does not parse): the
    pass notes the failure, leaves it unmarked for a later pass, and judges the next."""
    w = _world(monkeypatch)
    f = _mined(w, "d1", 1, sw.SHIP)
    bad = {**_row("00000000-0000-0000-0000-000000000009"), "scope_value": "{"}
    failures: list[str] = []

    async def unjudged(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [bad, _row()]

    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": failures.append(what))
    result = recovery.RecoveryResult()
    await recovery._judge_shadows(result)
    assert result.shadow_judged == 1 and failures == ["erasure.shadow_judge"]
    assert _purged(w) == [f.key] and _marked(w) and not _marked(w, str(bad["eid"]))
    # Its attempt is recorded, so the next listing puts it behind those not yet begun.
    attempt = (str(bad["eid"]), speaker_items.SHADOW_JUDGED, "", speaker_items.SHADOW_ATTEMPT)
    assert attempt in w.item_store


async def test_a_claim_another_run_holds_is_no_failure_of_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two copies of the pass overlap during a lease handover and list the same erasure:
    the one that finds its saga's claim held leaves the judgement to the other and notes
    no failure."""
    failures: list[str] = []

    async def unjudged(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [_row()]

    async def judge(org: str, erasure_id: str, row: Any) -> bool:
        busy = speaker_saga.SpeakerRunBusy(
            "another run of this speaker erasure is working",
            holder=step_holder(erasure_id, "other-process"),
            saga=erasure_id,
        )
        raise ErasureStepError("speaker.claim", busy)

    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged)
    monkeypatch.setattr(speaker_saga, "judge_shadow", judge)
    monkeypatch.setattr(recovery, "_shadow_listing_at", 0.0)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": failures.append(what))
    result = recovery.RecoveryResult()
    await recovery._judge_shadows(result)
    assert result.shadow_judged == 0 and failures == []


@pytest.mark.parametrize("held", [False, True])
async def test_under_postgres_only_an_erasure_its_ledger_holds_completed_is_judged(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Under the Postgres authority a judgement's items go with the erasure's row there:
    the listing is handed the ids that ledger holds completed and unmarked within its
    days, so an erasure only ClickHouse holds completed is not judged."""
    asked: list[tuple[int, str]] = []
    handed: list[Any] = []
    judged: list[str] = []

    async def completed(days: int, kind: str) -> list[str]:
        asked.append((days, kind))
        return [sw.ERASURE_ID] if held else []

    async def unjudged(*_a: Any, held: Any = None, **_kw: Any) -> list[dict[str, Any]]:
        handed.append(held)
        return [r for r in [_row()] if held is None or r["eid"] in held]

    async def judge(org: str, erasure_id: str, row: Any) -> bool:
        judged.append(erasure_id)
        return True

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "completed_speaker_ids", completed)
    monkeypatch.setattr(erasure_ledger, "unjudged_speaker_erasures", unjudged)
    monkeypatch.setattr(speaker_saga, "judge_shadow", judge)
    monkeypatch.setattr(recovery, "_shadow_listing_at", 0.0)
    monkeypatch.setattr(pass_context, "time_left", lambda: math.inf)
    await recovery._judge_shadows(recovery.RecoveryResult())
    assert asked == [(settings.erasure_ledger_days, speaker_items.SHADOW_JUDGED)]
    assert handed == [[sw.ERASURE_ID] if held else []]
    assert judged == ([sw.ERASURE_ID] if held else [])


def test_the_audit_rows_counts_are_served_only_to_a_caller_who_reads_counts() -> None:
    """The worker's row counts decisions of namespaces not every reader is served: a caller
    who does not read counts is served its erasure id and scope type, and that the counts
    are withheld."""
    stored = {
        "erasure_id": sw.ERASURE_ID,
        "scope_type": "speaker",
        "decisions_purged": 2,
        "decisions_kept": 1,
        "decisions_outside": 1,
    }
    subject = json.dumps(stored)
    whole = caller_audit_subject(SHADOW_JUDGED_EVENT, subject, org=sw.ORG, reads_counts=True)
    cut = caller_audit_subject(SHADOW_JUDGED_EVENT, subject, org=sw.ORG)
    assert json.loads(whole) == stored
    assert json.loads(cut) == {
        "erasure_id": sw.ERASURE_ID,
        "scope_type": "speaker",
        "counts_withheld": True,
    }
    assert SHADOW_JUDGED_EVENT in CUT_EVENTS


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_audit_row_is_shown_where_its_erasures_started_row_is() -> None:
    """The worker's row is one of the saga's rows by its erasure id: a reader from whom an
    org-wide read hides a namespace the saga's scope names, or who cannot read a
    collection it names, is served neither its `erasure.started` row nor this one."""
    columns = "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
    setup = [
        ddl("audit_log"),
        f"{columns} VALUES ('erasure.started', {{org:String}}, '-', 'w', {{started:String}},"
        " {rid:String})",
        f"{columns} VALUES ({{event:String}}, {{org:String}}, '-', 'w', {{judged:String}},"
        " {rid:String})",
    ]
    scope = json.dumps({"namespaces": ["sales", "col-research"]})
    rows = {
        "org": sw.ORG,
        "rid": sw.ERASURE_ID,
        "event": SHADOW_JUDGED_EVENT,
        "started": json.dumps({"scope_type": "speaker", "scope_value": scope}),
        "judged": json.dumps({"erasure_id": sw.ERASURE_ID, "scope_type": "speaker"}),
    }

    def shown(hidden: list[str], collections: list[str] | None) -> int:
        term, params = erasure_rows_shown(sw.ORG, hidden, collections)
        sql = (
            "SELECT count() AS n FROM loom.audit_log WHERE org = {org:String}"
            f" AND event_type = {{event:String}}{term}"
        )
        return int(run(setup, sql, {**rows, **params})[0]["n"])

    assert SHADOW_JUDGED_EVENT in SAGA_EVENTS
    assert shown([], None) == 1
    assert shown([], ["col-research"]) == 1
    assert shown(["support"], ["col-research"]) == 1
    assert shown([], []) == 0
    assert shown(["sales"], None) == 0


async def test_the_postgres_listing_selects_the_ids_it_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pg_ledger.completed_speaker_ids` binds the days and the mark's kind and answers the
    ids its statement selects, as asyncpg returns them; the statement runs against a real
    Postgres in tests/integration/test_erasure_ledger_fences_pg.py."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return selected(sql, [{"eid": uuid.UUID(sw.ERASURE_ID)}])

    monkeypatch.setattr(pg, "fetch", fetch)
    assert await pg_ledger.completed_speaker_ids(30, speaker_items.SHADOW_JUDGED) == [sw.ERASURE_ID]
    [(sql, args)] = sent
    assert outer_columns(sql) == {"eid"} and args == (30, speaker_items.SHADOW_JUDGED)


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


def _item(eid: str, namespace: str = "", key: str = "", *, version: int = 1) -> str:
    at = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return (
        "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, value,"
        f" requested_at, version) VALUES ('{sw.ORG}', '{eid}', 'shadow_judged', '{namespace}',"
        f" '{key}', '', '{at:%Y-%m-%d %H:%M:%S}', {version})"
    )


def _eid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_listing_answers_the_completed_unmarked_speaker_erasures_unbegun_first() -> None:
    """Listed, with when it completed: an unmarked completed speaker erasure, one whose
    judged keys are recorded but not its mark, and another org's; those no judgement began
    first, oldest request first, then those begun, the earliest begun first. Not listed: a
    marked one, an unfinished one, one whose later version runs again, another scope's,
    one requested before the days asked, one whose last judgement began at or after the
    bound it is handed, and, handed ids, one not among them."""
    attempt = speaker_items.SHADOW_ATTEMPT
    ch = LocalCH(
        ddl("erasure_requests"),
        ddl("speaker_erasure_items"),
        _request(_eid(1)),
        _item(_eid(1), "", attempt, version=20),
        _request(_eid(2)),
        _item(_eid(2), sw.NS, "a key it judged"),
        _request(_eid(3), org="other", days_ago=3),
        _request(_eid(7), days_ago=1),
        _item(_eid(7), "", attempt, version=10),
        _request(_eid(4)),
        _item(_eid(4)),
        _item(_eid(4), "", attempt, version=5),
        _request(_eid(5), status="in_progress"),
        _request(_eid(6)),
        _request(_eid(6), status="in_progress", version=2),
        _request(_eid(8), scope_type="user"),
        _request(_eid(9), days_ago=40),
    )
    kind = speaker_items.SHADOW_JUDGED
    now = 10**6
    listed = await erasure_ledger.unjudged_speaker_erasures(
        kind, attempt, 30, 20, tried_before=now, ch=ch
    )
    assert [(r["org"], r["eid"]) for r in listed] == [
        ("other", _eid(3)),
        (sw.ORG, _eid(2)),
        (sw.ORG, _eid(7)),
        (sw.ORG, _eid(1)),
    ]
    requested = datetime.fromisoformat(str(listed[0]["requested_at"])).replace(tzinfo=UTC)
    assert int(listed[0]["completed_s"]) == requested.timestamp() + 3600
    # One whose last judgement began at or after the bound waits for a later listing.
    backed = await erasure_ledger.unjudged_speaker_erasures(
        kind, attempt, 30, 20, tried_before=20, ch=ch
    )
    assert [r["eid"] for r in backed] == [_eid(3), _eid(2), _eid(7)]
    wider = await erasure_ledger.unjudged_speaker_erasures(
        kind, attempt, 89, 1, tried_before=now, ch=ch
    )
    assert [r["eid"] for r in wider] == [_eid(9)]
    held = [_eid(1), _eid(4), _eid(5), _eid(9)]
    only = await erasure_ledger.unjudged_speaker_erasures(
        kind, attempt, 30, 20, tried_before=now, held=held, ch=ch
    )
    assert [r["eid"] for r in only] == [_eid(1)]
    none = await erasure_ledger.unjudged_speaker_erasures(
        kind, attempt, 30, 20, tried_before=now, held=[], ch=ch
    )
    assert none == []
