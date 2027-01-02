"""The re-derivation of a decision version a privacy removal stripped while another source
still supports it (`server.memory.app.decision_rederive`, its domain and its store): which
versions a removal queues and why the others are purged, that a queued version waits for
the removal's purge with the memory versions it redacts, what a replay of the removal's
pass keeps, how a try ends, fails or waits and when it is tried again, that a row another
copy of the worker moved is left to it, and that a version not stated again by its
deadline is purged whatever its next try. CH-free: every read and write is faked."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import org_registry
from server.core.errors import DocumentLockedError, OverloadedError, PreconditionFailedError
from server.core.hashing import sha256_value
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    OBSERVED_ACCESS,
    KnowledgeSource,
)
from server.llm import customer
from server.memory.app import (
    decision_current,
    decision_gates,
    decision_purge,
    decision_versions_read,
)
from server.memory.app import decision_rederive as app
from server.memory.domain import decision_extract as dx
from server.memory.domain import decision_rederive as rd
from server.memory.domain.decision_removal import VersionStep
from server.memory.domain.lineage import RESTORED, LineageEdge, Quote
from server.memory.store import decision_rederivations as store
from server.memory.store import decision_sources
from server.memory.store.decision_rederivations import Receipt, Rederivation
from server.observability import metrics
from server.settings import settings

ORG = "acme"
KEY = ("team", "decisions", "-", "-", "pricing:annual-plan")
MID = "00000000-0000-0000-0000-0000000000a1"
MEETING = ("team-docs", "meeting://weekly-1")
TICKET = ("team-docs", "ticket://ops-7")
CHAT = ("team-docs", "chat://general/42")
T0 = datetime(2026, 11, 3, 12, tzinfo=UTC)
SAID = "We move every customer to the annual plan from January."


def _async(value: Any) -> Any:
    async def call(*_a: Any, **_k: Any) -> Any:
        return value

    return call


def _row(**over: Any) -> Rederivation:
    base: dict[str, Any] = dict(
        key=KEY,
        record_id="v2",
        removal_id="rm-1",
        cause="privacy_request",
        due_at=T0 + timedelta(hours=24),
        sources=(TICKET,),
        state=rd.PENDING,
        released=True,
        next_at=T0,
        version=10,
    )
    base.update(over)
    return Rederivation(**base)


def _edge(at: tuple[str, str], record_ids: tuple[str, ...], *quotes: str) -> LineageEdge:
    return LineageEdge(
        org=ORG,
        key=KEY,
        doc_namespace=at[0],
        source_uri=at[1],
        memory_id=MID,
        section="",
        doc_revision=1,
        origin="issue",
        item_type="ticket",
        item_time=None,
        quotes=tuple(
            Quote(q, None, "ana", None, None, None, "", record_id=record_ids[0]) for q in quotes
        ),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        record_ids=record_ids,
        stance="author",
    )


def _raising(error: Exception) -> Any:
    async def call(*_a: Any, **_k: Any) -> Any:
        raise error

    return call


def _stopping(reason: str, *, tried: bool = True) -> Any:
    return _raising(app._Stop(reason, tried=tried))


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Every row the store is sent, every audit row, the decision's row each audit row was
    given its label from, and every outcome counted, at a fixed now; the decision's stored
    rows are `_row()`, pending as read."""
    out: dict[str, list[Any]] = {
        "rows": [],
        "audits": [],
        "heads": [],
        "counted": [],
        "stored": [_row()],
    }

    async def write(org: str, rows: Any, **_k: Any) -> None:
        assert org == ORG
        out["rows"].extend(rows)

    async def audit(org: str, namespace: str, args: dict[str, Any], *, row: Any = None) -> None:
        out["audits"].append((namespace, args))
        out["heads"].append(row)

    async def of_key(org: str, key: Any) -> list[Rederivation]:
        return out["stored"]

    monkeypatch.setattr(store, "write", write)
    monkeypatch.setattr(store, "of_key", of_key)
    monkeypatch.setattr(store, "receipt", _async(Receipt(1, 2, 3, 0.25)))
    monkeypatch.setattr(decision_current, "audit_version", audit)
    monkeypatch.setattr(metrics, "record_decision_rederive", out["counted"].append)
    monkeypatch.setattr(app, "utc_now", lambda: T0)
    # No row under the keys' other name: a purge takes both names.
    monkeypatch.setattr(decision_purge, "heads_under_other_name", _async({}))
    return out


# --- the domain -------------------------------------------------------------------------


def test_a_failed_try_waits_a_minute_doubled_each_try_at_most_an_hour() -> None:
    waits = [rd.retry_after(tries).total_seconds() for tries in range(9)]
    assert waits == [60, 120, 240, 480, 960, 1920, 3600, 3600, 3600]


def test_a_removal_s_versions_are_due_a_day_after_it_and_its_cap_bounds_them() -> None:
    assert rd.due_at(T0) == T0 + timedelta(hours=24)
    assert rd.within_cap(0, 1000) == 1000
    assert rd.within_cap(999, 1000) == 1
    assert rd.within_cap(1200, 1000) == 0
    assert rd.within_cap(0, 0) == 0
    # The cap counts the versions a removal queued, never one it purged unqueued.
    assert rd.was_queued(rd.PENDING, "") and rd.was_queued(rd.DONE, "")
    assert rd.was_queued(rd.PURGED, rd.PROVIDER) and rd.was_queued(rd.PURGED, rd.DEADLINE)
    assert not rd.was_queued(rd.PURGED, rd.NOTICE)
    assert not rd.was_queued(rd.PURGED, rd.REMOVAL_CAP)
    assert not rd.was_queued(rd.PURGED, rd.DELETED)
    # A narrowing's row ends `moved` as a removal's ends `purged`, and counts the same.
    assert rd.ended_state(rd.ON_FAIL_MOVE) == rd.MOVED
    assert rd.ended_state(rd.ON_FAIL_PURGE) == rd.PURGED
    assert rd.was_queued(rd.MOVED, rd.DEADLINE) and not rd.was_queued(rd.MOVED, rd.NOTICE)


def test_a_stripped_version_keeps_its_keys_and_states_nothing() -> None:
    record = {
        "category": "pricing",
        "scenario": "Which plan do customers get?",
        "reasoning": "Fewer invoices.",
        "outcome": "Annual plan.",
        "alternatives": ["Monthly plan"],
        "decision_maker": "ana",
        "decision_maker_basis": "stated",
        "owner": "bo",
    }
    out = rd.stripped(record, ("decision_maker",))
    assert out["category"] == "pricing" and out["owner"] == "bo"
    assert all(out[f] == "" for f in ("scenario", "reasoning", "outcome", "alternatives"))
    assert out["decision_maker"] is None and out["decision_maker_basis"] is None
    assert rd.states_nothing(out) and not rd.states_nothing(record)
    # Its history states no text for it either, while it waits.
    assert decision_versions_read.stated_value(out, (), proposed=False) == ""


def test_the_remaining_sources_are_stored_by_address_one_a_line() -> None:
    assert (
        rd.sources_text({TICKET, CHAT}) == "team-docs/chat://general/42\nteam-docs/ticket://ops-7"
    )
    assert rd.ref_of(rd.address_of(CHAT)) == CHAT


def test_a_reply_is_backed_only_by_quotes_found_in_the_remaining_passages() -> None:
    windows = [f"ana: {SAID} bo: agreed."]
    reply = {
        "scenario": "Which plan do customers get?",
        "outcome": "The annual plan, from January.",
        "reasoning": "",
        "alternatives": [],
        "quotes": ["the meeting said so", SAID],
    }
    parsed = dx.parse_restated(json.dumps(reply))
    assert parsed is not None
    grounded = dx.ground_restated(parsed, windows)
    assert grounded is not None and grounded.quotes == (SAID,)
    # A quote the passages lack backs nothing, and an empty outcome states nothing.
    assert dx.ground_restated(parsed, ["bo: agreed."]) is None
    empty = dx.parse_restated(json.dumps({**reply, "outcome": ""}))
    assert empty is not None and dx.ground_restated(empty, windows) is None
    assert dx.parse_restated("not json") is None
    prompt = dx.rederive_prompt({"category": "pricing", "outcome": ""}, windows)
    assert prompt == f"[category]\npricing\n\n[passages 1]\n{windows[0]}"


# --- the store --------------------------------------------------------------------------


def test_a_row_stores_references_only_and_purges_on_a_failure_by_default() -> None:
    row = _row(scrub=(2, 5))
    stored = store._row(ORG, row)
    assert stored["on_fail"] == rd.ON_FAIL_PURGE
    assert stored["sources"] == ["team-docs/ticket://ops-7"] and stored["scrub"] == [2, 5]
    assert set(stored) == set(store.COLUMNS)
    back = store._decode(stored)
    assert back.key == KEY and back.sources == (TICKET,) and back.on_fail == "purge"
    assert back.due_at == row.due_at and back.next_at == row.next_at and back.scrub == (2, 5)
    assert back.released is True
    # A queued row waits for its removal's purge to release it, whatever its next try.
    held = store._decode(store._row(ORG, _row(released=False, next_at=None)))
    assert held.released is False and held.next_at == held.due_at


async def test_the_late_rows_and_the_due_ones_are_read_and_bounded_apart() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return []

    await store.late(T0, 50, refused={"held-org"}, ch=_CH())  # type: ignore[arg-type]
    await store.due(T0, 50, refused={"held-org"}, ch=_CH())  # type: ignore[arg-type]
    (late, late_params), (due, due_params) = sent
    assert all("state = 'pending'" in sql for sql in (late, due))
    # The late rows by deadline; the due ones by their next try, so a row that waited goes
    # behind the rows whose try came before its own.
    assert "ORDER BY due_at, org," in " ".join(late.split())
    assert "ORDER BY next_at, due_at, org," in " ".join(due.split())
    # The state index serves both under FINAL, in the exact mode that keeps each key's
    # newest version.
    assert all(store._PENDING_SETTINGS in sql for sql in (late, due))
    assert "use_skip_indexes_if_final_exact_mode = 1" in store._PENDING_SETTINGS
    # Past the deadline whatever the next try or the release; due only released, and
    # before the deadline.
    assert "AND due_at <= {now:DateTime64(3, 'UTC')}" in late and "next_at <=" not in late
    assert "released AND" not in late
    assert (
        "released AND next_at <= {now:DateTime64(3, 'UTC')}"
        " AND due_at > {now:DateTime64(3, 'UTC')}" in " ".join(due.split())
    )
    assert late_params == due_params
    assert due_params["refused"] == ["held-org"] and due_params["limit"] == 50


