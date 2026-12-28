"""An extraction's rows stored apart for the per-item reads that attribute the call
(`WorkflowState.apart`): each is linked to its evidence by the id its result names, since
a read by the call's identity does not find it, under the namespace it is stored in, a
failed link is recorded for repair under that namespace, its user and its id, and no
projection served to every reader of the target names it (a raw-turn chunk's parent, a
typed record)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.memory.api.models_bulk import (
    MemoryBulkSetOutput,
    MemorySetFromMessagesInput,
    _BulkSetResult,
)
from server.memory.app.labels import Attribution
from server.memory.app.pipeline_state import WorkflowState
from tests.unit.test_set_from_messages_fail_closed import _stub_projections

TEXT = "Spent 4.50 on snacks."


@pytest.fixture(autouse=True)
def _no_refused_intake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())


# A result row's answer for a fact kept in its person's own scope.
KEPT_FOR_P = {
    "reason": "derived_from_mirror",
    "message": "Kept in your own memories.",
    "kept_in": {"namespace": "n", "user_id": "p1"},
}


class Linked:
    """The keys `_link_written_memories_to_evidence` reads, and the links of rows stored
    apart it was handed."""

    def __init__(self) -> None:
        self.keys: list[list[str]] = []
        self.apart: list[list[tuple[str, str, str]]] = []

    async def __call__(self, _input: Any, keys: list[str], _ids: Any, **kw: Any) -> int:
        self.keys.append(list(keys))
        self.apart.append(list(kw.get("apart_links") or []))
        return 0


async def test_a_fact_stored_apart_is_linked_by_id_and_parents_no_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fact stored apart is linked to its evidence through the read by the
    call's identity, which does not find it in the target's derived shadow, or is a
    raw-turn chunk's parent, which every reader of the session reads; a result that stored
    no row (version 0) is linked to nothing. Each link names the user its row is kept for."""
    from server.memory.app.extract import handler

    parents: list[list[str]] = []

    async def write_chunks(
        _input: Any, _msgs: Any, *, parent_memory_keys: list[str], **_: Any
    ) -> None:
        parents.append(parent_memory_keys)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    linked = Linked()
    monkeypatch.setattr(handler, "write_memory_chunks", write_chunks)
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", linked)
    monkeypatch.setattr(handler, "_write_session_summary", nothing)
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )
    state = WorkflowState(
        written=[
            {"memory_key": "served", "memory_id": "m1", "version": 1},
            {"memory_key": "kept", "memory_id": "m2", "version": 1, "withheld": KEPT_FOR_P},
            {"memory_key": "labelled", "memory_id": "m3", "version": 1, "withheld": None},
            {"memory_key": "unchanged", "memory_id": "", "version": 0},
        ],
        apart=frozenset({"kept", "labelled", "unchanged"}),
    )
    await handler._project_extraction(request, [{"role": "user", "content": TEXT}], state, [])
    assert parents == [["served"]]
    assert linked.keys == [["served"]]
    assert linked.apart == [[("kept", "m2", "p1"), ("labelled", "m3", request.user_id)]]


async def test_a_fact_stored_apart_is_linked_under_the_namespace_it_is_stored_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the evidence of a fact stored apart is linked under the target: a user's
    erasure (`user_key_pairs`), its residue census and search's evidence count key a row's
    links by the namespace and key it is stored under, so the link would outlive the erased
    row and count toward another user's row of the key in the target."""
    from types import SimpleNamespace

    from server.core import label_scope
    from server.memory.app import evidence, labels
    from server.memory.app.extract import evidence as ev
    from server.memory.domain.labels import LabelSet

    class Written:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, str]]:
            return [{"memory_key": "served", "memory_id": "m1"}]

    linked: list[dict[str, Any]] = []

    async def link(**kw: Any) -> None:
        linked.append(kw)

    monkeypatch.setattr(ev, "get_client", Written)
    monkeypatch.setattr(evidence, "link_belief_sources", link)
    call = SimpleNamespace(org="o", namespace="n", agent="a", user_id="x", session_id="s1")
    n = await ev._link_written_memories_to_evidence(
        call, ["served"], ["e1"], apart_links=[("kept", "m2", "x")]
    )
    kept = LabelSet((label_scope.kept_entry("x"),), (), "person", "person")
    rows = {(kw["namespace"], key, mid) for kw in linked for key, mid in kw["memory_links"]}
    assert rows == {("n", "served", "m1"), (labels.store_namespace("n", kept), "kept", "m2")}
    assert n == 2


