"""A decision's versions as `memory.history` serves them: by said time, each with the
sources that said it, under the checks the page's rows passed."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.past_time import bound_time
from server.knowledge.app.discussion_reads import ItemFacts
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_history, decision_versions_read, past_time
from server.memory.app.decision_trust import CitedDocs
from server.memory.app.decision_versions_read import KeyVersions, key_versions
from server.memory.app.past_time import HistoryGuard
from server.memory.domain.decision_schema import DECISION_TAG
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Quote
from server.memory.domain.redaction_lineage import Version
from server.memory.store.history import HistoryVersion
from server.memory.store.records import KindRecord

KEY = "decision:" + "b" * 32
WRITER = (EXTRACTOR_AGENT, "-", "-")
T0 = datetime(2031, 3, 2, 9, 0, tzinfo=UTC)
PERSON = "user:ana@example.com"


def _record(
    rid: str, outcome: str, *, said: datetime | None, at: datetime, status: str = "superseded"
) -> KindRecord:
    payload = {"category": "storage", "scenario": "Which queue backs the jobs", "outcome": outcome}
    return KindRecord(KEY, WRITER, rid, json.dumps(payload), at, status, said)


def _gone(record: KindRecord) -> KindRecord:
    return record._replace(
        record_json=json.dumps(json.loads(record.record_json) | {"source_gone": True})
    )


def _edge(
    uri: str,
    *,
    said: datetime | None,
    record_ids: tuple[str, ...] = (),
    stance: str = "states",
    namespace: str = "team",
    speaker: str = "Ana",
    quotes: tuple[Quote, ...] = (),
) -> LineageEdge:
    return LineageEdge(
        org="acme",
        key=("team", *WRITER, KEY),
        doc_namespace=namespace,
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-000000000001",
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=quotes,
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        said_at=said,
        speaker=speaker,
        record_ids=record_ids,
        stance=stance,
    )


def _quote(speaker: str, record_id: str = "", offset: int | None = 65_000) -> Quote:
    return Quote("we use the stream", 3, speaker, offset, None, None, "", record_id=record_id)


def _facts(uri: str, title: str) -> ItemFacts:
    return ItemFacts(
        source_uri=uri,
        revision=1,
        title=title,
        topic="",
        item_time=None,
        source_name="",
        source_link="https://files.example.com/" + uri,
        recording_link="",
        participant_emails=frozenset(),
        recording_files=0,
    )


def _row(
    version: int, *, writer: tuple[str, str, str] = WRITER, decision: bool = True
) -> HistoryVersion:
    agent, user_id, session_id = writer
    return HistoryVersion.from_row(
        {
            "memory_id": "00000000-0000-0000-0000-000000000001",
            "version": version,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "tags": [DECISION_TAG] if decision else [],
        }
    )


def _guard(anonymized: dict[Any, Any] | None = None) -> HistoryGuard:
    return HistoryGuard(KEY, frozenset(), anonymized or {}, frozenset())


class _Reads:
    """The reads `versions` makes, each answering what a case sets and counting its calls."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        records: Sequence[KindRecord],
        edges: Sequence[LineageEdge],
        history: Sequence[Version] = (),
        *,
        readable: frozenset[str] = frozenset({"team"}),
        facts: dict[tuple[str, str], ItemFacts] | None = None,
        refused: frozenset[int] = frozenset(),
    ) -> None:
        self.calls = 0
        read = key_versions(EXTRACTOR_AGENT, list(records), list(edges), list(history), {})

        async def versions_with_writer(
            org: str, namespace: str, keys: Sequence[str]
        ) -> dict[str, KeyVersions]:
            self.calls += 1
            return {KEY: KeyVersions(WRITER, read)} if records else {}

        async def refused_texts(
            org: str, namespace: str, user_id: str, values: Sequence[Any], *, erasure_only: bool
        ) -> set[int]:
            assert not erasure_only
            return set(refused)

        async def cited_documents(org: str, cited: Any, page: Any, **_: Any) -> CitedDocs:
            assert page == {"team"}
            return CitedDocs(set(readable), dict(facts or {}), set())

        monkeypatch.setattr(decision_versions_read, "versions_with_writer", versions_with_writer)
        monkeypatch.setattr(past_time, "refused_texts", refused_texts)
        monkeypatch.setattr(decision_history, "cited_documents", cited_documents)


async def _versions(
    listed: Sequence[HistoryVersion] = (_row(300),), guard: HistoryGuard | None = None
) -> list[Any]:
    history = await decision_history.versions("acme", "team", KEY, listed, guard or _guard())
    return list(history.versions)


