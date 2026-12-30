"""A digest is served only when every byte can be reconstructed from live facts."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.memory import store
from server.memory.app.retrieval.summaries import fetch_session_summaries
from server.memory.app.search.assemble import _summary_hit_to_wire
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.pack_rule import PackRule
from server.memory.store.summary_sources import current_summary_sources
from tests.unit.test_memory_verify import _row

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")


def digest(source: Any, **overrides: Any) -> dict[str, Any]:
    return {
        "agent": source.agent,
        "user_id": source.user_id,
        "session_id": source.session_id,
        "derived_from": [source.memory_key],
        "key_facts": [source.value],
        "summary_text": source.value,
        "version": 200,
        "distance": 0.1,
        **overrides,
    }


@pytest.fixture
def sources(monkeypatch: Any) -> dict[str, Any]:
    values = {"source": _row(value="current fact", memory_key="source")}

    async def read(keys, **kwargs):
        from server.memory.store.rows import identity_key

        assert kwargs["sequential"]
        return {identity_key(r): r for r in values.values() if identity_key(r) in keys}

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)
    return values


@pytest.mark.parametrize("lineage", [None, []])
async def test_a_summary_without_source_lineage_is_not_retrievable(lineage: Any) -> None:
    row = {"summary_text": "unknown fact", "key_facts": ["unknown fact"]}
    if lineage is not None:
        row["derived_from"] = lineage
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == []


@pytest.mark.parametrize(
    "change",
    [
        {"status": "rejected"},
        {"status": "proposed"},
        {"status": "duplicate"},
        {"status": "superseded"},
        {"sensitivity": "high"},
        {"value": "replacement fact"},
        {"value_truncated": True},
        {"requires_review": True},
        {"user_id": "another-user"},
        {"session_id": "another-session"},
        {"agent": "another-agent"},
    ],
)
async def test_changed_or_unserved_sources_withhold_the_digest(sources: Any, change: Any) -> None:
    row = digest(sources["source"])
    sources["source"] = sources["source"].model_copy(update=change)
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == []


@pytest.mark.parametrize("field", ["expires_at", "valid_to", "tombstoned_at"])
async def test_retired_sources_withhold_the_digest(sources: Any, field: str) -> None:
    row = digest(sources["source"])
    sources["source"] = sources["source"].model_copy(
        update={field: naive_utc_now() - timedelta(seconds=1)}
    )
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == []


async def test_a_touch_does_not_invalidate_verifiable_unchanged_text(sources: Any) -> None:
    row = digest(sources["source"])
    sources["source"] = sources["source"].model_copy(update={"version": 999, "pinned": True})
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == [row]


@pytest.mark.parametrize(
    "tags", [["decision:proposed"], ["repo:fedcba3210"], ["scope:session"]], ids=str
)
async def test_a_pack_is_served_no_digest_of_a_memory_it_leaves_out(
    sources: Any, tags: list[str]
) -> None:
    """Fails when a digest, which repeats its memories word for word, brings a pack one that
    nobody decided, or that is kept for another repository or session. A search is served
    the digest."""
    rule = PackRule(ServeLine(lineage="s-abc"), ("repo:0123abcdef",))
    source = sources["source"]
    other = sources["other"] = _row(value="another fact", memory_key="other")
    row = digest(
        source,
        derived_from=["source", "other"],
        key_facts=[source.value, other.value],
        summary_text=f"{source.value}\n{other.value}",
    )
    where = {"org": "o", "namespace": "ns", "scope": None}
    assert await current_summary_sources(None, [row], **where, rule=rule) == [row]
    sources["other"] = other.model_copy(update={"tags": tags})
    assert await current_summary_sources(None, [row], **where, rule=rule) == []
    assert await current_summary_sources(None, [row], **where) == [row]


async def test_a_pack_reads_past_the_digests_it_leaves_out(sources: Any) -> None:
    """Fails when the digests a pack leaves out fill the shortlist, so that it is served none
    though one it would serve ranks right below them. A search reads the shorter list."""
    source = sources["source"]
    idea = _row(value="an idea", memory_key="idea").model_copy(
        update={"tags": ["decision:proposed"]}
    )
    sources["idea"] = idea
    ideas = [digest(idea, session_id=f"s{i}", distance=0.1 + i / 1000) for i in range(20)]
    sources.update(
        {d["session_id"]: idea.model_copy(update={"session_id": d["session_id"]}) for d in ideas}
    )
    rows = [*ideas, digest(source, distance=0.5)]

    class Shortlist:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return rows[: params["lim"]]

    async def keys(rule: PackRule | None) -> list[str]:
        where = {"org": "o", "namespace": "ns", "agent": "*", "user_id": source.user_id}
        found = await fetch_session_summaries(
            Shortlist(),
            **where,
            query_vec=[0.1],
            embedding_model="m",
            rule=rule,
            session_id=None,
            session_ids=[],
        )
        return [hit.content_excerpt for hit in found]

    assert await keys(PackRule(ServeLine())) == ["current fact"]
    assert await keys(None) == ["an idea"] * 5


async def test_no_digest_of_a_memory_the_requests_label_scope_leaves_out_is_served(
    sources: Any, monkeypatch: Any
) -> None:
    """Fails when a digest, which repeats its memories word for word, is served beside a
    memory the request's label scope leaves out (one carrying a removal the caller does not
    hold), by the check or by the search's session leg."""
    lapsed = "ops#1:public"
    label = label_scope.LabelScope(targets=("ns",), unheld={"ns": (lapsed,)})
    row = digest(sources["source"])
    where = {"org": "o", "namespace": "ns"}

    async def scope_of(org: str, targets: Any) -> label_scope.LabelScope:
        assert (org, list(targets)) == ("o", ["ns"])
        return label

    class Shortlist:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [dict(row)]

    async def searched() -> list[str]:
        found = await fetch_session_summaries(
            Shortlist(),
            **where,
            agent="*",
            user_id="-",
            query_vec=[0.1],
            embedding_model="m",
            session_id=None,
            session_ids=[],
        )
        return [hit.content_excerpt for hit in found]

    monkeypatch.setattr(label_scope, "scope", scope_of)
    assert await current_summary_sources(None, [row], **where, scope=label) == [row]
    assert await searched() == ["current fact"]
    sources["source"] = sources["source"].model_copy(update={"reach_removed": [lapsed]})
    assert await current_summary_sources(None, [row], **where, scope=label) == []
    assert await searched() == []


