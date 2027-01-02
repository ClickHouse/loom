"""A decision's versions as `memory.history` serves them: by said time, each with the
sources that said it, under the checks the page's rows passed."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.core.past_time import bound_time
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.app import decision_history, decision_trust, decision_versions_read, past_time
from server.memory.app.decision_trust import CitedDocs
from server.memory.app.decision_versions_read import key_versions
from server.memory.app.past_time import HistoryGuard
from server.memory.domain.decision_schema import DECISION_TAG
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, MemoryKey, Quote
from server.memory.domain.redaction_lineage import Version
from server.memory.store import decision_rederivations
from server.memory.store.history import HistoryVersion
from server.memory.store.records import KindRecord
from server.observability import degradations

KEY = "decision:" + "b" * 32
WRITER = (EXTRACTOR_AGENT, "-", "-")
T0 = datetime(2031, 3, 2, 9, 0, tzinfo=UTC)
# When the key's current life began: before every record a case writes in it.
BORN = T0 - timedelta(days=1)
PERSON = "user:ana@example.com"
MEMORY_ID = "00000000-0000-0000-0000-000000000001"


def _record(
    rid: str,
    outcome: str,
    *,
    said: datetime | None,
    at: datetime,
    status: str = "superseded",
    **fields: Any,
) -> KindRecord:
    payload = {
        "category": "storage",
        "scenario": "Which queue backs the jobs",
        "outcome": outcome,
        **fields,
    }
    return KindRecord(KEY, WRITER, rid, json.dumps(payload), at, status, said)


def _text(record: KindRecord, *, proposed: bool = False) -> str:
    """The memory row's text a decision write of `record` stores."""
    return memory_value(json.loads(record.record_json), proposed=proposed)


def _sha(record: KindRecord, *, proposed: bool = False) -> str:
    return sha256_value(_text(record, proposed=proposed))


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
    origin: str = "meeting",
) -> LineageEdge:
    return LineageEdge(
        org="acme",
        key=("team", *WRITER, KEY),
        doc_namespace=namespace,
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-000000000001",
        section="",
        doc_revision=1,
        origin=origin,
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


def _quote(
    speaker: str,
    record_id: str = "",
    offset: int | None = 65_000,
    permalink: str = "",
    recording_file: int = 0,
) -> Quote:
    return Quote(
        "we use the stream",
        3,
        speaker,
        offset,
        None,
        None,
        permalink,
        recording_file=recording_file,
        record_id=record_id,
    )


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
    version: int,
    *,
    writer: tuple[str, str, str] = WRITER,
    decision: bool = True,
    memory_id: str = MEMORY_ID,
    sensitivity: str = "",
) -> HistoryVersion:
    agent, user_id, session_id = writer
    return HistoryVersion.from_row(
        {
            "namespace": "team",
            "memory_id": memory_id,
            "source_class": "",
            "sensitivity": sensitivity,
            "version": version,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "tags": [DECISION_TAG] if decision else [],
        }
    )


def _named(writer: tuple[str, str, str], value: Any) -> dict[Any, Any]:
    """`value` for the writer's key under the namespace and its shadow, which
    `memory.history` judges apart (`past_time.NamedKey`)."""
    return {(name, (*writer, KEY)): value for name in ("team", "team~derived")}


def _guard(anonymized: dict[Any, Any] | None = None, *, began: datetime = BORN) -> HistoryGuard:
    return HistoryGuard(
        KEY, frozenset(), anonymized or {}, frozenset(), life_began=_named(WRITER, began)
    )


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
        proposed: bool = False,
    ) -> None:
        self.calls = 0
        self.probed: list[str] = []
        self.cited: dict[str, set[str]] = {}
        read = key_versions(
            EXTRACTOR_AGENT, list(records), list(edges), list(history), {}, proposed=proposed
        )

        async def versions(
            org: str, namespace: str, keys: Sequence[str]
        ) -> dict[MemoryKey, list[VersionRead]]:
            self.calls += 1
            return {(namespace, *WRITER, KEY): read} if records else {}

        async def refused_texts(
            org: str, namespace: str, user_id: str, values: Sequence[Any], *, erasure_only: bool
        ) -> set[int]:
            assert not erasure_only
            self.probed.extend(values)
            return set(refused)

        async def cited_documents(org: str, cited: Any, page: Any, **_: Any) -> CitedDocs:
            assert page == {"team"}
            self.cited = cited
            return CitedDocs(set(readable), dict(facts or {}), set())

        async def none_pending(org: str, keys: Any) -> dict[MemoryKey, set[str]]:
            return {}

        monkeypatch.setattr(decision_versions_read, "versions", versions)
        monkeypatch.setattr(past_time, "refused_texts", refused_texts)
        monkeypatch.setattr(decision_history, "cited_documents", cited_documents)
        monkeypatch.setattr(decision_rederivations, "pending_of", none_pending)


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
    reads = _Reads(monkeypatch, [old, new], edges)
    first, second = await _versions()
    # A folded source is never served, so its document is not read either.
    assert reads.cited == {"team": {"late.md", "untagged.md", "first.md", "change.md"}}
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