async def test_versions_list_by_said_time_with_ties_broken_by_ingest_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v1 = _record("v1", "Use cron", said=T0, at=T0)
    # Mined last, said first: a version found after a later one.
    v0 = _record("v0", "Use files", said=T0 - timedelta(days=2), at=T0 + timedelta(days=3))
    # Said at v1's time, ingested after it: the tie goes by ingest time.
    v2 = _record("v2", "Use the queue", said=T0, at=T0 + timedelta(hours=1))
    v3 = _record("v3", "Use the stream", said=T0 + timedelta(days=1), at=T0, status="active")
    _Reads(monkeypatch, [v3, v1, v2, v0], [])
    out = await _versions()
    assert [v.version_id for v in out] == ["v0", "v1", "v2", "v3"]
    assert [(v.current, v.superseded) for v in out] == [
        (False, True),
        (False, True),
        (False, True),
        (True, False),
    ]
    assert out[3].statement == "Which queue backs the jobs. Decided Use the stream."


async def test_sources_list_by_said_time_and_an_untagged_edge_says_the_active_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _record("v1", "Use cron", said=T0, at=T0)
    new = _record("v2", "Use the stream", said=T0 + timedelta(days=1), at=T0, status="active")
    edges = [
        _edge("late.md", said=T0 + timedelta(days=4), stance="restates", record_ids=("v2",)),
        # An edge an earlier build wrote names no version: it says the active one.
        _edge("untagged.md", said=None, stance=""),
        _edge("first.md", said=T0, record_ids=("v1",)),
        _edge("change.md", said=T0 + timedelta(days=1), stance="changes", record_ids=("v2",)),
        # Folded past the lineage limit: left out, as the decision's count names it.
        _edge("folded.md", said=T0 + timedelta(days=2), stance="folded", record_ids=("v2",)),
    ]
    _Reads(monkeypatch, [old, new], edges)
    first, second = await _versions()
    assert [s.address for s in first.lineage] == ["first.md"]
    assert [(s.address, s.stance) for s in second.lineage] == [
        ("untagged.md", ""),
        ("change.md", "changes"),
        ("late.md", "restates"),
    ]


async def test_a_source_the_caller_cannot_read_serves_no_title_address_or_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    only = _record("v1", "Use the stream", said=T0, at=T0, status="active")
    edges = [
        _edge("own.md", said=T0, quotes=(_quote("Ben"),)),
        _edge(
            "other.md", said=T0 + timedelta(hours=1), namespace="private", quotes=(_quote("Cy"),)
        ),
    ]
    facts = {
        ("team", "own.md"): _facts("own.md", "Storage review"),
        ("private", "other.md"): _facts("other.md", "Private review"),
    }
    _Reads(monkeypatch, [only], edges, facts=facts)
    ((own, other),) = [v.lineage for v in await _versions()]
    assert (own.source_title, own.address, own.link) == (
        "Storage review",
        "own.md",
        "https://files.example.com/own.md",
    )
    assert (own.speaker, own.offset_ms, own.origin) == ("Ben", 65_000, "meeting")
    # The decision's own copy of who said it and when stays; the document's facts do not.
    assert (other.source_title, other.address, other.link) == ("", "", "")
    assert (other.speaker, other.offset_ms, other.said_at) == (
        "Cy",
        65_000,
        T0 + timedelta(hours=1),
    )


async def test_a_version_whose_only_source_was_removed_says_so_on_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = _gone(_record("v1", "Use cron", said=T0, at=T0))
    current = _record("v2", "Use the stream", said=T0 + timedelta(days=1), at=T0, status="active")
    _Reads(monkeypatch, [kept, current], [])
    out = await _versions()
    assert [(v.version_id, v.source_gone) for v in out] == [("v1", True), ("v2", False)]


async def test_a_scrubbed_version_names_no_speaker(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"outcome": "Use cron", "scrubbed": True}
    scrubbed = KindRecord(KEY, WRITER, "v1", json.dumps(payload), T0, "superseded", T0)
    current = _record("v2", "Use the stream", said=T0 + timedelta(days=1), at=T0, status="active")
    edge = _edge("a.md", said=T0, record_ids=("v1", "v2"), quotes=(_quote("Ana", "v2"),))
    _Reads(monkeypatch, [scrubbed, current], [edge])
    first, second = await _versions()
    assert first.lineage[0].speaker == ""
    assert second.lineage[0].speaker == "Ana"


async def test_who_changed_each_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.hashing import sha256_value
    from server.memory.domain.decision_statement import memory_value

    def sha(outcome: str) -> str:
        return sha256_value(
            memory_value({"scenario": "Which queue backs the jobs", "outcome": outcome})
        )

    found_late = _record("v0", "Use files", said=T0 - timedelta(days=1), at=T0 + timedelta(days=2))
    current = _record("v1", "Use the stream", said=T0, at=T0, status="active")
    history = [
        Version(140, sha("Use the stream"), "agent:x"),
        Version(100, sha("Use the stream"), PERSON),
    ]
    _Reads(monkeypatch, [found_late, current], [], history)
    out = await _versions()
    # The memory versions as decimal strings, as each row's `version_text` names it.
    assert [(v.version_id, v.changed_by, v.memory_versions) for v in out] == [
        ("v0", SYNC_WORKER_ACTOR, []),
        ("v1", PERSON, ["100", "140"]),
    ]


