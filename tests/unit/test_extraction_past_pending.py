"""`memory.set_from_messages` past a bulk write that is committed but not yet published
(503 `PUBLICATION_PENDING`, under Postgres alone): the caller is told not to repeat the
call, so its evidence links, raw-turn chunks, session summary and typed record are written
before the refusal is answered, each failure recorded as after a published write."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.core.pg_lease import PublicationPending
from server.memory.api.models_bulk import (
    MemoryBulkSetOutput,
    MemorySetFromMessagesInput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import bulk_labels, bulk_set, projection_failures, set_commit, write
from server.memory.app.extract import handler
from server.memory.app.memory_import import handle_memory_import
from server.memory.domain.import_keys import import_key
from server.observability import metrics
from tests.unit.test_bulk_entry_labels import (  # noqa: F401 — fixtures
    _input,
    calls,
    computed,
    item_read,
)
from tests.unit.test_bulk_set_locks import _input as _locks_input
from tests.unit.test_bulk_set_locks import _StubCH, wire  # noqa: F401 — a fixture
from tests.unit.test_memory_import import _input as _import
from tests.unit.test_memory_import import _StoreCH, harness  # noqa: F401 — a fixture

STORED = [
    _BulkSetResult(memory_key="home", memory_id="m1", version=3),
    _BulkSetResult(memory_key="unchanged", memory_id="", version=0),
]


@pytest.fixture(autouse=True)
def _no_refused_intake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())


def _pending(answer: Any) -> PublicationPending:
    refusal = PublicationPending()
    refusal.answer = answer
    return refusal


class _Steps:
    """What ran after the bulk write, and the failures recorded."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.links: list[tuple[list[str], list[tuple[str, str]]]] = []
        self.parents: list[str] = []
        self.failures: list[str] = []
        self.payloads: list[dict[str, Any]] = []
        self.raises = ""

    def step(self, name: str) -> Any:
        async def run(*_a: Any, **kw: Any) -> bool:
            self.ran.append(name)
            self.parents += kw.get("parent_memory_keys") or []
            if self.raises == name:
                raise RuntimeError(f"{name} failed")
            return True

        return run

    async def link(self, _input: Any, keys: list[str], _ids: Any, **kw: Any) -> int:
        self.links.append((list(keys), list(kw.get("known_links") or [])))
        await self.step("links")()
        return 1

    async def failure(self, _input: Any, *, projection: str, payload: Any, **_: Any) -> None:
        self.failures.append(projection)
        self.payloads.append(payload)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> _Steps:
    from server.identity.app import namespace_ontology
    from server.memory.app import pipeline

    s = _Steps()

    async def run_pipeline(_steps: Any, state: Any) -> Any:
        entries = [_BulkSetEntry(memory_key=r.memory_key, value="Lisbon") for r in STORED]
        await pipeline._write_entries(state, entries)
        return state

    async def kept(_ch: Any, _scope: Any, entries: Any) -> tuple[Any, list[Any]]:
        return entries, []

    monkeypatch.setattr(handler, "get_client", SimpleNamespace)
    monkeypatch.setattr("server.core.ch.get_client", SimpleNamespace)
    monkeypatch.setattr(pipeline, "run_pipeline", run_pipeline)
    monkeypatch.setattr(pipeline, "drop_deleted_values", kept)
    monkeypatch.setattr(bulk_labels, "_key_versions", AsyncMock(return_value={}))
    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "_write_source_evidence", AsyncMock(return_value=["ev-1"]))
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", s.link)
    monkeypatch.setattr(handler, "write_memory_chunks", s.step("chunks"))
    monkeypatch.setattr(handler, "_write_session_summary", s.step("summary"))
    monkeypatch.setattr(handler, "_write_inline_record_projection", s.step("record"))
    monkeypatch.setattr(handler, "record_input_projection_failure", s.failure)
    return s


def _batch(monkeypatch: pytest.MonkeyPatch, *, raises: PublicationPending | None) -> None:
    answer = AsyncMock(side_effect=raises, return_value=MemoryBulkSetOutput(written=STORED))
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", answer)