async def test_a_per_item_decision_names_only_its_sources_in_the_item_it_governs_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the history of a per-item decision, read in its mirror, names a source in
    another item of its lineage by title, address, link, speaker or place in a recording,
    or reads that item's document: its check admitted the caller to the item it governs
    from alone."""
    only = _record("v1", "Use the stream", said=T0, at=T0, status="active")
    edges = [
        _edge("item.md", said=T0, quotes=(_quote("Ben"),)),
        _edge("other.md", said=T0 + timedelta(hours=1), quotes=(_quote("Cy"),)),
    ]
    facts = {
        ("team", "item.md"): _facts("item.md", "Storage review"),
        ("team", "other.md"): _facts("other.md", "Other review"),
    }
    reads = _Reads(monkeypatch, [only], edges, facts=facts)
    history = await decision_history.versions(
        "acme", "team", KEY, [_row(300)], _guard(), item="item.md"
    )
    ((item, other),) = [v.lineage for v in history.versions]
    assert reads.cited == {"team": {"item.md"}}
    assert (item.source_title, item.address, item.speaker, item.offset_ms) == (
        "Storage review",
        "item.md",
        "Ben",
        65_000,
    )
    assert (other.source_title, other.address, other.link, other.speaker) == ("", "", "", "")
    assert (other.offset_ms, other.recording_file) == (None, 0)
    assert (other.origin, other.said_at, other.stance) == (
        "meeting",
        T0 + timedelta(hours=1),
        "states",
    )


async def test_a_source_serves_the_recording_file_its_offset_counts_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source serves the offset of a quote in a later recording file without
    the file, so a reader places it on the first file's timeline."""
    only = _record("v1", "Use the stream", said=T0, at=T0, status="active")
    edges = [
        _edge("second.md", said=T0, quotes=(_quote("Ben", recording_file=2),)),
        _edge("unquoted.md", said=T0 + timedelta(hours=1)),
    ]
    _Reads(monkeypatch, [only], edges)
    ((second, unquoted),) = [v.lineage for v in await _versions()]
    assert (second.offset_ms, second.recording_file) == (65_000, 2)
    assert (unquoted.offset_ms, unquoted.recording_file) == (None, 0)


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
    # The memory versions as decimal strings, as each row's `version_text` names it. A
    # version found late holds none, and its record names no writer.
    assert [(v.version_id, v.changed_by, v.memory_versions) for v in out] == [
        ("v0", "", []),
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
    # A key whose newest row is no decision: its current life is not the decision's.
    assert await _versions(listed=(_row(2, decision=False), _row(1))) == []
    assert reads.calls == 0
    # Another writer's decision row: the decision's records are not that writer's.
    assert await _versions(listed=(_row(1, writer=("agent-x", "-", "-")),)) == []
    assert reads.calls == 1
    assert [v.version_id for v in await _versions()] == ["v1"]


async def test_a_key_two_writers_hold_serves_the_decision_of_the_newest_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each writer holding an active record of a key has a decision of its own there: the
    history serves the versions of the writer whose decision row the page lists first,
    under that row's memory id."""
    other = ("agent-x", "-", "-")
    mined = _record("v1", "Use cron", said=T0, at=T0, status="active")
    recorded = mined._replace(identity=other, record_id="r1")
    answers = {
        WRITER: key_versions(EXTRACTOR_AGENT, [mined], [], [], {}),
        other: key_versions("agent-x", [recorded], [], [], {}),
    }

    async def versions(
        org: str, namespace: str, keys: Sequence[str]
    ) -> dict[MemoryKey, list[VersionRead]]:
        return {(namespace, *writer, KEY): read for writer, read in answers.items()}

    async def refused_texts(*_a: Any, **_k: Any) -> set[int]:
        return set()

    monkeypatch.setattr(decision_versions_read, "versions", versions)
    monkeypatch.setattr(past_time, "refused_texts", refused_texts)
    guard = HistoryGuard(
        KEY, frozenset(), {}, frozenset(), life_began=_named(WRITER, BORN) | _named(other, BORN)
    )
    newer = _row(400, writer=other, memory_id="00000000-0000-0000-0000-000000000002")
    for listed, served, memory_id in (
        ((newer, _row(300)), "r1", newer.memory_id),
        ((_row(500), newer), "v1", MEMORY_ID),
    ):
        decided = await decision_history.versions("acme", "team", KEY, listed, guard)
        assert [v.version_id for v in decided.versions] == [served]
        assert decided.memory_id == memory_id


async def test_a_failed_versions_read_serves_the_rows_without_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The versions degrade on their own: a failed read answers none and names the read
    in `degraded`, so the page's rows are still served."""

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("records unavailable")

    monkeypatch.setattr(decision_versions_read, "versions", unread)
    with degradations.scoped() as noted:
        decided = await decision_history.versions("acme", "team", KEY, [_row(300)], _guard())
    assert decided is decision_history.NO_HISTORY
    assert any("decision_history: versions_unread" in n for n in noted)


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
    anonymized = _named(WRITER, (through, bound_time(through), "expired"))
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
    refused version, which serves no statement, is not audited. Each subject carries the
    label of the page's row of the decision, so it reaches no reader that row does not."""
    from server.core import audit_label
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
    page = [replace(_row(300), namespace="team~derived", label_set_id=7, reach_removed=())]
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
    await curation._audit_high_history(asked, page, _guard(), decided, "team")
    label = {"namespace": "team~derived", "input_namespaces": [], "label_set_id": 7}
    named = {
        "memory_key": KEY,
        "memory_id": decided.memory_id,
        audit_label.FIELD: [{**label, "reach_removed": []}],
    }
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
    await curation._audit_high_history(asked, page, _guard(), decided, "team")
    assert emitted == []


async def test_a_version_states_its_whole_record_as_its_row_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version's statement is the text its memory row stores: an outcome recorded on the
    decision is a version of its own whose statement carries the realized outcome, and
    that whole text is what the refusal probe reads."""
    made = _record("v1", "Use the stream", said=T0, at=T0)
    realized = {"realized_outcome": "Jobs drain in a minute", "success": True}
    outcome = _record(
        "v2", "Use the stream", said=T0, at=T0 + timedelta(days=5), status="active", **realized
    )
    history = [Version(100, _sha(made)), Version(200, _sha(outcome))]
    reads = _Reads(monkeypatch, [made, outcome], [], history)
    first, second = await _versions()
    assert first.statement == "Which queue backs the jobs. Decided Use the stream."
    assert second.statement == (
        "Which queue backs the jobs. Decided Use the stream. "
        "Realized: Jobs drain in a minute (succeeded)."
    )
    assert (first.memory_versions, second.memory_versions) == (["100"], ["200"])
    assert reads.probed == [first.statement, second.statement]


async def test_a_proposed_decision_reads_as_proposed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stage rides the row, not the record: a version reads as proposed when its
    memory versions hold the proposed text, as decided when they hold the decided one,
    and a version no row states takes the stage of the decision's live row."""
    found_late = _record("v0", "Use files", said=T0 - timedelta(days=1), at=T0 + timedelta(days=1))
    decided = _record("v1", "Use cron", said=T0, at=T0)
    current = _record("v2", "Use the stream", said=T0 + timedelta(days=1), at=T0, status="active")
    history = [Version(100, _sha(decided)), Version(200, _sha(current, proposed=True))]
    _Reads(monkeypatch, [found_late, decided, current], [], history, proposed=True)
    assert [v.statement for v in await _versions()] == [
        "Which queue backs the jobs. Proposed Use files.",
        "Which queue backs the jobs. Decided Use cron.",
        "Which queue backs the jobs. Proposed Use the stream.",
    ]


async def test_a_key_written_again_lists_the_versions_of_its_current_life(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision deleted and recorded again keeps its earlier life's closed records. Once
    the retention window has removed that life the page lists none of its rows, and none
    of its versions either: a version is listed only when its record was written since
    the head's life began, the life's first record in that second among them."""
    old, alive = T0 - timedelta(days=60), T0 - timedelta(days=5)
    earlier = _record("v0", "Use files", said=old, at=old)
    first = _record("v1", "Use cron", said=alive, at=alive)
    current = _record("v2", "Use the stream", said=T0, at=T0, status="active")
    reads = _Reads(monkeypatch, [earlier, first, current], [])
    out = await _versions(guard=_guard(began=alive))
    assert [v.version_id for v in out] == ["v1", "v2"]
    assert reads.probed == [_text(first), _text(current)]
    # A guard that read no head for the key lists none.
    no_head = HistoryGuard(KEY, frozenset(), {}, frozenset())
    assert await _versions(guard=no_head) == []


async def test_a_high_decision_written_again_is_audited_under_its_current_life(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision deleted and recorded again has a new memory id. Its versions are named
    under the current life's id, which the page's newest row holds, so a `high` current
    life after a plain earlier one audits a served statement the page's rows do not hold
    under that id, and does not name the current life's rows the page audited again."""
    from server.core import audit_label
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app import curation

    old, alive = T0 - timedelta(days=60), T0 - timedelta(days=5)
    earlier = _record("v0", "Use files", said=old, at=old)
    first = _record("v1", "Use cron", said=alive, at=alive)
    # Said before v1 and mined after v2: a version of the current life with no row.
    late = _record("v1a", "Use a queue", said=alive - timedelta(hours=1), at=T0 + timedelta(days=1))
    current = _record("v2", "Use the stream", said=T0, at=T0, status="active")
    history = [Version(300, _sha(first), PERSON), Version(400, _sha(current), PERSON)]
    _Reads(monkeypatch, [earlier, first, late, current], [], history)
    reborn = "00000000-0000-0000-0000-000000000002"
    # Newest first: the current life's rows, then the earlier life's.
    page = [
        _row(400, memory_id=reborn, sensitivity="high"),
        _row(300, memory_id=reborn, sensitivity="high"),
        _row(200),
        _row(100),
    ]
    guard = _guard(began=alive)
    decided = await decision_history.versions("acme", "team", KEY, page, guard)
    assert decided.memory_id == reborn
    assert [v.version_id for v in decided.versions] == ["v1a", "v1", "v2"]
    emitted: list[dict[str, Any]] = []

    async def plain(org: str, namespace: str, key: str, ids: Sequence[str]) -> set[str]:
        return set()

    async def emit_many(event: str, *, subjects: list[dict[str, Any]], **_: Any) -> None:
        emitted.extend(subjects)

    monkeypatch.setattr("server.memory.store.high_memory_ids", plain)
    monkeypatch.setattr(curation._audit, "emit_many", emit_many)
    asked = MemoryHistoryInput(org="acme", namespace="team", agent="a", memory_key=KEY)
    await curation._audit_high_history(asked, page, guard, decided, "team")
    named = {"memory_key": KEY, "memory_id": reborn, audit_label.FIELD: []}
    assert emitted == [
        {**named, "version": 400},
        {**named, "version": 300},
        {**named, "version_id": "v1a"},
    ]


async def test_a_failed_reach_read_serves_no_title_address_or_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When which namespaces the caller reads cannot be read, no source serves its title,
    address or link, and the history names the failed read in `degraded`; the decision's
    own copy of who said it stays."""
    only = _record("v1", "Use the stream", said=T0, at=T0, status="active")
    chat = _quote("Ben", permalink="https://chat.example.com/p/1")
    _Reads(monkeypatch, [only], [_edge("own.md", said=T0, origin="chat", quotes=(chat,))])

    async def unread(*_a: Any, **_k: Any) -> CitedDocs:
        raise RuntimeError("grants unavailable")

    monkeypatch.setattr(decision_history, "cited_documents", unread)
    with degradations.scoped() as noted:
        ((source,),) = [v.lineage for v in await _versions()]
    assert (source.source_title, source.address, source.link) == ("", "", "")
    assert source.speaker == "Ben"
    assert any("decision_history: source_reach_unread" in n for n in noted)


async def test_a_failed_facts_read_keeps_a_sources_address_and_chat_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read of a readable namespace's document facts serves its sources with no
    title or document link, while their address and chat link, which need only that the
    caller reads the namespace, stay; the read is named in `degraded`."""
    only = _record("v1", "Use the stream", said=T0, at=T0, status="active")
    chat = _quote("Ben", permalink="https://chat.example.com/p/1")
    edges = [
        _edge("own.md", said=T0, origin="chat", quotes=(chat,)),
        _edge("call.md", said=T0 + timedelta(hours=1), quotes=(_quote("Cy"),)),
    ]
    _Reads(monkeypatch, [only], edges)

    async def facts_down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("documents unavailable")

    monkeypatch.setattr(decision_history, "cited_documents", decision_trust.cited_documents)
    monkeypatch.setattr(decision_trust.discussion_reads, "item_facts", facts_down)
    with degradations.scoped() as noted:
        ((chat_source, meeting_source),) = [v.lineage for v in await _versions()]
    assert (chat_source.source_title, chat_source.address, chat_source.link) == (
        "",
        "own.md",
        "https://chat.example.com/p/1",
    )
    assert (meeting_source.source_title, meeting_source.address, meeting_source.link) == (
        "",
        "call.md",
        "",
    )
    assert any("decision_trust: item_facts_unread" in n for n in noted)
    assert not any("decision_history" in n for n in noted)


def _history_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads `memory.history` makes around the versions: two decision rows of the key,
    no Postgres barrier, the case's guard and no audit."""
    import server.memory.store as memory_repo
    from server.core import pg
    from server.memory.app import curation
    from server.memory.app.search import pg_validation

    async def list_history(*_a: Any, **_k: Any) -> list[HistoryVersion]:
        return [
            replace(_row(v), confidence=1.0, source_trace="", created_at=BORN) for v in (300, 200)
        ]

    async def admit(*_a: Any, **_k: Any) -> bool:
        return False

    async def guard(*_a: Any) -> HistoryGuard:
        return _guard()

    async def no_audit(*_a: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(memory_repo, "list_history", list_history)
    monkeypatch.setattr(curation, "history_guard", guard)
    monkeypatch.setattr(curation, "_audit_high_history", no_audit)


@pytest.mark.parametrize("period", [{}, {"since": T0}, {"until": T0}])
async def test_only_a_first_page_of_the_whole_history_lists_versions(
    monkeypatch: pytest.MonkeyPatch, period: dict[str, Any]
) -> None:
    """The versions are ordered by said time, which a period of record time does not bound:
    a page with `since` or `until` lists none. The continuation of a reply cut to its budget
    reads on below the last row it kept, or from the newest row when it kept only versions."""
    from server.memory.api.models_temporal import DecisionVersionOut, MemoryHistoryInput
    from server.memory.app import curation

    asked: list[str] = []

    async def versions(org: str, namespace: str, key: str, *_a: Any, **_k: Any) -> Any:
        asked.append(key)
        return decision_history.NO_HISTORY

    _history_reads(monkeypatch)
    monkeypatch.setattr(decision_history, "versions", versions)
    asked_for = MemoryHistoryInput(
        org="acme", namespace="team", agent=EXTRACTOR_AGENT, memory_key=KEY, **period
    )
    out = await curation.handle_memory_history(asked_for)
    assert asked == ([] if period else [KEY])

    def resumed_below(kept: int) -> int | None:
        resume = curation.history_resume({}, out, kept)
        assert resume is not None
        return curation._history_below(asked_for.model_copy(update=resume.arguments))

    assert resumed_below(1) == 300
    out.decision_versions = [DecisionVersionOut(version_id="v1")]
    assert resumed_below(1) == 301


async def _history_of(
    monkeypatch: pytest.MonkeyPatch, versions: Sequence[int], hidden: set[int], **asked: Any
) -> tuple[Any, Any]:
    """`memory.history` of the key with `versions`, newest first, of which the guards hide
    `hidden` (aged past the retention window): the answer and the input asked."""
    import server.memory.store as memory_repo
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app import curation

    stored = [replace(_row(v), confidence=1.0, source_trace="", created_at=BORN) for v in versions]

    async def list_history(*_a: Any, limit: int, below: int | None = None, **_k: Any) -> Any:
        return [r for r in stored if below is None or r.version < below][:limit]

    async def aged(*_a: Any) -> HistoryGuard:
        return replace(_guard(), aged=frozenset((MEMORY_ID, v) for v in hidden))

    async def no_versions(*_a: Any, **_k: Any) -> Any:
        return decision_history.NO_HISTORY

    _history_reads(monkeypatch)
    monkeypatch.setattr(memory_repo, "list_history", list_history)
    monkeypatch.setattr(curation, "history_guard", aged)
    monkeypatch.setattr(decision_history, "versions", no_versions)
    sent = MemoryHistoryInput(
        org="acme", namespace="team", agent=EXTRACTOR_AGENT, memory_key=KEY, **asked
    )
    return await curation.handle_memory_history(sent), sent


@pytest.mark.parametrize(
    ("hidden", "limit", "listed"),
    [
        # v2 hidden: one page of two holds v3 and v1, as it would if v2 never existed.
        ({200}, 2, [300, 100]),
        # Every version below the one listed hidden: no next page leads to an empty one.
        ({200, 100}, 1, [300]),
    ],
)
async def test_a_history_page_lists_and_ends_as_though_no_hidden_version_existed(
    monkeypatch: pytest.MonkeyPatch, hidden: set[int], limit: int, listed: list[int]
) -> None:
    """Fails when the versions a `memory.history` page lists, or whether it names a next
    page, depend on versions the guards hide: a page stops at its first read that lists
    anything, or names a next page because hidden versions follow it."""
    out, _ = await _history_of(monkeypatch, (300, 200, 100), hidden, limit=limit)
    assert ([r.version for r in out.rows], out.next_cursor) == (listed, None)


async def test_the_history_cursor_tells_nothing_of_the_version_it_continues_below(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `next_cursor` of a page can be read for the version it continues
    below, or for a hidden one, whose number and time say when a revision was written,
    or reads back for another caller, or when a cursor in the readable form is read as a
    position: each is refused `CURSOR_INVALID`."""
    import base64

    from server.auth.context import set_current_auth
    from server.core.cursors import encode_bound_cursor
    from server.core.errors import CursorInvalidError
    from server.memory.app import curation
    from tests.unit.test_memory_verify import _token

    top = 1_954_000_000_123_456_789
    versions = (top, top - 2_000, top - 4_000, top - 6_000)
    out, asked = await _history_of(monkeypatch, versions, {top - 2_000}, limit=2)
    assert [r.version for r in out.rows] == [top, top - 4_000] and out.next_cursor
    text = base64.urlsafe_b64decode(out.next_cursor + "=" * (-len(out.next_cursor) % 4))
    for version in (top - 2_000, top - 4_000):
        assert str(version).encode() not in text
        assert bound_time(version).isoformat().encode() not in text
    resumed = asked.model_copy(update={"cursor": out.next_cursor})
    assert curation._history_below(resumed) == top - 4_000
    readable = encode_bound_cursor(
        ["memory.history", *curation._history_cursor_scope(asked)[2:]],
        bound_time(top - 4_000),
        str(top - 4_000),
    )
    with pytest.raises(CursorInvalidError):
        curation._history_below(asked.model_copy(update={"cursor": readable}))
    set_current_auth(_token("bo@acme.com"))
    try:
        with pytest.raises(CursorInvalidError):
            curation._history_below(resumed)
    finally:
        set_current_auth(None)


async def test_a_failed_refusal_probe_fails_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A statement no probe checked is never served: a failed refusal probe fails the
    versions and the page, where a failed versions read leaves the rows served."""
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app import curation

    _Reads(monkeypatch, [_record("v1", "Use the stream", said=T0, at=T0, status="active")], [])

    async def probe_down(*_a: Any, **_k: Any) -> set[int]:
        raise RuntimeError("refusals unavailable")

    _history_reads(monkeypatch)
    monkeypatch.setattr(past_time, "refused_texts", probe_down)
    with pytest.raises(RuntimeError, match="refusals unavailable"):
        await _versions()
    asked_for = MemoryHistoryInput(
        org="acme", namespace="team", agent=EXTRACTOR_AGENT, memory_key=KEY
    )
    with pytest.raises(RuntimeError, match="refusals unavailable"):
        await curation.handle_memory_history(asked_for)