async def test_a_search_reads_past_the_digests_its_label_scope_leaves_out(
    sources: Any, monkeypatch: Any
) -> None:
    """Fails when the digests the request's label scope leaves out fill the session leg's
    shortlist, so that it is served none though a readable one ranks right below them."""
    lapsed = "ops#1:public"
    note = _row(value="a withheld fact", memory_key="note").model_copy(
        update={"reach_removed": [lapsed]}
    )
    notes = [digest(note, session_id=f"s{i}", distance=0.1 + i / 1000) for i in range(20)]
    sources.update(
        {d["session_id"]: note.model_copy(update={"session_id": d["session_id"]}) for d in notes}
    )
    rows = [*notes, digest(sources["source"], distance=0.5)]

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(targets), unheld={"ns": (lapsed,)})

    class Shortlist:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return rows[: params["lim"]]

    monkeypatch.setattr(label_scope, "scope", scope_of)
    found = await fetch_session_summaries(
        Shortlist(),
        org="o",
        namespace="ns",
        agent="*",
        user_id="-",
        query_vec=[0.1],
        embedding_model="m",
        session_id=None,
        session_ids=[],
    )
    assert [hit.content_excerpt for hit in found] == ["current fact"]


async def test_a_missing_source_and_a_forged_sentence_do_not_hide_a_valid_neighbour(
    sources: Any,
) -> None:
    valid = digest(sources["source"])
    missing = digest(sources["source"], derived_from=["missing"])
    forged = digest(sources["source"], summary_text="current fact\nretired fact")
    assert await current_summary_sources(
        None, [missing, forged, valid], org="o", namespace="ns", scope=None
    ) == [valid]