def _request(**fields: Any) -> MemorySetFromMessagesInput:
    turns = [{"role": "user", "content": "I moved to Lisbon in 2021."}]
    return MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=turns, **fields
    )


async def test_a_committed_batch_runs_the_later_steps_then_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    refusal = _pending(MemoryBulkSetOutput(written=STORED))
    _batch(monkeypatch, raises=refusal)
    with pytest.raises(PublicationPending) as told:
        await handler.handle_memory_set_from_messages(_request())
    assert told.value is refusal
    assert sorted(steps.ran) == ["chunks", "links", "summary"] and steps.failures == []
    # ClickHouse does not hold the new row yet, so it is linked by the id it was stored
    # under; the unchanged one, which it holds, is read there.
    assert steps.links == [(["unchanged"], [("home", "m1")])]
    assert steps.parents == ["home", "unchanged"]


async def test_a_published_batch_reads_the_rows_it_links(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    _batch(monkeypatch, raises=None)
    out = await handler.handle_memory_set_from_messages(_request())
    assert [r.memory_key for r in out.written] == ["home", "unchanged"]
    assert steps.links == [(["home", "unchanged"], [])]


@pytest.mark.parametrize(
    ("step", "projection"),
    [
        ("links", "memory_belief_sources"),
        ("chunks", "memory_chunks"),
        ("summary", "session_summaries"),
    ],
)
@pytest.mark.parametrize("published", [True, False])
async def test_a_step_that_fails_is_recorded_whether_the_batch_was_published(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps, step: str, projection: str, published: bool
) -> None:
    steps.raises = step
    refusal = None if published else _pending(MemoryBulkSetOutput(written=STORED))
    _batch(monkeypatch, raises=refusal)
    if published:
        await handler.handle_memory_set_from_messages(_request())
    else:
        with pytest.raises(PublicationPending):
            await handler.handle_memory_set_from_messages(_request())
    assert sorted(steps.ran) == ["chunks", "links", "summary"]
    assert steps.failures == [projection]
    if step == "links":  # the retry waits for the row ClickHouse does not hold yet
        assert steps.payloads[0].get("memory_ids") == (None if published else ["m1"])


async def test_a_record_batch_links_and_projects_its_record_then_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractedRecord

    async def typed(*_a: Any, **_k: Any) -> tuple[ExtractedRecord, LLMResult]:
        answer = LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m")
        return ExtractedRecord(record={"city": "Lisbon"}), answer

    async def kept(_ch: Any, _scope: Any, entries: Any) -> tuple[Any, list[Any]]:
        return entries, []

    monkeypatch.setattr("server.memory.app.extract.extract_typed_record_iterative", typed)
    monkeypatch.setattr("server.memory.app.pipeline.drop_deleted_values", kept)
    refusal = _pending(MemoryBulkSetOutput(written=STORED[:1]))
    _batch(monkeypatch, raises=refusal)
    with pytest.raises(PublicationPending) as told:
        await handler.handle_memory_set_from_messages(
            _request(memory_key="home", record_schema={"city": "string"})
        )
    assert told.value is refusal
    assert steps.ran == ["links", "record"] and steps.links == [([], [("home", "m1")])]


async def test_a_refusal_with_no_answer_runs_no_later_step(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    """A follow-up of the batch failed after its commit: what it stored is not known, and
    the same failure of a published batch runs no later step either."""
    _batch(monkeypatch, raises=PublicationPending())
    with pytest.raises(PublicationPending):
        await handler.handle_memory_set_from_messages(_request())
    assert steps.ran == []


def _rows(*keys: str) -> MemoryBulkSetOutput:
    return MemoryBulkSetOutput(written=[_BulkSetResult(memory_key=k, version=1) for k in keys])


def _alone(version: int = 2, **fields: Any) -> Any:
    """What memory.set would have answered for a row stored alone."""
    return MemorySetOutput(
        memory_id="m-alone", version=version, memory_type="semantic", status="active", **fields
    )


def _unfinished(*keys: str) -> Any:
    """The batch path when a follow-up fails after a commit not yet published: the refusal
    knows no result, and the batch's input carries what makes its answer."""

    async def batch(input: Any, **_: Any) -> Any:
        input._answer[:] = [lambda: _rows(*keys)]
        raise PublicationPending

    return batch


PLAIN = {"memory_key": "plain", "value": "one"}
LABELLED = {"memory_key": "labelled", "value": "two", "labels": ["r1"]}
LATER = {"memory_key": "labelled", "value": "three", "labels": ["r1"]}


@pytest.mark.parametrize("batch_pending", [True, False])
@pytest.mark.parametrize("alone_pending", [True, False])
async def test_a_labelled_call_writes_every_entry_past_one_not_yet_published(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
    batch_pending: bool,
    alone_pending: bool,
) -> None:
    batch = AsyncMock(
        side_effect=_pending(_rows("plain")) if batch_pending else None, return_value=_rows("plain")
    )
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    if alone_pending:
        calls.raises["labelled"] = _pending(_alone())
    wrote = await bulk_labels.write_labelled(_input(PLAIN, LABELLED, LATER), op="memory.bulk_set")
    assert [b.value for b in calls.alone] == ["two", "three"]
    keys = [(r.memory_key, r.version) for r in wrote.out.written]
    assert keys == [("plain", 1), ("labelled", 2), ("labelled", 2)]
    assert (wrote.unpublished is not None) == (batch_pending or alone_pending)


@pytest.mark.parametrize("answer", [None, _rows("plain")])
async def test_an_entry_that_was_never_stored_is_not_answered_as_committed(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
    answer: Any,
) -> None:
    """The refusal forbids a retry, which is what stores the entry: its own error is raised."""
    batch = _unfinished("plain") if answer is None else AsyncMock(side_effect=_pending(answer))
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    calls.raises["labelled"] = RuntimeError("down")
    with pytest.raises(RuntimeError, match="down"):
        await bulk_labels.write_labelled(_input(PLAIN, LABELLED), op="memory.bulk_set")


@pytest.mark.parametrize("lost", ["batch", "alone"])
async def test_a_refusal_that_does_not_know_its_result_stops_no_entry(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
    lost: str,
) -> None:
    batch = _unfinished("plain") if lost == "batch" else AsyncMock(return_value=_rows("plain"))
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    if lost == "alone":
        calls.raises["labelled"] = PublicationPending()
    wrote = await bulk_labels.write_labelled(_input(PLAIN, LABELLED, LATER), op="memory.bulk_set")
    assert wrote.unpublished is not None and wrote.unpublished.answer is None
    assert not any(r.conflict_verdict for r in wrote.out.written)
    with pytest.raises(PublicationPending):  # an extraction's and an import's later steps
        bulk_labels.raise_unknown(wrote.unpublished)
    assert [b.value for b in calls.alone] == ["two", "three"]


async def test_the_op_answers_the_refusal(monkeypatch: pytest.MonkeyPatch, calls: Any) -> None:  # noqa: F811
    refusal = _pending(_rows("plain"))
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", AsyncMock(side_effect=refusal))
    with pytest.raises(PublicationPending) as told:
        await bulk_labels.handle_memory_bulk_set_op(_input(PLAIN, LABELLED))
    assert told.value is refusal and [b.value for b in calls.alone] == ["two"]


async def test_an_extractions_facts_written_alone_are_named_past_a_pending_one(
    item_read: Any,  # noqa: F811
) -> None:
    """A fact the call's items attribute is written alone and stored apart: its row is linked
    by the id its result names, so the result is kept."""
    item_read.raises["one"] = _pending(_alone())
    out, apart, unpublished = await bulk_labels.write_extracted(
        _input({"memory_key": "one", "value": "one"}, {"memory_key": "two", "value": "two"}),
        attributed=True,
    )
    assert unpublished is item_read.raises["one"] and apart == {"one", "two"}
    assert [(r.memory_key, r.memory_id) for r in out.written] == [("one", "m-alone"), ("two", "m1")]


async def test_a_single_write_not_yet_published_carries_its_whole_answer(
    monkeypatch: pytest.MonkeyPatch,
    harness: Any,  # noqa: F811
) -> None:
    """The answer a bulk write reads for an entry it wrote alone has what memory.set adds
    once the row is stored: the row itself and what its chunk step did. The write counts
    once, as the stored one it is, and not as an `error` too."""
    harness(_StoreCH())
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))

    async def unpublished(*_: Any) -> None:
        raise PublicationPending

    monkeypatch.setattr(set_commit, "_insert_row_and_vector", unpublished)
    body = MemorySetInput(
        org="o", namespace="n", agent="a", memory_key="k", value="Lisbon", wait_for_verdict=True
    )
    with pytest.raises(PublicationPending) as told:
        await write.handle_memory_set(body)
    answer = told.value.answer
    assert answer._row["memory_key"] == "k" and answer.memory_id == answer._row["memory_id"]
    assert told.value.to_detail() == PublicationPending().to_detail()
    assert counted == ["created"]


