"""SDK run scope: one `async with` block is one run, and the
memories its recalls cited are the run's `memories_used`."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom import Agent
from loom.errors import from_response
from loom.memory import MemorySearchHit
from loom.run import current_run, current_run_id


class _FakeTransport:
    session_protection = None
    automatic_per_item = "own"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_complete = False

    async def post(
        self, op_path: str, payload: dict[str, Any], idempotency_key=None, *, timeout_s=None
    ):
        self.calls.append((op_path, payload))
        if op_path == "/v1/run.begin":
            return {"run_id": "run-1"}
        if op_path == "/v1/run.complete":
            if self.fail_complete:
                raise RuntimeError("ledger down")
            return {"run_id": payload["run_id"], "status": payload["status"]}
        if op_path == "/v1/memory.ask":
            return {
                "answer": "Blue [m1].",
                "memory_keys": ["m1"],
                "source": "synthesized",
                "abstain": False,
            }
        if op_path == "/v1/memory.search":
            return {"results": [], "embedding_model": "x"}
        return {}

    async def close(self) -> None:  # pragma: no cover
        pass

    def payload(self, op: str) -> dict[str, Any]:
        return [p for o, p in self.calls if o == op][-1]


@pytest.fixture
def agent() -> Agent:
    a = Agent(org="o", namespace="n", agent="ag", api_key="x")
    a.transport = _FakeTransport()  # type: ignore[assignment]
    return a


async def test_scope_begins_credits_cited_keys_and_completes(agent: Agent) -> None:
    t: Any = agent.transport
    assert current_run() is None
    async with agent.run_scope(goal="fix CI") as run:
        assert current_run_id() == "run-1" and run.run_id == "run-1"
        out = await agent.memory.ask("what broke CI?")
        assert out["memory_keys"] == ["m1"]
        run.used("k_explicit")
        run.final_response = "Pinned the image."
        await agent.memory.search("ci")  # stamps the run id
    assert current_run() is None
    assert t.payload("/v1/run.begin")["goal"] == "fix CI"
    assert t.payload("/v1/memory.ask")["run_id"] == "run-1"
    assert t.payload("/v1/memory.search")["run_id"] == "run-1"
    done = t.payload("/v1/run.complete")
    assert done["status"] == "completed" and done["memories_used"] == ["m1", "k_explicit"]
    assert done["outcome"] == "positive" and done["final_response"] == "Pinned the image."
    assert run.completed == {"run_id": "run-1", "status": "completed"}


async def test_exception_completes_as_failed_and_propagates(agent: Agent) -> None:
    t: Any = agent.transport
    with pytest.raises(ValueError):
        async with agent.run_scope(goal="g") as run:
            await agent.memory.ask("q")
            raise ValueError("boom")
    done = t.payload("/v1/run.complete")
    assert (
        done["status"] == "failed"
        and done["outcome"] == "negative"
        and done["memories_used"] == ["m1"]
    )
    assert current_run() is None and run.completed is not None


async def test_cancellation_completes_as_cancelled_and_propagates(agent: Agent) -> None:
    t: Any = agent.transport
    with pytest.raises(asyncio.CancelledError):
        async with agent.run_scope(goal="g"):
            raise asyncio.CancelledError
    done = t.payload("/v1/run.complete")
    # Cancelled judges nothing: the server derives outcome `none` from the status.
    assert done["status"] == "cancelled" and done["outcome"] == ""


async def test_a_clean_exit_closes_with_the_status_the_block_set(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g", budget_seconds=60) as run:
        run.status = "cancelled"  # stopped early, e.g. over budget
    assert t.payload("/v1/run.begin")["budget_seconds"] == 60
    assert t.payload("/v1/run.complete")["status"] == "cancelled"


async def test_ledger_failure_never_masks_the_block(agent: Agent) -> None:
    t: Any = agent.transport
    t.fail_complete = True
    async with agent.run_scope(goal="g") as run:
        pass
    assert run.completed is None and current_run() is None


async def test_abstained_recall_credits_nothing_and_explicit_outcome_wins(agent: Agent) -> None:
    t: Any = agent.transport

    async def post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        t.calls.append((op_path, payload))
        if op_path == "/v1/run.begin":
            return {"run_id": "run-2"}
        if op_path == "/v1/memory.ask":
            return {
                "answer": "",
                "memory_keys": ["m1", "m2"],
                "source": "abstained",
                "abstain": True,
            }
        return {"run_id": "run-2", "status": payload.get("status", "")}

    t.post = post  # type: ignore[method-assign]
    async with agent.run_scope(goal="g") as run:
        await agent.memory.ask("q")
        run.outcome = "none"
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == [] and done["outcome"] == "none"


async def test_outside_a_scope_nothing_changes(agent: Agent) -> None:
    t: Any = agent.transport
    await agent.memory.search("ci")
    assert "run_id" not in t.payload("/v1/memory.search")
    out = await agent.memory.ask("q")
    assert out["memory_keys"] == ["m1"] and t.payload("/v1/memory.ask")["run_id"] == "-"


async def test_note_and_append_note_write_the_runs_scratchpad(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        await run.note("Goal: fix CI")
        await run.append_note("Done: pinned image")
    p = [p for o, p in t.calls if o == "/v1/working_memory.set"][-1]
    assert (
        p["block_key"] == "scratchpad" and p["content"] == "Goal: fix CI" and p["run_id"] == "run-1"
    )
    a = [p for o, p in t.calls if o == "/v1/working_memory.append"][-1]
    assert a["addition"] == "Done: pinned image" and a["run_id"] == "run-1"


@pytest.mark.parametrize("entry", ["call", "session", "tools", "note"])
async def test_writes_through_agent_call_carry_the_scope_run_id(agent: Agent, entry: str) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g"):
        if entry == "call":
            await agent.call("memory.set", {"memory_key": "k", "value": "v"})
        elif entry == "session":
            s = agent.session("thread-1", transcript=False, flush_every=0)
            await s.append([{"role": "user", "content": "hi"}])
            await s.flush()
        elif entry == "tools":
            await agent.tools().execute("loom_remember", {"memory_key": "k", "value": "v"})
        else:
            await agent.tools().execute("loom_note", {"addition": "x"})
    op = {
        "call": "/v1/memory.set",
        "session": "/v1/memory.set_from_messages",
        "tools": "/v1/memory.set",
        "note": "/v1/working_memory.append",
    }[entry]
    assert t.payload(op)["run_id"] == "run-1"


async def test_a_typed_update_carries_the_scope_run_unless_it_names_one(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g"):
        await agent.memory.update("k", "v")
        assert t.payload("/v1/memory.update")["run_id"] == "run-1"
        await agent.memory.update("k", "v1", run_id="run-9")
        assert t.payload("/v1/memory.update")["run_id"] == "run-9"
    await agent.memory.update("k", "v2")
    assert "run_id" not in t.payload("/v1/memory.update")
    await agent.memory.update("k", "v3", run_id="run-9")
    assert t.payload("/v1/memory.update")["run_id"] == "run-9"


async def test_a_brief_save_names_the_scope_run_unless_it_names_one(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g"):
        await agent.briefs.save("b")
        assert t.payload("/v1/session.brief_save")["run_id"] == "run-1"
        await agent.briefs.save("b", run_id="run-9")
        assert t.payload("/v1/session.brief_save")["run_id"] == "run-9"
        await agent.briefs.save("b", run_id="-")
        assert t.payload("/v1/session.brief_save")["run_id"] == "-"
        await agent.client.session.brief_save({"brief_key": "b"})
        assert t.payload("/v1/session.brief_save")["run_id"] == "run-1"
    await agent.briefs.save("b")
    assert "run_id" not in t.payload("/v1/session.brief_save")
    await agent.briefs.save("b", run_id="run-9")
    assert t.payload("/v1/session.brief_save")["run_id"] == "run-9"


async def test_call_keeps_an_explicit_run_id_and_reads_are_not_stamped(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g"):
        await agent.call("memory.set", {"memory_key": "k"}, run_id="other")
        await agent.call("conversation.search", {"query": "q"})
    assert t.payload("/v1/memory.set")["run_id"] == "other"
    assert t.payload("/v1/conversation.search")["run_id"] == "-"
    await agent.call("memory.set", {"memory_key": "k"})
    assert t.payload("/v1/memory.set")["run_id"] == "-"


@pytest.mark.parametrize("entry", ["memory.ask", "tools"])
async def test_every_ask_entry_point_credits_the_cited_keys(agent: Agent, entry: str) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g"):
        if entry == "tools":
            await agent.tools().execute("loom_ask", {"query": "q"})
        else:
            await agent.memory.ask("q")
    assert t.payload("/v1/run.complete")["memories_used"] == ["m1"]


# ------------------------------------------------------- the version beside each key

# A memory version: the write time of its row in nanoseconds, above 2^53.
V = 1_765_432_100_123_456_789


def _asks(t: Any, *answers: dict[str, Any]) -> None:
    """Make the transport answer each `memory.ask` with the next of `answers`."""
    queue = list(answers)
    answered = t.post

    async def post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        if op_path != "/v1/memory.ask":
            return await answered(op_path, payload, idempotency_key, timeout_s=timeout_s)
        t.calls.append((op_path, payload))
        return {"source": "synthesized", "abstain": False, "answer": "x", **queue.pop(0)}

    t.post = post  # type: ignore[method-assign]


async def test_a_cited_key_takes_the_answers_version(agent: Agent) -> None:
    t: Any = agent.transport
    _asks(
        t,
        {"memory_keys": ["m1", "m2"], "memory_key_versions": [str(V), "0"]},
        # a later answer cites m1 at another version: the first one recorded stays
        {"memory_keys": ["m1", "m3"], "memory_key_versions": [str(V + 5), str(V + 7)]},
        # an answer of a server that sends no versions, and one whose list is short
        {"memory_keys": ["m4"]},
        {"memory_keys": ["m5", "m6"], "memory_key_versions": [str(V + 9)]},
    )
    async with agent.run_scope(goal="g"):
        for _ in range(4):
            await agent.memory.ask("q")
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == ["m1", "m2", "m3", "m4", "m5", "m6"]
    # Decimal text, parallel to the keys: a JSON number would round a version.
    assert done["used_versions"] == [str(V), "0", str(V + 7), "0", "0", "0"]


async def test_used_takes_a_key_or_a_hit(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used("plain", {"memory_key": "hit", "version": V, "value": "x"})
        run.used({"memory_key": "text", "version": str(V + 1)})
        run.used({"memory_key": "no-version"}, {"version": V}, {"memory_key": ""})
        # the first version recorded for a key stays
        run.used({"memory_key": "hit", "version": V + 9})
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == ["plain", "hit", "text", "no-version"]
    assert done["used_versions"] == ["0", str(V), str(V + 1), "0"]


async def test_used_and_misled_take_the_hit_a_search_returns(agent: Agent) -> None:
    """Fails when the scope keeps the hit object as a key: the close of the run then
    raises, and `run.complete` is never sent."""
    t: Any = agent.transport
    known = MemorySearchHit("known", "semantic", "x", version=V)
    unknown = MemorySearchHit("unknown", "semantic", "x")
    async with agent.run_scope(goal="g") as run:
        run.used(known, unknown)
        run.misled(MemorySearchHit("wrong", "semantic", "x", version=V + 2))
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == ["known", "unknown"]
    assert done["used_versions"] == [str(V), "0"]
    assert done["memories_misled"] == ["wrong"]


async def test_a_hit_on_a_passage_names_the_memory_the_passage_is_of(agent: Agent) -> None:
    """Fails when a passage hit is reported by its passage id, which no close keeps: the
    run would close with that hit uncredited and say nothing."""
    t: Any = agent.transport
    passage = MemorySearchHit(
        "chunk:s1:3", "episodic", "x", source="chunk", parent_memory_key="notes/s1"
    )
    of_no_memory = MemorySearchHit("chunk:s9:0", "episodic", "x", source="chunk")
    async with agent.run_scope(goal="g") as run:
        # A version on a passage is the passage's, never its memory's.
        of_s2 = {"memory_key": "chunk:s2:0", "version": V, "parent_memory_key": "notes/s2"}
        run.used(passage, of_s2)
        run.used(of_no_memory, {"memory_key": "chunk:s9:1", "source": "chunk"})
        run.misled({"memory_key": "chunk:s3:1", "version": V, "parent_memory_key": "notes/s3"})
    done = t.payload("/v1/run.complete")
    # A passage carries no version of its memory, so the memory is named with none.
    assert done["memories_used"] == ["notes/s1", "notes/s2"]
    assert "used_versions" not in done
    assert done["memories_misled"] == ["notes/s3"]


async def test_delivered_takes_what_used_takes(agent: Agent) -> None:
    """Fails when `delivered()` keeps a hit whole, which fails the close of the run, or
    names a passage by its id, which drops the credit of the memory `used()` named."""
    t: Any = agent.transport
    hits = [
        MemorySearchHit("known", "semantic", "x", version=V),
        MemorySearchHit("chunk:s1:3", "episodic", "x", source="chunk", parent_memory_key="n/s1"),
        MemorySearchHit("shown-only", "semantic", "x"),
    ]
    async with agent.run_scope(goal="g") as run:
        run.used(*hits[:2], "not-shown")
        run.delivered(*hits, None)
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == ["known", "n/s1"]
    assert done["used_versions"] == [str(V), "0"]
    assert run.completed["undelivered"] == 1


@pytest.mark.parametrize("item", [7, 0, False, [], ["k"], object(), MemorySearchHit])
async def test_an_item_that_names_no_memory_is_refused_where_it_is_named(
    agent: Agent, item: Any
) -> None:
    """Fails when such an item is kept as a key: the run would fail at its close, far
    from the line that named it. An empty list is refused as a full one is, so a result
    passed without its star fails whether or not the search found anything."""
    t: Any = agent.transport
    # The refusal ends with the item's type and prints none of the item.
    refusal = f"by its key or by a hit: got {type(item).__name__}$"
    with pytest.raises(TypeError, match=refusal):
        async with agent.run_scope(goal="g") as run:
            run.used("k")
            run.used(item)
    # The block raised, so the run closed as failed, with the key named before.
    done = t.payload("/v1/run.complete")
    assert (done["status"], done["memories_used"]) == ("failed", ["k"])
    for name in (run.misled, run.delivered):
        with pytest.raises(TypeError, match=refusal):
            name(item)


async def test_a_refusal_in_delivered_bounds_no_credit(agent: Agent) -> None:
    """Fails when `delivered()` bounds the credit before it names its items: a result
    passed without its star would then close the run with no key used."""
    t: Any = agent.transport
    with pytest.raises(TypeError, match="got list$"):
        async with agent.run_scope(goal="g") as run:
            run.used("k")
            run.delivered("shown", [MemorySearchHit("k", "semantic", "x")])
    assert run.delivered_keys is None
    done = t.payload("/v1/run.complete")
    assert (done["status"], done["memories_used"]) == ("failed", ["k"])


@pytest.mark.parametrize("key", [7, ["k"], {"k": 1}, 0, False, []])
async def test_a_hit_whose_key_is_no_text_is_refused(agent: Agent, key: Any) -> None:
    """Fails when the key is sent as its printed form, which names no memory, or when a
    key that is no text names nothing in silence."""
    refusal = f"by a text key: got {type(key).__name__}$"
    async with agent.run_scope(goal="g") as run:
        for name in (run.used, run.misled, run.delivered):
            with pytest.raises(TypeError, match=refusal):
                name({"memory_key": key, "version": V})
            with pytest.raises(TypeError, match=refusal):
                name({"memory_key": "chunk:s1:0", "parent_memory_key": key})
    assert (run.used_keys, run.misled_keys, run.delivered_keys) == ([], [], None)


async def test_a_hit_is_named_by_its_key_whatever_namespace_it_names(agent: Agent) -> None:
    """Fails when a hit that carries a namespace is left out of the report: a hit carries
    the run's namespace, the home of a private note or none, and the server credits a
    private note in the namespace that holds it."""
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used(
            MemorySearchHit("ours", "semantic", "x", version=V, namespace=agent.namespace),
            MemorySearchHit("note", "semantic", "x", version=V + 1, namespace="u-private"),
            {"memory_key": "resolved", "namespace": "the-name-an-alias-resolves-to"},
        )
        run.delivered(MemorySearchHit("note", "semantic", "x", namespace="u-private"), "ours")
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == ["ours", "note"]
    assert done["used_versions"] == [str(V), str(V + 1)]
    assert run.completed["undelivered"] == 1


@pytest.mark.parametrize("item", [None, "", {}, {"key": "k"}, MemorySearchHit("", "semantic", "x")])
async def test_an_item_with_no_key_names_nothing(agent: Agent, item: Any) -> None:
    """Fails when an item with no key, such as the key a row did not hold, fails the
    run."""
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used("k", item)
        run.misled(item)
    done = t.payload("/v1/run.complete")
    assert (done["status"], done["memories_used"]) == ("completed", ["k"])
    assert "memories_misled" not in done


async def test_a_zero_version_is_sent_as_unknown(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used(
            {"memory_key": "zero", "version": 0},
            {"memory_key": "none", "version": None},
            {"memory_key": "words", "version": "latest"},
            {"memory_key": "negative", "version": -4},
            {"memory_key": "rounded", "version": 1.7654321001234568e18},
            {"memory_key": "flag", "version": True},
            {"memory_key": "known", "version": V},
        )
        run.delivered("zero", "known", "rounded", "flag")
    done = t.payload("/v1/run.complete")
    # The delivered filter drops a key with its version; an unknown one is sent as "0",
    # and so is a value the server would refuse the whole close for.
    assert done["memories_used"] == ["zero", "rounded", "flag", "known"]
    assert done["used_versions"] == ["0", "0", "0", str(V)]


async def test_a_block_that_names_no_version_sends_no_field(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        await agent.memory.ask("q")  # an answer with no `memory_key_versions`
        run.used("k", {"memory_key": "hit", "version": 0})
    done = t.payload("/v1/run.complete")
    assert done["memories_used"] == ["m1", "k", "hit"]
    assert "used_versions" not in done
    # The helper's own call sends the list as decimal text, and none when not given.
    await agent.run.complete("r1", memories_used=["a", "b"], used_versions=[V, "0"])
    assert t.payload("/v1/run.complete")["used_versions"] == [str(V), "0"]
    await agent.run.complete("r1", memories_used=["a"])
    assert "used_versions" not in t.payload("/v1/run.complete")


# ------------------------------------------------------- the memories that misled a run


async def test_misled_keys_go_in_the_close_that_carries_the_used_ones(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used("good", "both")
        run.misled("both", {"memory_key": "hit", "version": V}, "hit", {"memory_key": ""}, "")
        run.delivered("good")  # bounds what earns credit, not what misled
    (done,) = [p for op, p in t.calls if op == "/v1/run.complete"]
    assert done["memories_used"] == ["good"]
    assert done["memories_misled"] == ["both", "hit"]


@pytest.mark.parametrize(
    ("used", "outcome"),
    [(("bad",), ""), (("bad", "good"), "positive")],
    ids=["none_left", "one_left"],
)
async def test_only_a_used_key_that_did_not_mislead_makes_the_outcome_positive(
    agent: Agent, used: tuple[str, ...], outcome: str
) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used(*used)
        run.misled("bad")
        run.delivered()  # bounds the credit, not the outcome
    done = t.payload("/v1/run.complete")
    assert done["status"] == "completed" and done["outcome"] == outcome


async def test_a_scope_nothing_misled_sends_no_field(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="g") as run:
        run.used("good")
        run.misled()
    assert "memories_misled" not in t.payload("/v1/run.complete")


@pytest.mark.parametrize(
    ("code", "closes"), [("UNKNOWN_ARGUMENT", 2), ("VALIDATION_FAILED", 1)], ids=str
)
async def test_a_server_that_predates_misled_still_closes_the_run(
    agent: Agent, code: str, closes: int
) -> None:
    t: Any = agent.transport
    answered = t.post

    async def post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        out = await answered(op_path, payload, idempotency_key, timeout_s=timeout_s)
        if "memories_misled" in payload:
            raise from_response({"detail": {"code": code, "message": "no"}}, 422)
        return out

    t.post = post
    async with agent.run_scope(goal="g") as run:
        run.used("good", "both")
        run.misled("both")
    sent = [p for op, p in t.calls if op == "/v1/run.complete"]
    assert len(sent) == closes
    # Any other refusal is about the close itself: the same call again changes nothing.
    assert (run.completed is not None) == (closes == 2)
    # The key that misled earns no credit from the server that cannot take the label.
    assert sent[-1]["memories_used"] == ["good"]
    assert ("memories_misled" in sent[-1]) == (closes == 1)


async def test_the_scope_sends_its_requirements_and_the_summary_the_block_set(
    agent: Agent,
) -> None:
    t: Any = agent.transport
    requirements = [{"id": "R1", "text": "CI is green"}]
    async with agent.run_scope(goal="fix CI", requirements=requirements) as run:
        run.summary = {"done": "pinned the image", "dropped": ["a retry loop"]}
    assert t.payload("/v1/run.begin")["requirements"] == requirements
    assert t.payload("/v1/run.complete")["summary"] == {
        "done": "pinned the image",
        "dropped": ["a retry loop"],
    }


async def test_a_scope_without_them_sends_neither_field(agent: Agent) -> None:
    t: Any = agent.transport
    async with agent.run_scope(goal="fix CI"):
        pass
    assert "requirements" not in t.payload("/v1/run.begin")
    assert "summary" not in t.payload("/v1/run.complete")