async def test_a_current_model_digest_does_not_qualify_a_stale_model_row(sources):
    from server.memory.app.period_digest import PeriodDigestConfig, _plan_identity

    source = sources["source"] = sources["source"].model_copy(update={"session_id": "session"})
    scope = {c: getattr(source, c) for c in ("org", "namespace")}
    stale = digest(
        source,
        **scope,
        embedding_model="old",
        summary_text="retired fact",
        key_facts=["retired fact"],
    )
    current = digest(source, **scope, embedding_model="current")
    ch = SimpleNamespace(query_all=AsyncMock(return_value=[]))
    identity = {c: getattr(source, c) for c in ("org", "namespace", "agent", "user_id")}
    assert await _plan_identity(
        ch, [stale, current], identity, PeriodDigestConfig(sessions_per_period=2)
    ) == ([], 0)


async def test_source_state_failure_withholds_the_summary(monkeypatch: Any) -> None:
    source = _row(value="current fact", memory_key="source")

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("source state unavailable")

    class CH:
        async def query_all(self, *args: Any, **kwargs: Any) -> Any:
            return [digest(source)]

    monkeypatch.setattr(
        "server.memory.store.summary_sources.memory_rows_by_identity_keys", unavailable
    )
    assert (
        await fetch_session_summaries(
            CH(),
            org="o",
            namespace="ns",
            agent=source.agent,
            user_id="-",
            query_vec=[1.0, 0.0],
            embedding_model="test-model",
            session_id=None,
            session_ids=[],
        )
        == []
    )


async def test_postgres_authority_overrides_a_stale_clickhouse_source(monkeypatch: Any) -> None:
    from server.memory.store import pg_memory
    from server.settings import settings

    source = _row(value="current fact", memory_key="source")
    rejected = store.build_memory_version_row(source, status="rejected", version=201)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(
        pg_memory, "heads_by_keys", AsyncMock(return_value={store.identity_key(source): rejected})
    )
    ch = SimpleNamespace(query_all=AsyncMock(side_effect=AssertionError("must read the authority")))
    assert (
        await current_summary_sources(ch, [digest(source)], org="o", namespace="ns", scope=None)
        == []
    )
    ch.query_all.assert_not_awaited()


@pytest.mark.parametrize("fact", ["文" * 600, "x" * 3000, "🌱" * 600])
async def test_encoded_source_size_does_not_drop_a_complete_fact(monkeypatch, fact):
    from server.memory.store.rows import identity_key

    source = _row(value=fact, memory_key="source")

    async def read(keys, **kwargs):
        assert kwargs["max_value_chars"] >= len(json.dumps(fact))
        return {identity_key(source): source}

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)
    row = digest(source)
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == [row]


@pytest.mark.parametrize("count", [6, 50])
@pytest.mark.parametrize("retired_last", [False, True])
async def test_many_sources_are_qualified_in_one_exact_key_read(monkeypatch, count, retired_last):
    from server.memory.store.rows import identity_key

    sources = [_row(value="文" * 400, memory_key=f"source-{n}") for n in range(count)]
    calls = []

    async def read(keys, **kwargs):
        calls.append(keys)
        return {identity_key(source): source for source in sources}

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)
    facts = [source.value for source in sources]
    row = digest(
        sources[0],
        derived_from=[source.memory_key for source in sources],
        key_facts=facts,
        summary_text="\n".join(facts),
    )
    if retired_last:
        sources[-1] = sources[-1].model_copy(update={"status": "superseded"})
    expected = [] if retired_last else [row]
    assert (
        await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == expected
    )
    assert len(calls) == 1 and len(calls[0]) == count


@pytest.mark.parametrize(
    ("other", "served"),
    [("asserted", ""), ("extracted", ""), ("external", "external"), ("imported", "imported")],
)
async def test_a_digest_hit_names_the_copied_class_of_its_strictest_source(
    sources: Any, other: str, served: str
) -> None:
    """A digest repeats its memories word for word, so its hit names the copied class of the
    strictest memory its text was checked against, `""` when Loom wrote every one."""
    source = sources["source"] = sources["source"].model_copy(update={"source_class": "asserted"})
    second = sources["other"] = _row(value="another fact", memory_key="other").model_copy(
        update={"source_class": other}
    )
    row = digest(
        source,
        derived_from=["source", "other"],
        key_facts=[source.value, second.value],
        summary_text=f"{source.value}\n{second.value}",
    )

    class Shortlist:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [row]

    where = {"org": "o", "namespace": "ns", "agent": "*", "user_id": source.user_id}
    (hit,) = await fetch_session_summaries(
        Shortlist(),
        **where,
        query_vec=[0.1],
        embedding_model="m",
        session_id=None,
        session_ids=[],
    )
    assert (hit.memory_key, hit.source_class) == (f"summary:{source.session_id}", served)
    assert _summary_hit_to_wire("ns", hit).source_class == served