async def test_an_import_links_its_categories_then_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
    harness: Any,  # noqa: F811
) -> None:
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch)
    real = bulk_set.handle_memory_bulk_set

    async def batch(input: Any, **options: Any) -> Any:
        raise _pending(await real(input, **options))

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    with pytest.raises(PublicationPending):
        await handle_memory_import(_import({"value": "Dog is Biscuit.", "category": "pets"}))
    links = ch.rows_for("loom.memory_categories")
    assert [(r["memory_key"], r["category_id"]) for r in links] == [
        (import_key("Dog is Biscuit."), "cat-1")
    ]


@pytest.mark.parametrize(
    ("published", "live", "resolved", "links"),
    [
        (["m1"], ["m1", "m2"], False, ["m1"]),  # m2 is committed, not yet published
        (["m1", "m2"], ["m1", "m2"], True, ["m1", "m2"]),
        (["m1"], ["m1"], True, ["m1"]),  # m2 was deleted since: it never comes
        ([], [], True, []),
        ([], ["m2"], False, []),
    ],
)
async def test_a_failed_link_is_tried_again_until_every_live_row_is_published(
    monkeypatch: pytest.MonkeyPatch,
    published: list[str],
    live: list[str],
    resolved: bool,
    links: list[str],
) -> None:
    """Fails when the repair ends while a live row is still to come, which then has no
    link, or never ends for one that was deleted."""
    linked: list[tuple[str, str]] = []

    async def link(*, memory_links: Any, **_: Any) -> None:
        linked.extend(memory_links)

    async def heads(_org: str, namespace: str, ids: list[str], **_: Any) -> dict[str, Any]:
        assert namespace == "n"
        return {
            i: SimpleNamespace(agent="a", memory_key=f"k-{i}", user_id="-", session_id="s1")
            for i in ids
            if i in live
        }

    monkeypatch.setattr("server.memory.app.evidence.link_belief_sources", link)
    monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", heads)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    failure = projection_failures.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace="n",
        agent="a",
        projection="memory_belief_sources",
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k-m1", "k-m2"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={"evidence_ids": ["ev-1"], "session_id": "s1", "memory_ids": ["m1", "m2"]},
    )
    rows = [{"memory_key": f"k-{m}", "memory_id": m, "session_id": "s1"} for m in published]
    ch = SimpleNamespace(query_all=AsyncMock(return_value=rows))
    ended = await projection_failures._retry(failure, ch=ch)
    assert (ended.resolved, ended.abandoned) == (resolved, False)
    assert linked == [(f"k-{m}", m) for m in links]