async def test_a_failed_link_of_a_fact_stored_apart_is_recorded_for_repair_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed link of a fact stored apart loses its evidence for good: no
    failure is recorded, one is recorded under the target, whose retry reads the call's
    keys there, or under the call's user, which a user erasure of the row's person does not
    find; when it is recorded as `memory_belief_sources`, which an older build replays over
    every row of its keys; or when that failure stops the links of the rows stored in the
    target."""
    from types import SimpleNamespace

    from server.core.naming import shadow_of
    from server.memory.app import evidence
    from server.memory.app import projection_failures as pf
    from server.memory.app.extract import evidence as ev

    class Written:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, str]]:
            return [{"memory_key": "served", "memory_id": "m1"}]

    linked: list[str] = []
    failures: list[dict[str, Any]] = []

    async def link(**kw: Any) -> None:
        if kw["namespace"] != "n":
            raise RuntimeError("insert failed")
        linked.append(kw["namespace"])

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    monkeypatch.setattr(ev, "get_client", Written)
    monkeypatch.setattr(evidence, "link_belief_sources", link)
    monkeypatch.setattr(ev, "record_input_projection_failure", record)
    call = SimpleNamespace(org="o", namespace="n", agent="a", user_id="-", session_id="s1")
    apart = [("k1", "m2", "p1"), ("k2", "m3", "-"), ("k3", "m4", "p1")]
    n = await ev._link_written_memories_to_evidence(call, ["served"], ["e1"], apart_links=apart)
    assert (n, linked) == (1, ["n"])
    recorded = {
        (f["namespace"], f["user_id"], tuple(f["memory_keys"]), tuple(f["payload"]["memory_ids"]))
        for f in failures
    }
    assert recorded == {
        (shadow_of("n"), "p1", ("k1", "k3"), ("m2", "m4")),
        (shadow_of("n"), "-", ("k2",), ("m3",)),
    }
    assert {f["projection"] for f in failures} == {pf.BELIEF_SOURCES_APART}
    assert all(f["payload"]["evidence_ids"] == ["e1"] for f in failures)


async def test_a_retry_of_rows_stored_apart_links_only_the_ids_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the repair of a failed link of rows stored apart links every live row of
    their keys in the derived shadow, or any row when the failure names no id: another
    user's row of the same key there would take this call's evidence. A
    `memory_belief_sources` failure links every live row of its keys."""
    import dataclasses

    from server.core.naming import shadow_of
    from server.memory.app import evidence
    from server.memory.app import projection_failures as pf

    class Rows:
        async def query_all(self, _sql: str, *, params: dict[str, Any]) -> list[dict[str, str]]:
            assert (params["ns"], params["keys"]) == (shadow_of("n"), ["k1"])
            return [
                {"memory_key": "k1", "memory_id": "m2"},
                {"memory_key": "k1", "memory_id": "m9"},
            ]

    linked: list[list[tuple[str, str]]] = []

    async def link(**kw: Any) -> None:
        linked.append(kw["memory_links"])

    monkeypatch.setattr(evidence, "link_belief_sources", link)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    apart = pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace=shadow_of("n"),
        agent="a",
        projection=pf.BELIEF_SOURCES_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k1"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={"evidence_ids": ["e1"], "memory_ids": ["m2"], "user_id": "p1"},
    )
    no_ids = dataclasses.replace(apart, payload={"evidence_ids": ["e1"], "user_id": "p1"})
    by_keys = dataclasses.replace(no_ids, projection="memory_belief_sources")
    retried = [await pf._retry(f, ch=Rows()) for f in (apart, no_ids, by_keys)]
    assert [r.resolved for r in retried] == [True, False, True]
    assert linked == [[("k1", "m2")], [("k1", "m2"), ("k1", "m9")]]


@pytest.mark.parametrize("apart", [False, True])
async def test_a_record_stored_apart_gets_no_typed_record(
    monkeypatch: pytest.MonkeyPatch, apart: bool
) -> None:
    """`memory_records` is keyed by namespace alone, so it would serve a typed record kept
    in its person's own scope to every reader; the call says it skipped the projection."""
    import server.memory.app.extract.handler as mx
    from server.core.label_scope import kept_entry
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractedRecord
    from server.memory.domain.labels import LabelSet
    from server.observability import degradations

    degradations.begin()
    _stub_projections(monkeypatch)
    linked = Linked()
    projected: list[dict[str, Any]] = []
    sent: list[Any] = []

    async def attribute(_ctx: Any) -> Attribution:
        return Attribution(LabelSet((kept_entry("p1"),), (), "person", "person"), "p1")

    async def typed(*_a: Any, **_k: Any) -> tuple[ExtractedRecord, LLMResult]:
        return (
            ExtractedRecord(record={"amount": 4.5}),
            LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
        )

    async def extracted(
        bulk: Any, *, attributed: bool
    ) -> tuple[MemoryBulkSetOutput, frozenset[str]]:
        assert attributed
        sent.append(bulk)
        row = _BulkSetResult(memory_key="rec1", version=2, memory_id="m1", withheld=KEPT_FOR_P)
        return MemoryBulkSetOutput(written=[row]), frozenset({"rec1"} if apart else ())

    async def inline(_input: Any, record: dict[str, Any], *_a: Any, **_k: Any) -> bool:
        projected.append(record)
        return True

    monkeypatch.setattr(mx.labels, "attribution_of", attribute)
    monkeypatch.setattr(mx, "write_extracted", extracted)
    monkeypatch.setattr(mx, "_write_inline_record_projection", inline)
    monkeypatch.setattr(mx, "_link_written_memories_to_evidence", linked)
    monkeypatch.setattr("server.memory.app.extract.extract_typed_record_iterative", typed)
    out = await mx.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="o",
            namespace="n",
            agent="a",
            messages=[{"role": "user", "content": TEXT}],
            memory_key="rec1",
            record_schema={"amount": "number"},
            per_item_outcome="kept",
        )
    )
    assert [b.per_item_outcome for b in sent] == ["kept"]
    assert [r.memory_key for r in out.written] == ["rec1"]
    if apart:
        assert projected == [] and linked.keys == [[]]
        assert linked.apart == [[("rec1", "m1", "p1")]]
        assert any("projection_skipped" in d for d in out.degraded)
    else:
        assert projected == [{"amount": 4.5}] and linked.keys == [["rec1"]]
        assert linked.apart == [[]] and out.degraded == []