def _attested(row: Any) -> Any:
    return row.model_copy(update={"verified_by": "user:ana", "verified_sha256": row.content_sha256})


@pytest.mark.parametrize(
    ("other", "attested", "served", "held"),
    [
        ("external", (), "external", True),
        ("external", ("source",), "external", True),
        ("external", ("source", "other"), "external", False),
        # a mixed session: the attested external memory beside an unattested one of Loom's
        ("asserted", ("source",), "external", False),
        ("asserted", (), "external", True),
        # an external memory beside an imported one names `imported`, and is still held
        # while the external one is unattested
        ("imported", (), "imported", True),
        ("imported", ("other",), "imported", True),
        ("imported", ("source",), "imported", False),
    ],
)
async def test_a_digest_of_external_memories_speaks_to_memory_ask_when_every_one_is_attested(
    sources: Any, other: str, attested: tuple[str, ...], served: str, held: bool
) -> None:
    """A digest hit is held when an `external` memory its text repeats does not attest its
    content, so memory.ask's probation holds a digest of an unattested external memory out
    of its pool as it holds the memory, whatever class the digest names, and keeps one
    whose external memories all attest, whatever the attestation of the memories of other
    classes beside them."""
    from server.core.hashing import sha256_value
    from server.memory.domain.probation import is_probationary

    for key, value, cls in (
        ("source", "current fact", "external"),
        ("other", "another fact", other),
    ):
        row = _row(value=value, memory_key=key).model_copy(
            update={"source_class": cls, "content_sha256": sha256_value(value)}
        )
        sources[key] = _attested(row) if key in attested else row
    row = digest(
        sources["source"],
        derived_from=["source", "other"],
        key_facts=["current fact", "another fact"],
        summary_text="current fact\nanother fact",
    )

    class Shortlist:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [row]

    where = {"org": "o", "namespace": "ns", "agent": "*", "user_id": sources["source"].user_id}
    (hit,) = await fetch_session_summaries(
        Shortlist(),
        **where,
        query_vec=[0.1],
        embedding_model="m",
        session_id=None,
        session_ids=[],
    )
    wire = _summary_hit_to_wire("ns", hit)
    assert (wire.source_class, wire.verified) == (served, False)
    assert wire._repeats_unattested_external is held and is_probationary(wire) is held


def test_an_entity_summary_hit_keeps_its_class_on_the_wire() -> None:
    from server.memory.domain.search_types import SearchHit

    hit = SearchHit(
        memory_key="entity_summary:acme",
        memory_type="semantic",
        content_excerpt="t",
        distance=0.1,
        rank_score=0.9,
        source="entity_summary",
        source_class="imported",
    )
    wire = _summary_hit_to_wire("ns", hit)
    assert (wire.source, wire.source_class, wire._repeats_unattested_external) == (
        "entity_summary",
        "imported",
        None,
    )


async def test_a_digest_with_a_source_the_readers_scope_hides_is_withheld_whole(
    sources: Any,
) -> None:
    """A source carrying a removal the reader does not hold (its rule lapsed) withholds the
    digest; a reader who holds it is served the digest."""
    from server.core.label_scope import LabelScope

    entry = "r#5:public"
    sources["source"] = sources["source"].model_copy(update={"reach_removed": [entry]})
    row = digest(sources["source"])
    outsider = LabelScope(targets=("ns",), unheld={"ns": (entry,)})
    holder = LabelScope(targets=("ns",))
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=outsider) == []
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=holder) == [
        row
    ]


async def test_a_digest_with_a_source_that_carries_removals_feeds_no_derivation(
    sources: Any,
) -> None:
    """A worker's check (no reader scope) withholds a digest whose source carries a
    removal: what the worker derives from it would not carry the removal."""
    row = digest(sources["source"])
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == [row]
    sources["source"] = sources["source"].model_copy(update={"reach_removed": ["r#5:public"]})
    assert await current_summary_sources(None, [row], org="o", namespace="ns", scope=None) == []