@pytest.mark.parametrize(
    ("heads", "outcome", "links"),
    [
        ({"m1": (3, 0), "m2": (3, 0)}, (True, False, "", ""), ["m1", "m2"]),
        ({"m1": (3, 0), "m2": (4, 0)}, (True, False, "", ""), ["m1", "m2"]),
        ({"m1": (3, 0), "m2": (4, 5)}, (True, False, "", ""), ["m1"]),
        ({"m1": (3, 0)}, (True, False, "", ""), ["m1"]),
        ({}, (False, True, "version_changed", ""), []),
        (None, (False, False, "", "ConnectionError"), []),
    ],
    ids=["stored", "revised_under_its_label", "revised_under_another", "deleted", "none", "fails"],
)
async def test_a_failed_link_of_rows_stored_apart_links_each_while_its_head_stands(
    monkeypatch: pytest.MonkeyPatch,
    heads: dict[str, tuple[int, int]] | None,
    outcome: tuple[Any, ...],
    links: list[str],
) -> None:
    """The repair of rows a capture stored apart in the derived shadow, past a write
    committed but not yet published. Fails when it waits for a row to be published, links
    a row whose head (version, label set) no longer stands for the version its capture
    stored (version 3 under no label set: a later version under the same label set stands),
    leaves one unlinked that stands, keeps the failure active once none stands, or is done
    when the read of the heads fails. The heads are read by id from the authority, which
    holds a committed row whether or not ClickHouse shows it, and a link names the row's
    key and id, so the row takes it once published. A row that no longer stands has the
    failure's links retired under its key; with none left standing the failure is given up
    (`version_changed`)."""
    linked: list[tuple[str, str]] = []
    retired: list[tuple[str, str]] = []
    rechecked: list[dict[str, Any]] = []

    async def link(*, memory_links: Any, **_: Any) -> None:
        linked.extend(memory_links)

    async def read(_org: str, namespace: str, ids: list[str], **_: Any) -> dict[str, Any]:
        assert namespace == "n~derived"
        if heads is None:
            raise ConnectionError("the authority is unreachable")
        return {
            i: SimpleNamespace(
                memory_key=f"k-{i}",
                version=heads[i][0],
                label_set_id=heads[i][1],
                reach_removed=[],
                agent="a",
                user_id="-",
                session_id="-",
            )
            for i in ids
            if i in heads
        }

    async def retire(_org: str, _shadow: str, key: str, memory_id: str, **_: Any) -> None:
        retired.append((key, memory_id))

    async def recheck(_org: str, _shadow: str, at: Any, *_a: Any, **_k: Any) -> None:
        rechecked.append(dict(at))

    monkeypatch.setattr("server.memory.app.evidence.link_belief_sources", link)
    monkeypatch.setattr("server.memory.app.evidence.unlink_moved", recheck)
    monkeypatch.setattr("server.memory.store.apart_turns.retire_links", retire)
    monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", read)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    stored = {"version": 3, "label_set_id": 0, "reach_removed": []}
    failure = projection_failures.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace="n~derived",
        agent="a",
        projection=projection_failures.BELIEF_SOURCES_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k-m1", "k-m2"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={
            "evidence_ids": ["ev-1"],
            "memory_ids": ["m1", "m2"],
            "versions": {"m1": stored, "m2": stored},
        },
    )
    ch = SimpleNamespace(query_all=AsyncMock(return_value=[]))
    ended = await projection_failures._retry(failure, ch=ch)
    assert (ended.resolved, ended.abandoned, ended.reason, ended.error) == outcome
    assert linked == [(f"k-{m}", m) for m in links]
    assert rechecked == ([{m: (f"k-{m}", 3, (0, ())) for m in links}] if links else [])
    gone = [] if heads is None else [(f"k-{m}", m) for m in ("m1", "m2") if m not in links]
    assert retired == gone
    ch.query_all.assert_not_awaited()