# --- what a removal's pass queues -------------------------------------------------------


@pytest.fixture
def judged(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`rederivable`'s reads: the gate open, the removal `rm-1` at T0, the meeting's
    people never told a model reads it (each source asked is noted), and the removal's
    rows so far."""
    state: dict[str, Any] = {"count": 0, "mine": [], "asked": []}
    told = {MEETING: False, TICKET: True, CHAT: True}
    monkeypatch.setattr(decision_gates, "rederive_ready", _async(True))
    monkeypatch.setattr(app, "_removal", _async(("rm-1", T0)))

    async def is_told(_org: str, refs: Any, _names: Any) -> dict[Any, bool]:
        state["asked"] += sorted(refs)
        return {ref: told[ref] for ref in refs}

    async def count(_org: str, removal_id: str) -> int:
        assert removal_id == "rm-1"
        return state["count"]

    async def of_key(_org: str, key: Any) -> list[Rederivation]:
        assert key == KEY
        return state["mine"]

    monkeypatch.setattr(app, "_told", is_told)
    monkeypatch.setattr(store, "removal_count", count)
    monkeypatch.setattr(store, "of_key", of_key)
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 1000)
    return state


def _plan(*steps: VersionStep, purged: tuple[str, ...] = ()) -> Any:
    return SimpleNamespace(cause="privacy_request", restatable_steps=steps, purged=purged)


V1 = VersionStep("v1", "rederive", True, remaining=(MEETING,))
V2 = VersionStep("v2", "rederive", True, remaining=(TICKET, MEETING))
V3 = VersionStep("v3", "rederive", True, remaining=(CHAT,))


async def test_a_version_is_queued_only_with_the_remaining_sources_whose_people_were_told(
    judged: dict[str, Any],
) -> None:
    q = await app.rederivable(ORG, KEY, _plan(V1, V2, V3), [], {MEETING: T0})
    assert q is not None
    assert q.removal_id == "rm-1" and q.due_at == T0 + timedelta(hours=24)
    assert q.sources == {"v2": (TICKET,), "v3": (CHAT,)}
    assert q.purged == {"v1": rd.NOTICE}


async def test_a_narrowings_versions_are_queued_to_move_when_not_stated_again(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a narrowing's version is queued to be purged rather than moved, when its
    cap counts other than per change, or when one whose sources' people were never told is
    queued."""
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 1)
    monkeypatch.setattr(store, "removal_count", _async(0))
    candidates = {"v1": (MEETING,), "v2": (TICKET,), "v3": (CHAT,)}
    q = await app.for_change(ORG, KEY, candidates, [], "narrowed:s1:2")
    assert q is not None and q.on_fail == rd.ON_FAIL_MOVE
    assert q.removal_id == "narrowed:s1:2"
    assert q.sources == {"v2": (TICKET,)}
    assert q.purged == {"v1": rd.NOTICE, "v3": rd.REMOVAL_CAP}