async def test_no_versions_unless_the_page_lists_a_decision_row_of_their_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_record("v1", "Use cron", said=T0, at=T0, status="active")], [])
    # A page the checks emptied, and a writer's row that is no decision, read nothing.
    assert await _versions(listed=()) == []
    assert await _versions(listed=(_row(1, decision=False),)) == []
    assert reads.calls == 0
    # Another writer's decision row: the decision's records are not that writer's.
    assert await _versions(listed=(_row(1, writer=("agent-x", "-", "-")),)) == []
    assert reads.calls == 1
    assert [v.version_id for v in await _versions()] == ["v1"]


async def test_a_refused_version_serves_no_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    v1 = _record("v1", "Use cron", said=T0, at=T0)
    v2 = _record("v2", "Use the stream", said=T0 + timedelta(days=1), at=T0, status="active")
    _Reads(monkeypatch, [v1, v2], [], refused=frozenset({0}))
    out = await _versions()
    assert [v.statement for v in out] == ["", "Which queue backs the jobs. Decided Use the stream."]


async def test_a_version_an_expiry_anonymized_serves_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.hashing import sha256_value
    from server.memory.domain.decision_statement import memory_value

    def text(outcome: str) -> str:
        return memory_value({"scenario": "Which queue backs the jobs", "outcome": outcome})

    through = int((T0 + timedelta(days=1)).timestamp()) * 10**9
    # Found after a later version, with no memory version: written before the mark.
    v0 = _record("v0", "Use files", said=T0 - timedelta(days=3), at=T0)
    v1 = _record("v1", "Use cron", said=T0 - timedelta(days=2), at=T0)
    v2 = _record("v2", "Use the stream", said=T0, at=T0, status="active")
    history = [
        Version(through - 5, sha256_value(text("Use cron"))),
        Version(through + 5, sha256_value(text("Use the stream"))),
    ]
    _Reads(monkeypatch, [v0, v1, v2], [], history)
    anonymized = {(*WRITER, KEY): (through, bound_time(through), "expired")}
    out = await _versions(guard=_guard(anonymized))
    assert [(v.version_id, v.statement) for v in out] == [
        ("v0", ""),
        ("v1", ""),
        ("v2", text("Use the stream")),
    ]


async def test_a_high_decisions_served_statements_are_audited_past_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of one row of a high decision serves every version's statement: each memory
    version holding a served statement is audited once, the row the page audited is not
    named again, a version that holds no memory version is audited by its record id, and a
    refused version, which serves no statement, is not audited."""
    from server.core.hashing import sha256_value
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app import curation
    from server.memory.domain.decision_statement import memory_value

    def sha(outcome: str) -> str:
        return sha256_value(
            memory_value({"scenario": "Which queue backs the jobs", "outcome": outcome})
        )

    found_late = _record("v0", "Use files", said=T0 - timedelta(days=2), at=T0 + timedelta(days=2))
    refused = _record("v1", "Use cron", said=T0 - timedelta(days=1), at=T0)
    current = _record("v2", "Use the stream", said=T0, at=T0, status="active")
    history = [
        Version(100, sha("Use cron"), PERSON),
        Version(200, sha("Use the stream"), PERSON),
        Version(300, sha("Use the stream"), PERSON),
    ]
    _Reads(monkeypatch, [found_late, refused, current], [], history, refused=frozenset({1}))
    page = [_row(300)]
    decided = await decision_history.versions("acme", "team", KEY, page, _guard())
    assert decided.memory_id == "00000000-0000-0000-0000-000000000001"
    emitted: list[dict[str, Any]] = []

    async def high(org: str, namespace: str, key: str, ids: Sequence[str]) -> set[str]:
        return set(ids)

    async def emit_many(event: str, *, subjects: list[dict[str, Any]], **_: Any) -> None:
        emitted.extend(subjects)

    monkeypatch.setattr("server.memory.store.high_memory_ids", high)
    monkeypatch.setattr(curation._audit, "emit_many", emit_many)
    asked = MemoryHistoryInput(org="acme", namespace="team", agent="a", memory_key=KEY)
    await curation._audit_high_history(asked, page, _guard(), decided)
    named = {"memory_key": KEY, "memory_id": decided.memory_id}
    assert emitted == [
        {**named, "version": 300},
        {**named, "version_id": "v0"},
        {**named, "version": 200},
    ]

    # A row with no high version audits nothing, its decision versions included.
    emitted.clear()

    async def plain(org: str, namespace: str, key: str, ids: Sequence[str]) -> set[str]:
        return set()

    monkeypatch.setattr("server.memory.store.high_memory_ids", plain)
    await curation._audit_high_history(asked, page, _guard(), decided)
    assert emitted == []