@pytest.mark.parametrize(("user", "session"), [("-", "s1"), ("-", "s2"), ("u2", "s1")])
async def test_a_failed_link_waits_only_for_a_row_of_its_captures_user_and_session(
    monkeypatch: pytest.MonkeyPatch, user: str, session: str
) -> None:
    """Fails when the repair waits for a head it would never link, one of another user or
    session, or does not wait for the capture's own."""
    head = SimpleNamespace(agent="a", memory_key="k", user_id=user, session_id=session)
    monkeypatch.setattr(
        "server.memory.store.heads_by_ids_for_write", AsyncMock(return_value={"m1": head})
    )
    failure = SimpleNamespace(
        org="o",
        namespace="n",
        agent="a",
        projection="memory_belief_sources",
        memory_keys=["k"],
        source_resource_id="r",
        payload={"evidence_ids": ["ev-1"], "session_id": "s1", "memory_ids": ["m1"]},
    )
    ch = SimpleNamespace(query_all=AsyncMock(return_value=[]))
    retry = projection_failures._retry_belief_sources(cast(Any, failure), ch=ch)
    if (user, session) == ("-", "s1"):
        with pytest.raises(ValueError, match="not in ClickHouse yet"):
            await retry
    else:
        assert await retry == ""


@pytest.mark.parametrize("owed", [True, False])
async def test_a_search_mirror_is_replayed_until_the_vector_is_published(
    monkeypatch: pytest.MonkeyPatch, owed: bool
) -> None:
    """Fails when the repair of a row whose vector no lane has sent yet ends: the vector then
    comes with the confidence or expiry the row had before."""
    from server.core import pg
    from server.memory.store import pg_memory

    key = ("o", "n", "a", "-", "-", "k")
    replayed = AsyncMock()
    keys_owed = AsyncMock(return_value={key} if owed else set())
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "keys_owed_document", keys_owed)
    monkeypatch.setattr("server.memory.app.expiry.replay_mirror", replayed)
    failure = SimpleNamespace(payload={"items": [[list(key), 7, "demote"]]})
    retry = projection_failures._retry_expiry_mirror(cast(Any, failure), ch=None)
    if owed:
        with pytest.raises(ValueError, match="not in ClickHouse yet"):
            await retry
    else:
        assert await retry == ""
    keys_owed.assert_awaited_once_with([key])
    replayed.assert_awaited_once()