async def test_a_narrowings_replay_ends_a_queued_version_that_now_moves_as_gone(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a replay of a narrowing keeps pending the row of a version an earlier run
    queued that this run moves instead (its other source's edge went since), as a
    removal's replay ends it, or keeps one queued that it still states again."""
    monkeypatch.setattr(store, "removal_count", _async(2))
    change = "narrowed:s1:2"
    judged["mine"] = [
        _row(record_id="v1", removal_id=change, sources=(MEETING,)),
        _row(record_id="v2", removal_id=change),
    ]
    q = await app.for_change(ORG, KEY, {"v2": (TICKET,)}, [], change, purging=("v1",))
    assert q is not None
    assert (q.sources, q.purged) == ({"v2": (TICKET,)}, {"v1": app.GONE})


async def test_past_the_removal_s_cap_a_version_is_purged_and_at_zero_every_one(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 1)
    q = await app.rederivable(ORG, KEY, _plan(V2, V3), [], {MEETING: T0})
    assert q is not None
    assert q.sources == {"v2": (TICKET,)} and q.purged == {"v3": rd.REMOVAL_CAP}
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 0)
    q = await app.rederivable(ORG, KEY, _plan(V2, V3), [], {MEETING: T0})
    assert q is not None
    assert q.sources == {} and q.purged == dict.fromkeys(("v2", "v3"), rd.REMOVAL_CAP)


async def test_a_replayed_pass_counts_its_own_rows_once_against_the_cap(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 4)
    # Two rows of other decisions, and the two this decision wrote in an earlier attempt.
    judged["count"] = 4
    judged["mine"] = [_row(record_id="v2"), _row(record_id="v3")]
    q = await app.rederivable(ORG, KEY, _plan(V2, V3), [], {MEETING: T0})
    assert q is not None and q.sources == {"v2": (TICKET,), "v3": (CHAT,)}
    assert set(q.prior) == {"v2", "v3"}
    # A row of another removal is no row of this one; the version queued already keeps
    # its place, and the other is past the cap.
    judged["mine"] = [_row(record_id="v2", removal_id="rm-0"), _row(record_id="v3")]
    q = await app.rederivable(ORG, KEY, _plan(V2, V3), [], {MEETING: T0})
    assert q is not None and q.purged == {"v2": rd.REMOVAL_CAP}
    assert q.sources == {"v3": (CHAT,)} and set(q.prior) == {"v3"}


async def test_a_version_purged_unqueued_takes_no_room_under_the_cap(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 2)
    # One version of another decision queued; this decision's v1 was purged for want of
    # a notice, which the store's count leaves out too.
    judged["count"] = 1
    judged["mine"] = [_row(record_id="v1", state=rd.PURGED, reason=rd.NOTICE)]
    q = await app.rederivable(ORG, KEY, _plan(V2, V3), [], {MEETING: T0})
    assert q is not None and q.sources == {"v2": (TICKET,)}
    assert q.purged == {"v3": rd.REMOVAL_CAP}


async def test_a_replay_keeps_what_an_earlier_pass_of_the_removal_did(
    judged: dict[str, Any],
) -> None:
    judged["count"] = 3
    judged["mine"] = [
        _row(record_id="v1", state=rd.PURGED, reason=rd.NOTICE),
        _row(record_id="v2", state=rd.DONE),
        _row(record_id="v3", tries=3, spent_usd=0.5),
    ]
    q = await app.rederivable(ORG, KEY, _plan(V1, V2, V3), [], {MEETING: T0})
    assert q is not None
    # Stated again already: it stays as it is. Queued: it stays queued. Purged: again.
    assert q.restated == {"v2"} and q.sources == {"v3": (CHAT,)}
    assert q.purged == {"v1": rd.NOTICE}
    # Only the version still queued has its sources' notice read.
    assert judged["asked"] == [CHAT]


async def test_nothing_is_queued_before_every_process_runs_the_table(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decision_gates, "rederive_ready", _async(False))
    assert await app.rederivable(ORG, KEY, _plan(V2), [], {MEETING: T0}) is None
    monkeypatch.setattr(decision_gates, "rederive_ready", _async(True))
    assert await app.rederivable(ORG, KEY, _plan(), [], {MEETING: T0}) is None
    # Nothing a privacy removal took: nothing to state again.
    assert await app.rederivable(ORG, KEY, _plan(V2), [], {}) is None


async def test_a_replay_keeps_the_removal_s_rows_whatever_the_gate_answers(
    judged: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a replay whose fleet read fails drops what an earlier pass of the
    removal queued: its plan then purges the version with no row ended, the held row is
    never released and the decision is served as being stated again until the deadline.
    The gate decides only whether a version with no row is queued."""
    monkeypatch.setattr(decision_gates, "rederive_ready", _async(False))
    held = _row(record_id="v2", released=False, next_at=None, scrub=(2,))
    judged["mine"] = [held]
    q = await app.rederivable(ORG, KEY, _plan(V2, V3), [], {MEETING: T0})
    assert q is not None and q.sources == {"v2": (TICKET,)}
    # v3 has no row: purged with none, as before the gate.
    assert q.purged == {} and q.scrub == {2} and set(q.prior) == {"v2"}
    # The replay's plan purges the queued version: it ends gone.
    q = await app.rederivable(ORG, KEY, _plan(V3, purged=("v2",)), [], {MEETING: T0})
    assert q is not None and q.sources == {} and q.purged == {"v2": app.GONE}


async def test_a_replay_purges_a_queued_version_whose_remaining_sources_went(
    judged: dict[str, Any],
) -> None:
    """Fails when a replay of the removal's pass, whose plan purges a version an earlier
    pass queued with no remaining source left to state it, leaves the row pending until
    its deadline, or forgets the memory versions that pass read before the strip."""
    judged["mine"] = [_row(record_id="v2", scrub=(2,)), _row(record_id="v9", removal_id="rm-0")]
    q = await app.rederivable(ORG, KEY, _plan(purged=("v2",)), [], {MEETING: T0})
    assert q is not None and q.sources == {} and q.purged == {"v2": app.GONE}
    assert q.scrub == {2} and set(q.prior) == {"v2"}
    # A row of another removal alone is none of this one's.
    judged["mine"] = [_row(record_id="v9", removal_id="rm-0", scrub=(4,))]
    assert await app.rederivable(ORG, KEY, _plan(purged=("v9",)), [], {MEETING: T0}) is None


async def test_a_replay_purges_a_queued_version_whose_told_sources_went_as_gone(
    judged: dict[str, Any],
) -> None:
    """Fails when a version an earlier pass queued, whose remaining sources' people read as
    not told on a replay, is purged as one never queued (`notice`): the cap would stop
    counting a version the removal queued and may have paid for, and the receipt would
    misname why it went."""
    judged["mine"] = [_row(record_id="v1", spent_usd=0.2)]
    q = await app.rederivable(ORG, KEY, _plan(V1, V3), [], {MEETING: T0})
    assert q is not None and q.sources == {"v3": (CHAT,)}
    assert q.purged == {"v1": app.GONE}


async def test_a_remaining_source_is_told_as_mining_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a registered source's answer is not the notice mining reads
    (`mining_notice.notice_holds`), when the documents of one source read the source or its
    notice more than once, or when a document of no registered source is judged otherwise
    than mining judges it: told, unless its address names a chat channel, whose notice only
    a registered source records."""
    from server.knowledge.app import mining_notice
    from server.knowledge.domain.slack import thread_address
    from server.knowledge.store import sources as sources_store

    src = SimpleNamespace(name="general")
    waiting = (CHAT[0], thread_address("T0ACME01", "C0GENERAL", "1700000000.000100"))
    gone = (CHAT[0], thread_address("T0ACME01", "C0RANDOM", "1700000000.000200"))
    bare = (CHAT[0], thread_address("T0ACME01", "C0OPS", "1700000000.000300"))
    read: list[str] = []
    asked: list[Any] = []

    async def get_source(org: str, namespace: str, name: str) -> Any:
        assert (org, namespace) == (ORG, CHAT[0])
        read.append(name)
        return src if name == "general" else None

    async def holds(org: str, source: Any, uris: Any) -> dict[str, str]:
        asked.append((source, sorted(uris)))
        return {uri: "notice" if uri == waiting[1] else "" for uri in uris}

    monkeypatch.setattr(sources_store, "get_source", get_source)
    monkeypatch.setattr(mining_notice, "notice_holds", holds)
    names = {CHAT: "general", waiting: "general", gone: "gone", MEETING: "gone", bare: ""}
    told = await app._told(ORG, [CHAT, waiting, gone, MEETING, bare], names)
    assert told == {CHAT: True, waiting: False, gone: False, MEETING: True, bare: False}
    # One read of each source name, and one notice read for the documents of a source.
    assert sorted(read) == ["general", "gone"]
    assert asked == [(src, sorted([CHAT[1], waiting[1]]))]


async def test_a_queued_row_waits_for_the_removal_s_purge_with_what_it_redacts(
    written: dict[str, list[Any]],
) -> None:
    """Fails when a queued version is tried before the removal's pass redacted the memory
    versions that held the removed words (a replay that finds it stated again then keeps
    them), when its row does not keep those memory versions, read before the strip hides
    them, or when the pass's purge does not release it."""
    due = T0 + timedelta(hours=24)
    q = app.Queueing("rm-1", due, {"v2": (TICKET,)}, {"v1": rd.NOTICE})
    plan = SimpleNamespace(rederived=(V2,), scrub=(2, 3))
    await app.queue(ORG, KEY, plan, q, "privacy_request")  # type: ignore[arg-type]
    (queued,) = written["rows"]
    assert (queued.record_id, queued.state, queued.sources) == ("v2", "pending", (TICKET,))
    assert queued.due_at == due and queued.on_fail == "purge" and queued.tries == 0
    assert queued.released is False and queued.scrub == (2, 3)
    written["rows"].clear()
    written["stored"] = [queued]
    head = SimpleNamespace(memory_id=MID)
    await app.after_purge(ORG, KEY, q, "privacy_request", T0, head=head)
    purged, released = written["rows"]
    assert (purged.record_id, purged.state, purged.reason) == ("v1", "purged", rd.NOTICE)
    assert (released.record_id, released.state, released.next_at) == ("v2", "pending", T0)
    assert released.released is True
    assert released.version > queued.version and released.scrub == (2, 3)
    ((_ns, audit),) = written["audits"]
    assert audit["action"] == "rederive_purged" and audit["removal_id"] == "rm-1"
    assert audit["reason"] == rd.NOTICE
    assert (audit["decision_versions_rederived"], audit["decision_versions_purged"]) == (1, 2)
    assert (audit["decision_versions_pending"], audit["decision_rederive_usd"]) == (3, 0.25)
    assert written["counted"] == [rd.PURGED]
    # The receipt takes its label from the decision's row the removal's pass read.
    assert written["heads"] == [head]


async def test_a_narrowings_row_keeps_the_memory_versions_of_its_own_version(
    written: dict[str, list[Any]],
) -> None:
    """Fails when a narrowing's row keeps the memory versions the plan redacts for another
    version, whose content hashes would name the confirmer of that version as the
    confirmer of this one in the Review queue, or one of its own the plan does not redact
    (it holds the text of a version that stays)."""
    q = app.Queueing("narrowed:s1:2", T0, {"v2": (TICKET,)}, {}, on_fail=rd.ON_FAIL_MOVE)
    plan = SimpleNamespace(rederived=(V2,), scrub=(2, 3, 4))
    held = {"v1": (2,), "v2": (3, 4, 5)}
    await app.queue(ORG, KEY, plan, q, "narrowed", held=held)  # type: ignore[arg-type]
    (queued,) = written["rows"]
    assert (queued.record_id, queued.on_fail, queued.scrub) == ("v2", rd.ON_FAIL_MOVE, (3, 4))


async def test_a_replay_writes_no_row_over_a_queued_or_ended_version(
    written: dict[str, list[Any]],
) -> None:
    queued = _row(
        record_id="v2", tries=3, spent_usd=0.5, next_at=T0 + timedelta(hours=1), scrub=(2,)
    )
    ended = _row(record_id="v3", state=rd.PURGED, reason=rd.PROVIDER)
    waiting = _row(record_id="v4")
    written["stored"] = [queued, ended, waiting]
    q = app.Queueing(
        "rm-1",
        T0 + timedelta(hours=24),
        {"v2": (TICKET,)},
        {"v3": rd.PROVIDER, "v4": rd.NOTICE},
        prior={"v2": queued, "v3": ended, "v4": waiting},
    )
    plan = SimpleNamespace(rederived=(V2,), scrub=(2,))
    await app.queue(ORG, KEY, plan, q, "privacy_request")  # type: ignore[arg-type]
    # The queued version keeps its tries, next try and spend.
    assert written["rows"] == []
    await app.after_purge(ORG, KEY, q, "privacy_request", T0, head=None)
    # The ended row stays; the pending one the replay purges turns purged; the queued one,
    # released before, keeps its next try.
    (row,) = written["rows"]
    assert (row.record_id, row.state, row.reason) == ("v4", "purged", rd.NOTICE)
    assert row.version > waiting.version


async def test_a_replay_adds_the_memory_versions_its_read_finds_to_a_queued_row(
    written: dict[str, list[Any]],
) -> None:
    queued = _row(record_id="v2", tries=1, released=False, next_at=None, scrub=(2,))
    q = app.Queueing("rm-1", queued.due_at, {"v2": (TICKET,)}, {}, prior={"v2": queued})
    plan = SimpleNamespace(rederived=(V2,), scrub=(2, 4))
    await app.queue(ORG, KEY, plan, q, "privacy_request")  # type: ignore[arg-type]
    (row,) = written["rows"]
    assert row.scrub == (2, 4) and (row.tries, row.next_at) == (1, queued.next_at)
    assert row.version > queued.version
    assert q.scrub == {2}


async def test_a_decision_deleted_whole_notes_each_restatable_version_purged(
    written: dict[str, list[Any]],
) -> None:
    """Fails when the versions of a decision the removal's pass deletes whole get no
    `purged` row, so the removal's receipt undercounts them: one purged for want of a
    notice or past the cap with that reason, one queued as gone, and one the pass went
    whole before queuing as deleted, which the removal's cap does not count."""
    queued = _row(record_id="v2", released=False, next_at=None)
    written["stored"] = [queued]
    q = app.Queueing(
        "rm-1",
        queued.due_at,
        {"v2": (TICKET,), "v3": (CHAT,)},
        {"v1": rd.NOTICE, "v4": rd.REMOVAL_CAP},
        prior={"v2": queued},
    )
    head = SimpleNamespace(memory_id=MID)
    await app.purged_whole(ORG, KEY, q, "privacy_request", head=head)
    assert [(r.record_id, r.state, r.reason) for r in written["rows"]] == [
        ("v1", "purged", rd.NOTICE),
        ("v2", "purged", app.GONE),
        ("v3", "purged", rd.DELETED),
        ("v4", "purged", rd.REMOVAL_CAP),
    ]
    assert [rd.was_queued(r.state, r.reason) for r in written["rows"]] == [
        False,
        True,
        False,
        False,
    ]
    assert written["rows"][1].version > queued.version
    assert [a["record_id"] for _ns, a in written["audits"]] == ["v1", "v2", "v3", "v4"]
    # Each receipt takes its label from the decision's row the pass read.
    assert written["heads"] == [head] * 4


# --- a try ------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _lease(*_a: Any, **_k: Any) -> AsyncIterator[None]:
    yield


@pytest.fixture
def tried(monkeypatch: pytest.MonkeyPatch, written: dict[str, list[Any]]) -> dict[str, list[Any]]:
    """A decision whose stripped current version `v2` the ticket supports: its head, held
    record and edges, no cost cap reached, its lease free, its label None."""
    stripped = rd.stripped({"category": "pricing", "outcome": "x", "owner": "bo"}, ())
    held = SimpleNamespace(
        record_id="v2", status="active", record_json=json.dumps(stripped), version=7
    )
    written["restamps"] = []
    written["retires"] = []
    monkeypatch.setattr(app, "_head", _async(SimpleNamespace(memory_id=MID, value="", tags=[])))
    monkeypatch.setattr(app, "_over_cap", _async(False))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(decision_current, "held_versions", _async([held]))
    monkeypatch.setattr(
        decision_current, "key_edges", _async([_edge(TICKET, ("v2",), f"ana: {SAID}")])
    )
    monkeypatch.setattr(app, "_label", _async(None))
    monkeypatch.setattr(app, "_source", _async(None))

    async def restamp(org: str, ns: str, schema: str, key: str, changes: Any, **k: Any) -> int:
        written["restamps"].append((ns, key, changes, k))
        return 1

    async def retire(org: str, ns: str, key: str, retired: Any, **k: Any) -> None:
        written["retires"].append((ns, key, retired, k))

    monkeypatch.setattr(app, "restamp_records", restamp)
    monkeypatch.setattr(decision_current, "retire_versions", retire)
    return written


def _restated(*quotes: str) -> dx.Restated:
    return dx.Restated(
        "Which plan do customers get?",
        "The annual plan.",
        "Fewer invoices.",
        ("Monthly plan", "Quarterly plan"),
        quotes,
    )


async def test_a_version_is_stated_again_in_place_and_the_empty_row_moved_to_it(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def call(org: str, row: Any, record: Any, windows: Any, *_a: Any) -> dx.Restated:
        seen.append((record, windows))
        return _restated(SAID)

    monkeypatch.setattr(app, "_call", call)
    assert await app.run_one(ORG, _row(), deadline=1e12) == rd.DONE
    ((record, windows),) = seen
    assert windows == [f"ana: {SAID}"] and record["outcome"] == ""
    ((ns, key, changes, opts),) = tried["restamps"]
    assert (ns, key, opts) == ("team", "pricing:annual-plan", {})
    change = changes["v2"]
    assert change.read_version == 7
    restated = change.record_json
    assert restated["outcome"] == "The annual plan." and restated["owner"] == "bo"
    assert restated["rederived_from"] == "team-docs/ticket://ops-7"
    # Every field a scalar, as a record stores it: the alternatives one a line.
    assert restated["alternatives"] == "Monthly plan\nQuarterly plan"
    ((_ns, _key, retired, kw),) = tried["retires"]
    # The settle's audit row carries the label of the head the worker read.
    head = await app._head(ORG, _row().key)
    assert retired == () and kw == {"move_row": True, "label": None, "row": head}
    (row,) = tried["rows"]
    assert (row.state, row.reason) == ("done", "")
    ((_ns, audit),) = tried["audits"]
    assert audit["action"] == "rederived" and audit["record_id"] == "v2"


async def test_a_version_stated_again_under_a_row_that_states_text_keeps_the_row(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the settle after a restated version moves a row that still states text
    (a person or a process stands behind it), or takes another row than the head the
    worker read for its audit row's label."""
    head = SimpleNamespace(memory_id=MID, value="Decided.", tags=[])
    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "_call", _async(_restated(SAID)))
    assert await app.run_one(ORG, _row(), deadline=1e12) == rd.DONE
    ((_ns, _key, retired, kw),) = tried["retires"]
    assert retired == () and kw == {"move_row": False, "label": None, "row": head}


async def test_a_reply_the_passages_do_not_back_is_tried_again_later(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "_call", _stopping(rd.SUPPORT))
    assert await app.run_one(ORG, _row(tries=2), deadline=1e12) == rd.SUPPORT
    (row,) = tried["rows"]
    assert (row.state, row.reason, row.tries) == ("pending", "support", 3)
    assert row.next_at == T0 + timedelta(seconds=240)
    assert tried["restamps"] == [] and tried["audits"] == []


async def test_a_remaining_source_with_no_quote_of_the_version_fails_the_try(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decision_current, "key_edges", _async([_edge(TICKET, ("v1",), SAID)]))
    monkeypatch.setattr(app, "_call", _async(_restated(SAID)))
    assert await app.run_one(ORG, _row(), deadline=1e12) == rd.SUPPORT
    (row,) = tried["rows"]
    assert (row.reason, row.tries, row.next_at) == ("support", 1, T0 + timedelta(seconds=60))


async def test_with_no_model_a_try_fails_as_the_provider_s(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import decision_extract as extract_app

    monkeypatch.setattr(extract_app, "no_model_error", lambda: RuntimeError("no model"))
    assert await app.run_one(ORG, _row(), deadline=1e12) == rd.PROVIDER
    (row,) = tried["rows"]
    assert (row.state, row.reason, row.tries) == ("pending", "provider", 1)


async def test_the_cost_cap_and_a_busy_lease_wait_with_no_try_counted(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "_over_cap", _async(True))
    assert await app.run_one(ORG, _row(tries=4), deadline=1e12) == app.WAIT
    (row,) = tried["rows"]
    assert (row.state, row.reason, row.tries) == ("pending", "cap", 4)
    assert row.next_at == T0 + timedelta(seconds=60)
    monkeypatch.setattr(app, "_over_cap", _async(False))

    @contextlib.asynccontextmanager
    async def busy(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        raise OverloadedError("busy")
        yield

    monkeypatch.setattr(app, "review_lease", busy)
    assert await app.run_one(ORG, _row(), deadline=1e12) == app.WAIT
    assert len(tried["rows"]) == 1


async def test_an_org_hold_waits_with_no_try_counted(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.llm import client as llm_client
    from server.memory.app import decision_extract as extract_app
    from server.workers import cost_event

    class _Held:
        async def complete(self, *_a: Any, **_k: Any) -> Any:
            raise customer.ModelCallsDisabled("the org's model calls are off")

    monkeypatch.setattr(app, "_call", app._call)
    monkeypatch.setattr(extract_app, "no_model_error", lambda: None)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: _Held())
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", lambda **_k: None)
    assert await app.run_one(ORG, _row(tries=2, reason=rd.PROVIDER), deadline=1e12) == app.WAIT
    (row,) = tried["rows"]
    # The hold names the cap as why it waits, and counts no try: no backoff.
    assert (row.state, row.reason, row.tries) == ("pending", rd.CAP, 2)
    assert row.next_at == T0 + rd.RETRY_FIRST
    assert tried["restamps"] == [] and tried["audits"] == []


def _model(complete: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real `_call` over a model whose call is `complete`."""
    from server.llm import client as llm_client
    from server.memory.app import decision_extract as extract_app
    from server.workers import cost_event

    monkeypatch.setattr(app, "_call", app._call)
    monkeypatch.setattr(extract_app, "no_model_error", lambda: None)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: SimpleNamespace(complete=complete))
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", lambda **_k: None)


@pytest.mark.parametrize(
    ("access", "marked"),
    [(MIRRORED_ACCESS, True), (OBSERVED_ACCESS, True), (NAMESPACE_ACCESS, False), (None, False)],
    ids=["mirrored", "observed", "namespace", "no_source"],
)
async def test_a_call_booked_to_a_per_item_source_writes_a_marked_row(
    monkeypatch: pytest.MonkeyPatch, access: str | None, marked: bool
) -> None:
    """Fails when the call that states a version again from a per-item source's words,
    mirrored or observed, books an ordinary row, which every reader of the namespace's
    spend reads with its cost, tokens and timing, or when a call of a source shown to every
    reader, or of no source, books a marked one. Each row books to the source and the
    removal, in the decision's namespace, whether the call ends or fails."""
    from server.core import source_context
    from server.llm import client as llm_client
    from server.memory.app import decision_extract as extract_app
    from server.observability import cost_accumulator
    from server.workers import cost_event

    booked: list[tuple[bool, dict[str, Any], dict[str, str]]] = []

    async def complete(*_a: Any, **_k: Any) -> Any:
        cost_accumulator.report_llm("gpt-4.1-mini", 2000, 300)
        return SimpleNamespace(text="not JSON")  # unreadable: the try fails as the provider's

    def ordinary(**kw: Any) -> None:
        booked.append((False, kw, source_context.ledger_args()))

    async def marked_row(**kw: Any) -> None:
        booked.append((True, kw, source_context.ledger_args()))

    monkeypatch.setattr(extract_app, "no_model_error", lambda: None)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: SimpleNamespace(complete=complete))
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", ordinary)
    monkeypatch.setattr(cost_event, "write_marked_cost_event_for", marked_row)
    source_id = "5f0c1d2e-0000-4000-8000-0000000000a1"
    source = (
        None
        if access is None
        else KnowledgeSource(ORG, "team-docs", "tickets", "linear", source_id, access=access)
    )
    spend = app._Spend()
    with pytest.raises(app._Stop) as stopped:
        await app._call(ORG, _row(), {}, [SAID], source, 1e12, spend)
    assert stopped.value.reason == rd.PROVIDER
    ((was_marked, kw, args),) = booked
    assert was_marked is marked
    assert {k: v for k, v in kw.items() if k != "started"} == {
        "org": ORG,
        "namespace": "team",
        "operation": rd.OPERATION,
    }
    assert args == (
        {"removal_id": "rm-1"} if source is None else {"source_id": source_id, "removal_id": "rm-1"}
    )
    assert spend.calls == 1


# The source a call is booked to, found from its edges: the `tried` fixture books every
# call to none.
_SOURCE_OF_EDGES = app._source


async def test_a_call_that_reads_a_per_item_source_among_others_is_booked_to_it_marked(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a version that a source shown to every reader and a per-item source both
    support, the shared one's document sorting first, is stated again from both sources'
    quotes in an ordinary row booked to the shared source: every reader of the namespace's
    spend would read the cost, tokens and timing of a call that read the per-item source's
    words. The call's row is marked and booked to the per-item source, and so is its
    spend."""
    from server.core import source_context
    from server.knowledge.app import mining_budget
    from server.knowledge.store import sources as sources_store
    from server.observability import cost_accumulator
    from server.workers import cost_event

    per_item_id = "5f0c1d2e-0000-4000-8000-0000000000a1"
    held = {
        "handbook": KnowledgeSource(
            ORG, "team-docs", "handbook", "linear", "5f0c1d2e-0000-4000-8000-0000000000a2"
        ),
        "tickets": KnowledgeSource(
            ORG, "team-docs", "tickets", "linear", per_item_id, access=MIRRORED_ACCESS
        ),
    }
    edges = [
        replace(_edge(MEETING, ("v2",), f"bo: {SAID}"), source_name="handbook"),
        replace(_edge(TICKET, ("v2",), f"ana: {SAID}"), source_name="tickets"),
    ]
    booked: list[tuple[bool, dict[str, str]]] = []
    spent: list[str] = []

    async def complete(*_a: Any, **_k: Any) -> Any:
        cost_accumulator.report_llm("gpt-4.1-mini", 2000, 300)
        return SimpleNamespace(text="not JSON")

    async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return held.get(name)

    async def marked_row(**_k: Any) -> None:
        booked.append((True, source_context.ledger_args()))

    async def record(org: str, src: KnowledgeSource, *_a: Any) -> None:
        spent.append(src.source_id)

    _model(complete, monkeypatch)
    monkeypatch.setattr(app, "_source", _SOURCE_OF_EDGES)
    monkeypatch.setattr(decision_current, "key_edges", _async(edges))
    monkeypatch.setattr(sources_store, "get_source", get_source)
    monkeypatch.setattr(
        cost_event,
        "emit_worker_cost_event_for",
        lambda **_k: booked.append((False, source_context.ledger_args())),
    )
    monkeypatch.setattr(cost_event, "write_marked_cost_event_for", marked_row)
    monkeypatch.setattr(mining_budget, "record_rederive", record)
    row = _row(sources=(MEETING, TICKET))
    assert await app.run_one(ORG, row, deadline=1e12) == rd.PROVIDER
    assert booked == [(True, {"source_id": per_item_id, "removal_id": "rm-1"})]
    assert spent == [per_item_id]


async def test_a_call_of_uploads_alone_is_booked_to_their_namespace_s_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version whose remaining documents are uploads alone books its call to
    no source, which a viewer's summary leaves out as a row of no source, where the mining
    worker books an upload's work to its namespace's uploads; or when a registered source
    among the documents is not preferred; or when documents that each name a source no
    longer registered book the call to uploads."""
    from server.knowledge.domain import mining
    from server.knowledge.store import sources as sources_store

    handbook = KnowledgeSource(
        ORG, "team-docs", "handbook", "linear", "5f0c1d2e-0000-4000-8000-0000000000a2"
    )

    async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return handbook if name == "handbook" else None

    monkeypatch.setattr(sources_store, "get_source", get_source)
    upload = replace(_edge(TICKET, ("v2",), f"ana: {SAID}"), source_name="")
    named = replace(_edge(MEETING, ("v2",), f"bo: {SAID}"), source_name="handbook")
    gone = replace(_edge(MEETING, ("v2",), f"bo: {SAID}"), source_name="retired")
    booked = await _SOURCE_OF_EDGES(ORG, [upload])
    assert booked is not None
    assert (booked.namespace, booked.source_id) == (
        "team-docs",
        mining.uploads_source_id(ORG, "team-docs"),
    )
    assert await _SOURCE_OF_EDGES(ORG, [upload, named]) == handbook
    assert await _SOURCE_OF_EDGES(ORG, [gone]) is None


async def test_no_call_starts_without_the_time_to_finish_and_a_slow_one_is_the_provider_s(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call starts with less of the pass left than the deployment gives a
    model call (`llm_request_timeout_s`), so the pass's end cuts it short with its cost
    unrecorded and no try counted, or when a call past that time, or a timeout the client
    raises, does not fail as the provider's and back off."""
    import asyncio
    import time

    calls: list[Any] = []

    async def slow(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        await asyncio.sleep(5)

    _model(slow, monkeypatch)
    monkeypatch.setattr(settings, "llm_request_timeout_s", 90.0)
    row = _row(tries=2, reason=rd.SUPPORT)
    deadline = time.monotonic() + 89
    assert await app.run_one(ORG, row, deadline=deadline) == app.WAIT
    (waited,) = tried["rows"]
    assert (waited.reason, waited.tries, waited.next_at) == (rd.SUPPORT, 2, T0 + rd.RETRY_FIRST)
    assert calls == []

    tried["rows"].clear()
    monkeypatch.setattr(settings, "llm_request_timeout_s", 0.05)
    assert await app.run_one(ORG, row, deadline=1e12) == rd.PROVIDER
    (failed,) = tried["rows"]
    assert (failed.reason, failed.tries, failed.next_at) == (rd.PROVIDER, 3, T0 + rd.retry_after(2))
    assert calls == [1]

    tried["rows"].clear()
    _model(_raising(TimeoutError("read timeout")), monkeypatch)
    assert await app.run_one(ORG, _row(), deadline=1e12) == rd.PROVIDER
    (failed,) = tried["rows"]
    assert (failed.reason, failed.tries) == (rd.PROVIDER, 1)


async def test_a_pass_tries_no_row_without_the_time_for_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried: list[Any] = []

    async def run_one(org: str, row: Rederivation, *, deadline: float) -> str:
        tried.append(row)
        return rd.DONE

    monkeypatch.setattr(org_registry, "work_refused", _async(set()))
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(store, "late", _async([]))
    monkeypatch.setattr(store, "due", _async([(ORG, _row())]))
    monkeypatch.setattr(app, "utc_now", lambda: T0)
    monkeypatch.setattr(app, "run_one", run_one)
    assert (await app.run_pass(app.call_seconds() - 1)).done == 0 and tried == []
    assert (await app.run_pass(app.call_seconds() + 5)).done == 1


def test_a_pass_holds_one_call_of_the_deployment_s_timeout_after_its_tries_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the worker's pass deadline holds no call of the deployment's timeout after
    the span in which tries start: a slower model's every call would fail as the provider's
    while mining with it works, or the supervisor would cut a call the pass started."""
    from server.memory.workers import decision_rederive as worker
    from server.workers.registry import pass_deadline_seconds

    monkeypatch.setattr(settings, "llm_request_timeout_s", 1800.0)
    assert app.call_seconds() == 1800.0
    assert pass_deadline_seconds(rd.WORKER) == worker.max_pass_seconds() == 40 + 1800 + 10


async def test_a_wait_of_the_moment_keeps_the_reason_the_row_holds(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "_label", _stopping(app.WAIT, tried=False))
    assert await app.run_one(ORG, _row(tries=2, reason=rd.PROVIDER), deadline=1e12) == app.WAIT
    (row,) = tried["rows"]
    assert (row.reason, row.tries, row.next_at) == (rd.PROVIDER, 2, T0 + rd.RETRY_FIRST)


async def test_a_row_another_copy_moved_since_it_was_read_is_left_to_it(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    async def over_cap(*args: Any) -> bool:
        calls.append(args)
        return False

    monkeypatch.setattr(app, "_over_cap", over_cap)
    # Ended `done` by another copy, or tried by it, since this pass read the row.
    for stored in (_row(state=rd.DONE, version=11), _row(tries=1, version=11)):
        tried["stored"] = [stored]
        assert await app.run_one(ORG, _row(), deadline=1e12) == app.WAIT
    assert tried["rows"] == [] and calls == []
    # With no decision left, the same holds for the row's end.
    monkeypatch.setattr(app, "_head", _async(None))
    assert await app.run_one(ORG, _row(), deadline=1e12) == app.WAIT
    assert tried["rows"] == []


async def test_a_write_that_fails_after_the_call_keeps_its_cost_and_backs_off(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def call(*args: Any) -> dx.Restated:
        spend = args[-1]
        spend.usd, spend.calls = 0.02, 1
        return _restated(SAID)

    async def moved(*_a: Any, **_k: Any) -> None:
        raise PreconditionFailedError("the row moved")

    monkeypatch.setattr(app, "_call", call)
    monkeypatch.setattr(decision_current, "retire_versions", moved)
    assert await app.run_one(ORG, _row(tries=1), deadline=1e12) == rd.WRITE
    (row,) = tried["rows"]
    assert (row.state, row.reason, row.tries, row.spent_usd) == ("pending", rd.WRITE, 2, 0.02)
    assert row.next_at == T0 + timedelta(seconds=120) and row.due_at == _row().due_at


async def test_a_refused_restatement_brings_the_deadline_to_the_try(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "_call", _async(_restated(SAID)))
    for refusal in (
        HTTPException(422, detail={"code": "BLACKLISTED", "message": "refused"}),
        HTTPException(423, detail={"code": "LOCKED", "message": "locked"}),
        DocumentLockedError("locked by its user"),
    ):

        async def refused(*_a: Any, refusal: Exception = refusal, **_k: Any) -> None:
            raise refusal

        tried["rows"].clear()
        monkeypatch.setattr(decision_current, "retire_versions", refused)
        assert await app.run_one(ORG, _row(), deadline=1e12) == rd.REFUSED
        (row,) = tried["rows"]
        # The next pass purges it, with no other call paid for.
        assert (row.state, row.reason, row.tries, row.due_at) == ("pending", rd.REFUSED, 1, T0)


async def test_an_unknown_write_failure_is_written_to_the_row_then_raised(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def call(*args: Any) -> dx.Restated:
        args[-1].usd, args[-1].calls = 0.03, 1
        return _restated(SAID)

    monkeypatch.setattr(app, "_call", call)
    monkeypatch.setattr(app, "restamp_records", _raising(RuntimeError("store down")))
    with pytest.raises(RuntimeError):
        await app.run_one(ORG, _row(), deadline=1e12)
    (row,) = tried["rows"]
    assert (row.state, row.reason, row.tries, row.spent_usd) == ("pending", rd.WRITE, 1, 0.03)


async def test_a_decision_gone_meanwhile_ends_its_row_purged(
    tried: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "_head", _async(None))
    assert await app.run_one(ORG, _row(), deadline=1e12) == rd.PURGED
    (row,) = tried["rows"]
    assert (row.state, row.reason) == ("purged", app.GONE)
    assert tried["audits"][0][1]["action"] == "rederive_purged"


# --- the pass and the deadline ----------------------------------------------------------


async def test_a_row_past_its_deadline_is_purged_and_the_others_tried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late = _row(record_id="v1", due_at=T0 - timedelta(minutes=1), next_at=T0 + timedelta(hours=1))
    due = _row(record_id="v2")
    expired: list[Any] = []
    tried: list[Any] = []

    async def expire(rows: Any, result: Any, *, deadline: float) -> None:
        expired.extend(rows)

    async def run_one(org: str, row: Rederivation, *, deadline: float) -> str:
        tried.append(row)
        return rd.DONE

    monkeypatch.setattr(org_registry, "work_refused", _async(set()))
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(store, "late", _async([(ORG, late)]))
    monkeypatch.setattr(store, "due", _async([(ORG, due)]))
    monkeypatch.setattr(app, "utc_now", lambda: T0)
    monkeypatch.setattr(app, "expire", expire)
    monkeypatch.setattr(app, "run_one", run_one)
    result = await app.run_pass(app.call_seconds() + 30)
    assert expired == [(ORG, late)] and tried == [due]
    assert result.done == 1 and not result.errors
    # An unread cell refusal list leaves every row as it is.
    monkeypatch.setattr(org_registry, "work_refused", _async(None))
    assert await app.run_pass(app.call_seconds() + 30) == app.PassResult()


async def test_rows_that_waited_go_behind_a_row_whose_try_came_before(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row that waits (its namespace at its daily cost cap) comes back ahead
    of a row whose try came before its own next one: PASS_ROWS such rows with earlier
    deadlines would fill every pass's due read for as long as the cap holds, and another
    org's version would never be tried before its deadline purged it. The fake due read
    orders as the statement does (`decision_rederivations.due`)."""
    capped = ("capped", *KEY[1:])
    rows: dict[tuple[str, Any, str], Rederivation] = {}
    clock = [T0]
    tried: list[tuple[str, str]] = []

    def put(org: str, r: Rederivation) -> None:
        rows[(org, r.key, r.record_id)] = r

    for i in range(app.PASS_ROWS):
        put(
            "acme",
            _row(
                key=capped,
                record_id=f"c{i:03}",
                due_at=T0 + timedelta(hours=1),
                next_at=T0 - timedelta(minutes=5),
            ),
        )
    put("globex", _row(record_id="o1", next_at=T0 - timedelta(minutes=1)))

    async def write(org: str, written_rows: Any, **_k: Any) -> None:
        for r in written_rows:
            put(org, r)

    async def of_key(org: str, key: Any) -> list[Rederivation]:
        return [r for (o, k, _rid), r in rows.items() if (o, k) == (org, key)]

    async def due(now: datetime, limit: int, **_k: Any) -> list[tuple[str, Rederivation]]:
        ready = [
            (org, r)
            for (org, _k, _rid), r in rows.items()
            if r.state == rd.PENDING and r.released and r.next_at <= now < r.due_at
        ]
        ready.sort(key=lambda o: (o[1].next_at, o[1].due_at, o[0], o[1].key, o[1].record_id))
        return ready[:limit]

    async def over_cap(org: str, namespace: str) -> bool:
        return namespace == "capped"

    async def rederive(org: str, row: Rederivation, *_a: Any) -> str:
        tried.append((org, row.record_id))
        return rd.DONE

    monkeypatch.setattr(store, "write", write)
    monkeypatch.setattr(store, "of_key", of_key)
    monkeypatch.setattr(store, "due", due)
    monkeypatch.setattr(store, "late", _async([]))
    monkeypatch.setattr(org_registry, "work_refused", _async(set()))
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app, "utc_now", lambda: clock[0])
    monkeypatch.setattr(app, "_head", _async(SimpleNamespace(memory_id=MID, value="", tags=[])))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "_over_cap", over_cap)
    monkeypatch.setattr(app, "_rederive", rederive)
    first = await app.run_pass(app.call_seconds() + 60)
    assert (first.waiting, tried) == (app.PASS_ROWS, [])
    # The next pass, a minute on: the capped rows' next try moved past the other org's.
    clock[0] = T0 + timedelta(seconds=61)
    second = await app.run_pass(app.call_seconds() + 60)
    assert tried == [("globex", "o1")] and second.done == 1


async def _purging(org: str, key: Any, late: Any) -> int:
    """`_expire_key` with the purge landed: the rows turn `purged`."""
    return await app._purged(org, key, late)


async def test_an_expired_version_is_purged_with_its_last_failure_or_the_deadline(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(record_id="v1", reason="provider", tries=5), _row(record_id="v2")]
    purged: list[Any] = []

    async def expire_key(org: str, key: Any, late: Any) -> int:
        purged.append([r.record_id for r in late])
        return await _purging(org, key, late)

    monkeypatch.setattr(decision_purge, "mutations_behind", _async(False))
    monkeypatch.setattr(app, "_expire_key", expire_key)
    result = app.PassResult()
    await app.expire([(ORG, r) for r in rows], result, deadline=1e12)
    assert purged == [["v1", "v2"]] and result.purged == 2
    assert [(r.record_id, r.state, r.reason) for r in written["rows"]] == [
        ("v1", "purged", "provider"),
        ("v2", "purged", "deadline"),
    ]
    assert [a["action"] for _ns, a in written["audits"]] == ["rederive_purged"] * 2
    assert written["counted"] == [rd.PURGED] * 2


async def test_a_narrowings_row_ended_by_its_decision_or_deadline_turns_moved(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrowing's version (`on_fail` move) has its copy in the mirror already. Fails
    when its row, ended as purged because its decision went or past its deadline, turns
    `purged` rather than `moved`, or is audited or counted as a purge."""
    await app._end(ORG, _row(record_id="v1", on_fail=rd.ON_FAIL_MOVE), rd.PURGED, app.GONE)
    monkeypatch.setattr(decision_purge, "mutations_behind", _async(False))
    monkeypatch.setattr(app, "_expire_key", _purging)
    late = [(ORG, _row(record_id="v2", on_fail=rd.ON_FAIL_MOVE))]
    await app.expire(late, app.PassResult(), deadline=1e12)
    assert [(r.record_id, r.state, r.reason) for r in written["rows"]] == [
        ("v1", rd.MOVED, app.GONE),
        ("v2", rd.MOVED, rd.DEADLINE),
    ]
    assert [a["action"] for _ns, a in written["audits"]] == ["rederive_moved"] * 2
    assert written["counted"] == [rd.MOVED] * 2


async def test_each_removal_s_late_rows_of_a_decision_are_purged_under_its_own_receipt(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(record_id="v1", removal_id="rm-2", cause="erasure"), _row(record_id="v2")]
    groups: list[Any] = []

    async def expire_key(org: str, key: Any, late: Any) -> int:
        groups.append([(r.record_id, r.removal_id) for r in late])
        return await _purging(org, key, late)

    monkeypatch.setattr(decision_purge, "mutations_behind", _async(False))
    monkeypatch.setattr(app, "_expire_key", expire_key)
    await app.expire([(ORG, r) for r in rows], app.PassResult(), deadline=1e12)
    # In the late read's order, the earliest deadline first.
    assert groups == [[("v1", "rm-2")], [("v2", "rm-1")]]
    assert [(a["record_id"], a["removal_id"]) for _ns, a in written["audits"]] == [
        ("v1", "rm-2"),
        ("v2", "rm-1"),
    ]


async def test_an_expiry_stops_at_the_pass_deadline_and_waits_out_a_busy_lease(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decision_purge, "mutations_behind", _async(False))
    monkeypatch.setattr(app, "_expire_key", _purging)
    late = [(ORG, _row()), (ORG, _row(record_id="v3", removal_id="rm-2"))]
    result = app.PassResult()
    await app.expire(late, result, deadline=0.0)
    assert written["rows"] == [] and result == app.PassResult()
    monkeypatch.setattr(app, "_expire_key", _raising(OverloadedError("busy")))
    await app.expire(late, result, deadline=1e12)
    assert written["rows"] == [] and (result.waiting, result.errors) == (2, [])


async def test_an_expiry_purges_only_the_rows_still_pending_as_read(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    # Stated again by another copy of the worker since this pass read it.
    written["stored"] = [_row(state=rd.DONE, version=11)]
    assert await app._expire_key(ORG, KEY, [_row()]) == 0
    assert written["rows"] == [] and written["audits"] == []


async def test_an_expiry_redacts_the_memory_versions_its_rows_name(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the expiry purges a stripped version without the memory versions its
    row names: the strip hid them from the expiry's own read of the versions."""
    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    plans: list[dict[str, Any]] = []
    purged: list[Any] = []

    def expiry_plan(versions: Any, edges: Any, expired: Any, **kw: Any) -> Any:
        plans.append({"expired": set(expired), **kw})
        return SimpleNamespace(current="v1", moves=False, dropped=())

    async def settle(org: str, key: Any, plan: Any, *, row: Any) -> None:
        assert row is head  # the settle's audit row takes its label from the head read
        purged.append(plan)

    async def purge(org: str, key: Any, plan: Any) -> None:
        purged.append(plan)

    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "expiry_plan", expiry_plan)
    monkeypatch.setattr(decision_versions_read, "versions", _async({}))
    monkeypatch.setattr(decision_current, "key_edges", _async([]))
    monkeypatch.setattr(decision_purge, "settle_versions", settle)
    monkeypatch.setattr(decision_purge, "purge_versions", purge)
    late = [_row(scrub=(2, 3)), _row(record_id="v3", scrub=(5,))]
    written["stored"] = late
    assert await app._expire_key(ORG, KEY, late) == 2
    (plan,) = plans
    assert plan["expired"] == {"v2", "v3"} and plan["prior_scrub"] == {2, 3, 5}
    assert len(purged) == 2
    assert [(r.record_id, r.state) for r in written["rows"]] == [("v2", "purged"), ("v3", "purged")]


async def test_an_expiry_that_purges_the_decision_whole_counts_what_it_deleted(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an expiry that leaves the decision no version writes no `purged` row once
    the decision purge deleted its pending rows, so the removal's counts on later audit
    rows drop those versions, or ends them while that purge has not reached them, which
    leaves no row to try again."""
    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    purges: list[Any] = []

    async def purge_decisions(org: str, keys: Any, **kw: Any) -> int:
        purges.append(list(keys))
        written["stored"] = stored_after
        return 0  # its memory version mutations still running: not confirmed yet

    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "expiry_plan", lambda *_a, **_k: SimpleNamespace(current=None))
    monkeypatch.setattr(decision_versions_read, "versions", _async({}))
    monkeypatch.setattr(decision_current, "key_edges", _async([]))
    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    late = [_row(reason=rd.PROVIDER)]
    written["stored"] = late
    # The purge did not reach the rows: nothing ends, and a later pass tries again.
    stored_after = late
    assert await app._expire_key(ORG, KEY, late) == 0
    assert written["rows"] == [] and written["audits"] == []
    # It deleted the pending rows: each is written again `purged`, which the decision
    # purge leaves, and its audit row counts it.
    stored_after = []
    written["stored"] = late
    assert await app._expire_key(ORG, KEY, late) == 1
    assert purges == [[KEY], [KEY]]
    (row,) = written["rows"]
    assert (row.record_id, row.state, row.reason) == ("v2", rd.PURGED, rd.PROVIDER)
    ((_ns, audit),) = written["audits"]
    assert (audit["action"], audit["reason"]) == ("rederive_purged", rd.PROVIDER)


@pytest.mark.parametrize("refused", ["read", "move"])
async def test_an_expiry_whose_row_cannot_move_to_the_version_left_purges_it_whole(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """Fails when a lock (read before any write, or set since the read) or the blacklist
    that refuses the row's move to the version left keeps an expired version: its rows
    stay pending past their deadline, every pass meets the same refusal, and the decision
    is served stripped and being stated again for good. A privacy removal's whole delete
    goes past the lock, as the removal's own pass does."""
    from server.memory.domain import lock

    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    purges: list[Any] = []
    settled: list[Any] = []

    async def purge_decisions(org: str, keys: Any, **kw: Any) -> int:
        purges.append(list(keys))
        written["stored"] = []
        return 1

    async def settle(org: str, key: Any, plan: Any, *, row: Any) -> None:
        assert row is head  # the settle's audit row takes its label from the head read
        settled.append(plan)
        raise HTTPException(423, detail={"code": "LOCKED", "message": "locked"})

    plan = SimpleNamespace(current="v1", moves=True, dropped=())
    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "expiry_plan", lambda *_a, **_k: plan)
    monkeypatch.setattr(decision_versions_read, "versions", _async({}))
    monkeypatch.setattr(decision_current, "key_edges", _async([]))
    monkeypatch.setattr(decision_purge, "settle_versions", settle)
    monkeypatch.setattr(decision_purge, "purge_versions", _raising(AssertionError("purged")))
    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    monkeypatch.setattr(lock, "refuses", lambda row, action: refused == "read")
    late = [_row(reason=rd.REFUSED)]
    written["stored"] = late
    assert await app._expire_key(ORG, KEY, late) == 1
    assert purges == [[KEY]] and len(settled) == (refused == "move")
    (row,) = written["rows"]
    assert (row.state, row.reason) == (rd.PURGED, rd.REFUSED)
    # Any other failure of the settle goes up, the rows left for the next pass.
    monkeypatch.setattr(lock, "refuses", lambda row, action: False)
    monkeypatch.setattr(decision_purge, "settle_versions", _raising(PreconditionFailedError("x")))
    written["stored"], written["rows"] = late, []
    with pytest.raises(PreconditionFailedError):
        await app._expire_key(ORG, KEY, late)
    assert purges == [[KEY]] and written["rows"] == []


@pytest.mark.parametrize(
    ("there", "author", "cause", "restore", "mark"),
    [
        (dict(pinned=True), "worker:knowledge-source-sync", "privacy_request", False, "pinned"),
        (dict(pinned=True), "worker:knowledge-source-sync", "privacy_request", True, "restored"),
        (dict(), "worker:knowledge-source-sync", "privacy_request", True, "restored"),
        (dict(), "user:u-1", "privacy_request", False, "edited"),
        (dict(pinned=True), "worker:knowledge-source-sync", "rolling_expired", True, ""),
        (dict(), "worker:knowledge-source-sync", "privacy_request", False, ""),
        (dict(pinned=True, tombstoned_at=T0), "user:u-1", "privacy_request", True, ""),
        (None, "user:u-1", "privacy_request", False, ""),
        (dict(), None, "privacy_request", False, None),
    ],
    ids=[
        "pinned",
        "restored, then pinned",
        "restored",
        "edited",
        "terms",
        "no one behind it",
        "tombstoned",
        "no row there",
        "author not read",
    ],
)
async def test_an_expiry_leaves_the_row_under_the_other_name_a_person_stands_behind(
    written: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    there: dict[str, Any] | None,
    author: str | None,
    cause: str,
    restore: bool,
    mark: str | None,
) -> None:
    """The decision is served under both names of its key (a supersede that failed), and
    the expiry leaves it no version, from rows a plan queued that read the namespace's row
    alone. A pin on the row under the other name, a text a person wrote there, or a
    restore its own `kept` edge records keeps that row from the whole purge, which takes
    the namespace's name alone and writes why to the key's `deleted` edges, a restore
    whatever reason comes first; a provider's terms, a row no one stands behind, a
    tombstone or no row there take both. With the author of the row there not read,
    nothing is purged and a later pass tries again. Fails when the purge takes a row a
    person stood behind, reads no row under the other name, or passes no restore a pin
    comes before (the lineage worker's residue pass would take the restored row once the
    pin is removed)."""
    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    purges: list[dict[str, Any]] = []
    rows: dict[Any, Any] = {}
    if there is not None:
        base = dict(
            namespace="team~derived",
            memory_key=KEY[4],
            memory_id=MID,
            status="active",
            tombstoned_at=None,
            pinned=False,
            verified_by="",
            verified_sha256="",
            content_sha256="sha-edit",
            value="",
            tags=["decision"],
        )
        rows[(ORG, *KEY)] = SimpleNamespace(**(base | there))

    async def content_authors(org: str, ns: str, pairs: Any) -> dict[str, str]:
        return {k: author for k, _sha in pairs if ns == "team~derived" and author}

    async def purge_decisions(org: str, keys: Any, **kw: Any) -> int:
        purges.append(kw)
        written["stored"] = []
        return 1

    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "expiry_plan", lambda *_a, **_k: SimpleNamespace(current=None))
    monkeypatch.setattr(decision_versions_read, "versions", _async({}))
    kept = replace(_edge(TICKET, ("v2",)), state="kept", kept_by="restored")
    monkeypatch.setattr(decision_current, "key_edges", _async([kept] if restore else []))
    monkeypatch.setattr(decision_purge, "heads_under_other_name", _async(rows))
    monkeypatch.setattr(decision_sources, "content_authors", content_authors)
    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    # The kept row's history there states none of the decision's texts.
    stated = decision_purge.Stated([frozenset({"sha-v1"})], [1])
    monkeypatch.setattr(decision_purge, "stated_by_key", _async(stated))
    monkeypatch.setattr(decision_purge, "stating_under_other_name", _async({}))
    late = [_row(cause=cause)]
    written["stored"] = late
    assert await app._expire_key(ORG, KEY, late) == (0 if mark is None else 1)
    # Why the row there stays ('' for none) keeps the key's row there, and is written to
    # its `deleted` edges.
    expected = [] if mark is None else [{KEY[4]: mark} if mark else {}]
    assert [dict(kw["kept_there"]) for kw in purges] == expected


@pytest.mark.parametrize("case", ["redacted", "left", "refused"])
async def test_an_expiry_under_a_kept_row_redacts_its_history_before_the_purge(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The expiry leaves the decision no version, and a person pinned its row under the
    other name, whose history still states v1's text: a strip an earlier build queued,
    which read no other name. Before the purge takes the namespace's name alone, that
    history loses the texts of the decision's records, in either stage form, and of its
    memory versions under the namespace's name, and keeps the row's own text in either
    form. While a version is left, nothing is purged and the rows stay pending for a later
    pass; a version refused as the row's live head ends the wait, noted a failure of the
    pass. Fails when the expiry purges under the kept row with its history unredacted,
    which writes every edge of the key `deleted`, so no later pass reaches it."""
    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    own = "Decided v2."
    there = SimpleNamespace(
        namespace="team~derived",
        memory_key=KEY[4],
        memory_id=MID,
        status="active",
        tombstoned_at=None,
        pinned=True,
        verified_by="",
        verified_sha256="",
        value=own,
        content_sha256=sha256_value(own),
        tags=["decision"],
    )
    v1 = frozenset({sha256_value("Decided v1."), sha256_value("Proposed v1.")})
    calls: list[Any] = []
    failures: list[str] = []

    async def stating(org: str, key: Any, texts: Any, **kw: Any) -> dict[int, str]:
        calls.append(("read", set(texts), set(kw["keeping"]), list(kw["scrubbed"])))
        return {3: sha256_value("Decided v1.")}

    async def redact(org: str, key: Any, texts: Any, *, found: Any, **kw: Any) -> Any:
        calls.append(("redact", dict(found)))
        return decision_purge.Redaction(left=case == "left", refused=int(case == "refused"))

    async def purge_decisions(org: str, keys: Any, **kw: Any) -> int:
        calls.append(("purge", dict(kw["kept_there"])))
        written["stored"] = []
        return 1

    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "expiry_plan", lambda *_a, **_k: SimpleNamespace(current=None))
    monkeypatch.setattr(decision_versions_read, "versions", _async({}))
    monkeypatch.setattr(decision_current, "key_edges", _async([]))
    monkeypatch.setattr(decision_purge, "heads_under_other_name", _async({(ORG, *KEY): there}))
    monkeypatch.setattr(
        decision_sources, "content_authors", _async({KEY[4]: "worker:knowledge-source-sync"})
    )
    monkeypatch.setattr(
        decision_purge, "stated_by_key", _async(decision_purge.Stated([v1], [1, 2]))
    )
    monkeypatch.setattr(decision_purge, "stating_under_other_name", stating)
    monkeypatch.setattr(decision_purge, "redact_other_name", redact)
    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    monkeypatch.setattr(app.pass_context, "note_failure", lambda e, what="": failures.append(what))
    late = [_row()]
    written["stored"] = late
    got = await app._expire_key(ORG, KEY, late)
    keeping = {sha256_value(own), sha256_value("Proposed v2.")}
    assert calls[:2] == [
        ("read", set(v1), keeping, [1, 2]),
        ("redact", {3: sha256_value("Decided v1.")}),
    ]
    if case == "left":
        assert got == 0 and calls[2:] == [] and written["rows"] == []
    else:
        assert got == 1 and calls[2:] == [("purge", {KEY[4]: "pinned"})]
    assert failures == (["redact_other_name"] if case == "refused" else [])


async def test_a_row_under_the_other_name_a_person_restored_is_kept_whichever_edge_comes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision's row under the key's other name, which a person restored while one of
    its documents is gone: its edge there is kept for the restore, after another kept for
    a version a person attested. Fails when the frozen rule reads the first kept edge
    alone: nobody stands behind the row, so the expiry purges the row a person restored
    under both names."""
    own = "Decided v2."
    there = SimpleNamespace(
        namespace="team~derived",
        memory_key=KEY[4],
        memory_id=MID,
        status="active",
        tombstoned_at=None,
        pinned=False,
        verified_by="",
        verified_sha256="",
        value=own,
        content_sha256=sha256_value(own),
        tags=["decision"],
    )
    kept: dict[str, Any] = dict(state="kept", cause="deleted")
    edges = [
        replace(_edge(TICKET, ("v1",)), kept_by="attested", **kept),
        replace(_edge(MEETING, ("v2",)), kept_by="restored", **kept),
    ]
    monkeypatch.setattr(decision_purge, "heads_under_other_name", _async({(ORG, *KEY): there}))
    monkeypatch.setattr(
        decision_sources, "content_authors", _async({KEY[4]: "worker:knowledge-source-sync"})
    )
    monkeypatch.setattr(decision_current, "key_edges", _async(edges))
    got = await app._kept_under_other_name(ORG, KEY, "privacy_request")
    assert got == app._KeptThere(RESTORED, there)


async def test_an_expiry_under_a_kept_row_that_reads_none_of_the_decisions_texts_waits(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The expiry leaves the decision no version, and a person pinned its row under the
    other name, but the read of the decision's records and memory versions under the
    namespace's name finds none (under the Postgres authority, a commit whose publication
    has not reached ClickHouse yet). Nothing then shows that row's history clean of the
    decision's texts, so nothing is read there, nothing is purged and the rows stay pending
    for a later pass. Fails when the expiry purges under the kept row all the same: its
    confirm writes every edge of the key `deleted`, and no later pass finds the texts that
    history may still state."""
    head = SimpleNamespace(memory_id=MID, value="", tags=[])
    there = SimpleNamespace(
        namespace="team~derived",
        memory_key=KEY[4],
        memory_id=MID,
        status="active",
        tombstoned_at=None,
        pinned=True,
        verified_by="",
        verified_sha256="",
        value="Decided v2.",
        content_sha256=sha256_value("Decided v2."),
        tags=["decision"],
    )
    calls: list[Any] = []

    async def stating(org: str, key: Any, texts: Any, **kw: Any) -> dict[int, str]:
        calls.append("read")
        return {}

    async def purge_decisions(org: str, keys: Any, **kw: Any) -> int:
        calls.append("purge")
        written["stored"] = []
        return 1

    monkeypatch.setattr(app, "_head", _async(head))
    monkeypatch.setattr(app, "review_lease", _lease)
    monkeypatch.setattr(app, "expiry_plan", lambda *_a, **_k: SimpleNamespace(current=None))
    monkeypatch.setattr(decision_versions_read, "versions", _async({}))
    monkeypatch.setattr(decision_current, "key_edges", _async([]))
    monkeypatch.setattr(decision_purge, "heads_under_other_name", _async({(ORG, *KEY): there}))
    monkeypatch.setattr(
        decision_sources, "content_authors", _async({KEY[4]: "worker:knowledge-source-sync"})
    )
    monkeypatch.setattr(decision_purge, "stated_by_key", _async(decision_purge.Stated([], [])))
    monkeypatch.setattr(decision_purge, "stating_under_other_name", stating)
    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    late = [_row()]
    written["stored"] = late
    assert await app._expire_key(ORG, KEY, late) == 0
    assert calls == [] and written["rows"] == [] and written["stored"] == late


async def test_an_expiry_of_a_decision_deleted_meanwhile_ends_its_rows_gone(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "_head", _async(None))
    assert await app._expire_key(ORG, KEY, [_row(reason=rd.PROVIDER)]) == 1
    (row,) = written["rows"]
    assert (row.state, row.reason) == (rd.PURGED, app.GONE)


async def test_no_version_is_purged_while_the_mutation_tables_are_behind(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decision_purge, "mutations_behind", _async(True))
    monkeypatch.setattr(app, "_expire_key", _purging)
    result = app.PassResult()
    await app.expire([(ORG, _row())], result, deadline=1e12)
    assert written["rows"] == [] and result.purged == 0


async def test_a_failed_expiry_leaves_its_rows_pending_for_the_next_pass(
    written: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decision_purge, "mutations_behind", _async(False))
    monkeypatch.setattr(app, "_expire_key", _raising(RuntimeError("lease store down")))
    result = app.PassResult()
    await app.expire([(ORG, _row())], result, deadline=1e12)
    assert written["rows"] == [] and result.errors == ["team: expire RuntimeError"]


# --- the reads that wait for it ---------------------------------------------------------


async def test_reads_name_each_pending_version_and_offer_nothing_when_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fleet read that failed, or a gate not yet open, makes a read serve a
    stripped version as settled, or when a failed read of the pending rows offers a mined
    decision's review actions over its empty text, which `decision.review` then refuses:
    the review queue offers none on the same failure."""
    from server.memory.app import decision_trust as trust
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.domain.review_state import RowFacts
    from server.observability import degradations

    other = "00000000-0000-0000-0000-0000000000b2"
    mined = dict(
        memory_id=MID,
        memory_type="decision",
        namespace=KEY[0],
        agent=EXTRACTOR_AGENT,
        user_id=KEY[2],
        session_id=KEY[3],
        memory_key=KEY[4],
    )
    recorded = {**mined, "memory_id": other, "agent": "planner", "memory_key": "pricing:own"}
    monkeypatch.setattr(store, "pending_of", _async({trust._key(mined): {"v2"}}))
    monkeypatch.setattr(decision_gates, "rederive_ready", _async(False))
    assert await trust.rederiving_of(ORG, [mined]) == {MID}
    monkeypatch.setattr(store, "pending_of", _raising(RuntimeError("down")))
    with degradations.scoped() as notes:
        assert await trust.rederiving_of(ORG, [mined]) is None
    assert any("rederiving_unread" in str(n) for n in notes)

    offered: list[tuple[str, bool]] = []

    def offer(t: Any, reviews: Any, records: Any, row: RowFacts, *_a: Any, **_k: Any) -> None:
        offered.append((t.origin, row.rederiving))

    monkeypatch.setattr(trust, "_offer", offer)
    monkeypatch.setattr(trust, "adopted", lambda records, facts: [])
    monkeypatch.setattr(trust, "derive_confirmation", lambda *_a, **_k: None)
    facts = RowFacts(MID, "decision", "active", False, "", "sha", True)
    reviews = trust._Reviews(
        facts={MID: facts, other: replace(facts, memory_id=other, extractor_row=False)},
        records=SimpleNamespace(get=lambda mid: []),  # type: ignore[arg-type]
        writable=frozenset({KEY[0]}),
    )
    for pending, expected in (
        (None, [("recorded", False)]),
        (frozenset({MID}), [("chat", True), ("recorded", False)]),
    ):
        offered.clear()
        out = {MID: trust.TrustFields(origin="chat"), other: trust.TrustFields(origin="recorded")}
        await trust._apply_reviews(
            ORG,
            out,
            [mined, recorded],
            reviews,
            with_reviews=False,
            row_docs={MID: SimpleNamespace()},  # type: ignore[dict-item]
            rederiving=pending,
        )
        assert offered == expected


async def test_a_candidate_is_not_placed_on_a_decision_being_stated_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import decision_lineage_write as placing

    row = SimpleNamespace(
        namespace=KEY[0], agent=KEY[1], user_id=KEY[2], session_id=KEY[3], memory_key=KEY[4]
    )
    other = SimpleNamespace(
        namespace="team", agent=KEY[1], user_id="-", session_id="-", memory_key="pricing:other"
    )
    found = [SimpleNamespace(key=r.memory_key, row=r) for r in (other, row)]
    monkeypatch.setattr(store, "pending_of", _async({KEY: {"v2"}}))
    assert await placing._rederiving(ORG, found) == KEY[4]  # type: ignore[arg-type]
    monkeypatch.setattr(store, "pending_of", _async({}))
    assert await placing._rederiving(ORG, found) == ""  # type: ignore[arg-type]


async def test_only_the_mined_rows_of_a_page_are_read_for_their_pending_rederivations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import decision_trust as trust
    from server.memory.domain.lineage import EXTRACTOR_AGENT

    mined = (KEY[0], EXTRACTOR_AGENT, "-", "-", KEY[4])

    def head(agent: str, mid: str) -> Any:
        return SimpleNamespace(
            memory_id=mid,
            namespace=KEY[0],
            agent=agent,
            user_id="-",
            session_id="-",
            memory_key=KEY[4],
        )

    asked: list[Any] = []

    async def pending_of(org: str, keys: Any) -> dict[Any, set[str]]:
        asked.append(set(keys))
        return {mined: {"v2"}}

    monkeypatch.setattr(store, "pending_of", pending_of)
    page = [head(EXTRACTOR_AGENT, MID), head("planner", "00000000-0000-0000-0000-0000000000b2")]
    # A review queue row's head, read by its own identity; a recorded row is not read.
    assert await trust.rederiving_of(ORG, page) == {MID}
    assert asked == [{mined}]