async def test_a_pending_batch_carries_its_answer_and_sends_none_of_it(
    monkeypatch: pytest.MonkeyPatch,
    wire: Any,  # noqa: F811
) -> None:
    wire(_StubCH([]))
    refusal = PublicationPending()

    async def insert(_ch: Any, state: Any) -> None:
        state.unpublished = refusal

    monkeypatch.setattr(bulk_set, "_bulk_insert", insert)
    with pytest.raises(PublicationPending) as told:
        await bulk_set.handle_memory_bulk_set(_locks_input("k1"))
    assert told.value is refusal
    assert [r.memory_key for r in refusal.answer.written] == ["k1"]
    assert refusal.to_detail() == PublicationPending().to_detail()


REFUSED = {"memory_key": "refused", "value": "four", "labels": ["refused"]}


@pytest.mark.parametrize("pending", ["batch", "alone"])
async def test_the_refusal_names_the_entries_that_were_refused(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
    pending: str,
) -> None:
    """The caller must not repeat the call, so it has to learn what it has yet to send. A
    refusal's own message, which can name another writer's row, stays out."""
    if pending == "batch":
        batch = AsyncMock(side_effect=_pending(_rows("plain")))
        monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    else:
        calls.raises["labelled"] = _pending(_alone())
    calls.pinned["pinned"] = {
        "code": "PINNED_CONFLICT",
        "message": "another writer's text",
        "pinned_blocker_id": "m-9",
    }
    pinned = {"memory_key": "pinned", "value": "five", "labels": ["r1"]}
    with pytest.raises(PublicationPending) as told:
        await bulk_labels.handle_memory_bulk_set_op(_input(PLAIN, REFUSED, LABELLED, pinned))
    detail = told.value.to_detail()
    assert detail["refused_entries"] == [
        {"index": 1, "key": "refused", "reason": "derivation_required"},
        {"index": 3, "key": "pinned", "reason": "rejected"},
    ]
    assert "another writer" not in str(detail) and "m-9" not in str(detail)


async def test_a_refusal_that_does_not_know_its_result_names_the_refused_entry(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
) -> None:
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", _unfinished("plain"))
    with pytest.raises(PublicationPending) as told:
        await bulk_labels.handle_memory_bulk_set_op(_input(PLAIN, REFUSED))
    assert told.value.to_detail()["refused_entries"] == [
        {"index": 1, "key": "refused", "reason": "derivation_required"}
    ]


async def test_an_imports_refusal_names_the_items_that_were_refused(
    monkeypatch: pytest.MonkeyPatch,
    harness: Any,  # noqa: F811
) -> None:
    harness(_StoreCH(), blacklist="secret")
    real = bulk_set.handle_memory_bulk_set

    async def batch(input: Any, **options: Any) -> Any:
        raise _pending(await real(input, **options))

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    items = [{"value": "Dog is Biscuit."}, {"value": "The secret word."}]
    with pytest.raises(PublicationPending) as told:
        await handle_memory_import(_import(*items))
    assert told.value.to_detail()["refused_entries"] == [
        {"index": 1, "key": import_key("The secret word."), "reason": "blacklist"}
    ]


async def test_an_import_whose_result_is_not_known_links_what_its_keys_hold(
    monkeypatch: pytest.MonkeyPatch,
    harness: Any,  # noqa: F811
) -> None:
    """One item is stored and the other refused, and the refusal knows neither: the stored
    one is linked, as a repeat of the call would link it, and no entry is named."""
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch, blacklist="secret")
    real = bulk_set.handle_memory_bulk_set

    async def batch(input: Any, **options: Any) -> Any:
        await real(input, **options)
        raise PublicationPending()

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    items = [
        {"value": "Dog is Biscuit.", "category": "pets"},
        {"value": "The secret word.", "category": "pets"},
    ]
    with pytest.raises(PublicationPending) as told:
        await handle_memory_import(_import(*items))
    assert [r["memory_key"] for r in ch.rows_for("loom.memory_categories")] == [
        import_key("Dog is Biscuit.")
    ]
    assert "refused_entries" not in told.value.to_detail()


@pytest.mark.parametrize("known", [True, False])
async def test_a_replay_past_a_pending_batch_is_done_when_its_result_is_known(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps, known: bool
) -> None:
    """A replay tried again would ask the model again and store its facts in other words.
    One whose result is not known is tried again."""
    answer = MemoryBulkSetOutput(written=STORED) if known else None
    _batch(monkeypatch, raises=_pending(answer))
    if not known:
        with pytest.raises(PublicationPending):
            await handler.replay_extraction(_request(), replayed=True)
        return
    out = await handler.replay_extraction(_request(), replayed=True)
    assert [r.memory_id for r in out.written] == ["m1", ""]
    assert (out.evidence_ids, out.belief_source_links) == (["ev-1"], 1)
    assert sorted(steps.ran) == ["chunks", "links", "summary"]


@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        ({"code": "QUOTA_EXCEEDED", "unit": "memories"}, "QUOTA_EXCEEDED"),
        ({"code": "VALIDATION_FAILED", "reason": "forgotten"}, "forgotten"),
        # A reason a person wrote stays out, one that reads as a word among them.
        ({"code": "SOURCE_HELD", "reason": "acquisition"}, "SOURCE_HELD"),
        ({"code": "VALIDATION_FAILED", "reason": "ask Ana first"}, "VALIDATION_FAILED"),
    ],
)
async def test_an_entry_its_write_refused_is_named_with_the_specific_reason(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
    detail: dict[str, Any],
    reason: str,
) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(
        bulk_set, "handle_memory_bulk_set", AsyncMock(side_effect=_pending(_rows("plain")))
    )
    calls.raises["labelled"] = HTTPException(status_code=409, detail={**detail, "message": "no"})
    with pytest.raises(PublicationPending) as told:
        await bulk_labels.handle_memory_bulk_set_op(_input(PLAIN, LABELLED))
    assert told.value.to_detail()["refused_entries"] == [
        {"index": 1, "key": "labelled", "reason": reason}
    ]
