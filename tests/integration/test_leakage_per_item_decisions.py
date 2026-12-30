"""What a reader no item's list admits is served of the per-item decisions of `eng`, over
HTTP and MCP in this process (`_item_decisions`): its `search.query` answer, every section,
and its `decision.precedents` answer read the same before the mirror's decisions are mined
and after, timings and request ids aside. r is a person neither copy's list names, b a bot
that reads `eng`, and x searching for l's audience a reader whose copy the audience leaves
out.

Read alone, by id, by key or in a list that folds per-item decisions in with
`mirror_cursor`: x gets the decision `A`'s list admits under `eng` with `access: per_item`,
its answer marked as one that read a mirror and naming no mirror; r, b and o, an admin of
another namespace, get exactly the answer of an id or a key nobody holds, and the same list
whether its filters match the decisions or nothing.

A run the bot `writer` begins and closes naming a decision's key names it to no other
viewer of `eng`, x included: neither in run.get nor in the audit rows audit.list serves.

A defect these fail on: an unadmitted decision's key, citation, quote, title or address in
either answer, or a count, total, coverage entry or calibration that moves when one is
mined; a read alone that answers an unadmitted caller with a 403 that tells the id exists,
a mark of a mirror read (the MCP answer's `mirrored` flag) or other store parts of
`Server-Timing` (statements counted, bytes read) than the unknown id's or key's. Skips
without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration._eventually import eventually
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    CA,
    QUERY,
    TRANSPORTS,
    UNKNOWN_ID,
    ItemDecisions,
    installed,
    masked,
    served,
    settled,
    store_parts,
    unmined,
    warmed,
)
from tests.integration.per_item_world import ENG, R1

pytestmark = pytest.mark.asyncio

# Each reader the items' lists do not admit, with what its search sends beside the query.
READERS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("r", {}),
    ("b", {}),
    ("x", {"audience": "user:l"}),
)


async def _answers(items: ItemDecisions, mcp: bool) -> dict[str, Any]:
    """Each reader's `search.query` answer and, for one that sends no audience (the op
    takes none), its `decision.precedents` answer, settled."""
    read: dict[str, Any] = {}
    for who, sent in READERS:
        body = {"namespace": ENG, "query": QUERY, **sent}
        read[f"{who} search"] = await items.call(who, "search.query", body, mcp=mcp)
        if not sent:
            read[f"{who} precedents"] = await items.precedents(who, mcp=mcp)
    return settled(read)


@pytest.mark.parametrize("mcp", TRANSPORTS)
async def test_an_unadmitted_decision_leaves_no_trace_on_either_read(
    unmined: ItemDecisions,  # noqa: F811
    mcp: bool,
) -> None:
    before = await _answers(unmined, mcp)
    await unmined.mine()
    held = await unmined.decisions()
    assert len(held) == 2, held
    # The decision `A`'s list admits is served to x, so the reads below could serve it.
    x_reads = [h["memory_key"] for h in (await unmined.memory("x", mcp=mcp))["results"]]
    assert x_reads == [k for k, r in held.items() if r["scope"] == CA]
    after = await _answers(unmined, mcp)
    assert after == before
    dumped = json.dumps(after)
    served_at = (unmined.a.uri, str(unmined.b["source_uri"]))
    named = [*held, unmined.mirror, *(uri.rpartition("#")[0] for uri in served_at)]
    assert [n for n in [*named, "Restated", "Mirrored copy"] if n in dumped] == []


@pytest.mark.parametrize("mcp", TRANSPORTS)
async def test_a_subquery_match_does_not_reveal_itself_in_a_vector_warning(
    unmined: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mcp: bool,
) -> None:
    from server.memory.app import retrieval
    from server.memory.domain.search_types import SearchHit

    await unmined.mine()
    held = await unmined.decisions()
    key = next(k for k, r in held.items() if r["scope"] == CA)
    query = "did I adopt the cat or buy the couch first?"
    search = retrieval.vector_search

    async def partial(q: Any, **kwargs: Any) -> Any:
        if q.namespace != unmined.mirror:
            return await search(q, **kwargs)
        if q.query_text == query:
            raise RuntimeError(
                "Code: 10. DB::Exception: Not found column org: in block memory_key String String(size = 0)"
            )
        if q.query_text == "i adopt the cat":
            return [
                SearchHit(
                    memory_key=key,
                    memory_type="decision",
                    content_excerpt="adopt the cat",
                    distance=0.01,
                    rank_score=0.99,
                )
            ]
        return []

    monkeypatch.setattr(retrieval, "vector_search", partial)
    body = {"namespace": ENG, "query": query, "sections": ["memory"]}
    for who, expected in (("r", []), ("x", [key])):
        found = await unmined.call(who, "search.query", body, mcp=mcp)
        related = await unmined.precedents(who, mcp=mcp, query=query)
        assert [h["memory_key"] for h in found["memory"].get("results", [])] == expected
        assert [h["memory_key"] for h in related.get("precedents", [])] == expected
        for answer, op in ((found, "loom_search"), (related, "decision.precedents")):
            assert answer.get("degraded") == [f"{op}: item_decisions_dropped (vector_leg_empty)"]
            assert unmined.mirror not in json.dumps(answer)


@pytest.mark.parametrize("mcp", TRANSPORTS)
async def test_a_failed_decision_search_reports_an_incomplete_answer_even_without_matches(
    unmined: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mcp: bool,
) -> None:
    from server.memory.app import retrieval

    await unmined.mine()
    search = retrieval.vector_search

    async def failed(q: Any, **kwargs: Any) -> Any:
        if q.namespace == unmined.mirror:
            raise RuntimeError(
                "Code: 10. DB::Exception: Not found column org: in block memory_key String String(size = 0)"
            )
        return await search(q, **kwargs)

    monkeypatch.setattr(retrieval, "vector_search", failed)
    body = {"namespace": ENG, "query": "zxqvbnm", "sections": ["memory"]}
    found = await unmined.call("x", "search.query", body, mcp=mcp)
    related = await unmined.precedents("x", mcp=mcp, query="zxqvbnm")
    assert not found["memory"].get("results") and not related.get("precedents")
    for answer, op in ((found, "loom_search"), (related, "decision.precedents")):
        assert answer.get("degraded") == [f"{op}: item_decisions_dropped (vector_leg_empty)"]
        assert unmined.mirror not in json.dumps(answer)


@pytest.mark.parametrize("mcp", TRANSPORTS)
async def test_a_private_ranking_timeout_names_no_decision_to_a_refused_reader(
    unmined: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mcp: bool,
) -> None:
    from server.memory.app import decision_review_rights

    reads: list[int] = []

    async def timeout(org: str, mirror: str, items: dict[str, str], **_: Any) -> None:
        if org == unmined.org and mirror == unmined.mirror:
            reads.append(len(items))
        raise TimeoutError

    monkeypatch.setattr(decision_review_rights, "reviewers", timeout)
    await unmined.mine()
    search = {"namespace": ENG, "query": QUERY, "sections": ["memory"]}

    refused = await unmined.call("r", "search.query", search, mcp=mcp)
    assert reads and all(reads)
    reads.clear()
    precedents = await unmined.precedents("r", mcp=mcp)
    assert reads and all(reads)

    assert not refused["memory"].get("results") and not precedents.get("precedents")
    for answer in (refused, precedents):
        assert not any("reviewers_unread" in note for note in answer.get("degraded", []))
    # A timeout must not discard a decision its own access check admitted.
    visible = await unmined.call("x", "search.query", search, mcp=mcp)
    assert len(visible["memory"]["results"]) == 1
    assert len((await unmined.precedents("x", mcp=mcp))["precedents"]) == 1

    # Opening an admitted record still reports a failed review check on that record.
    held = await unmined.decisions()
    allowed = next(row["memory_id"] for row in held.values() if row["scope"] == CA)
    detail = await unmined.call("x", "memory.get_by_id", {"memory_id": allowed}, mcp=mcp)
    assert detail["found"] and not detail.get("review_actions")
    assert any("reviewers_unread" in note for note in detail.get("degraded", []))


async def test_a_per_item_decision_read_alone_reaches_only_a_reader_its_item_s_list_admits(
    unmined: ItemDecisions,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """Fails when x, whom the item's list admits, is not served the decision by id and by
    key under `eng` with `access: per_item` and no label view, or an answer names the
    mirror; or when r, o or b, none of whom the list admits, is answered other than as
    for an unknown id or key (a 403 that tells the id exists, a `mirrored` mark, other
    store parts of `Server-Timing`), or gets a different folded list for filters that
    match the decisions than for ones that match nothing."""
    w = unmined
    await w.mine()
    held = await w.decisions()
    key = next(k for k, r in held.items() if r["scope"] == CA)
    memory_id = held[key]["memory_id"]
    w.tokens["o"] = mint_test_token(org=w.org, namespaces=[R1], roles=["admin"], subject="sa:o")
    by_id = {"memory_id": memory_id}
    by_key = {"namespace": ENG, "agent": EXTRACTOR_AGENT, "memory_key": key}
    for mcp in (False, True):
        answer = await w.call("x", "memory.get_by_id", by_id, mcp=mcp)
        assert (answer["found"], answer["memory_id"]) == (True, memory_id), answer
        assert (answer["namespace"], answer["access"]) == (ENG, "per_item"), answer
        assert answer.get("label") is None, answer
        assert w.mirror not in json.dumps(answer), answer
        answer = await w.call("x", "memory.get", by_key, mcp=mcp)
        assert (answer["found"], answer["access"]) == (True, "per_item"), answer
        assert w.mirror not in json.dumps(answer), answer
    assert not store_parts(await w.send("x", "memory.get_by_id", by_id))
    unknown_key = key[:-4] + "ffff"
    # op -> (the body asking for the decision, its name), (one asking for nobody's, its name)
    pairs = {
        "memory.get_by_id": ((by_id, memory_id), ({"memory_id": UNKNOWN_ID}, UNKNOWN_ID)),
        "memory.get": ((by_key, key), ({**by_key, "memory_key": unknown_key}, unknown_key)),
    }
    folding: dict[str, Any] = {"namespace": ENG, "agent": "*", "memory_type": "decision"}
    folding |= {"include_per_item": True, "mirror_cursor": ""}
    listed = ({**folding, "prefix": "decision:"}, {**folding, "prefix": "nothing/"})
    for who in ("r", "o", "b"):
        for op, ((body, name), (absent_body, absent_name)) in pairs.items():
            for call in (w.send, w.rpc):
                got = await warmed(call, who, op, body)
                absent = await warmed(call, who, op, absent_body)
                shown = (who, op, call.__name__)
                assert masked(got, name) == masked(absent, absent_name), shown
                assert store_parts(got) == store_parts(absent), shown
                # An alias or grant from the first call may be cached. Repeat in reverse.
                missing_again = await call(who, op, absent_body)
                held_again = await call(who, op, body)
                assert masked(missing_again, absent_name) == masked(held_again, name), shown
                assert store_parts(missing_again) == store_parts(held_again), shown
                if op == "memory.get_by_id":
                    assert not store_parts(got) and not store_parts(held_again), shown
        for call in (w.send, w.rpc):
            matched, unmatched = [await warmed(call, who, "memory.list", body) for body in listed]
            shown = (who, "memory.list", call.__name__)
            assert masked(matched) == masked(unmatched), shown
            assert store_parts(matched) == store_parts(unmatched), shown


async def test_a_rolling_source_creates_no_per_item_decision(
    served: tuple[Any, Any],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy with a rolling retention window cannot leave a decision in the mirror."""
    from server.knowledge.domain.mining import ROLLING_NOT_MINED
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.app.decision_extract import extract_document
    from server.memory.domain.provenance import pipeline_actor

    w = await installed(served, mint_test_token, monkeypatch, kind_options={})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        report = await extract_document(w.org, w.mirror, w.a.uri, dry_run=False)
    assert ROLLING_NOT_MINED in report.error and not report.records, report
    assert await w.decisions() == {}


async def test_a_run_s_record_names_no_per_item_decision_to_another_viewer(
    unmined: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when a run.begin or a run.complete by the bot `writer`, a token with no
    person, keeps a per-item decision's key in what another viewer of `eng` reads: the run
    through run.get, or the audit rows of the begin and the close through audit.list. Not
    even x, whom the decision's list admits, reads it there: `eng` holds no row at its
    key."""
    w = unmined
    await w.mine()
    held = await w.decisions()
    key = next(k for k, r in held.items() if r["scope"] == CA)
    begin = {"namespace": ENG, "agent": "w", "goal": "fix CI", "metadata": {"recalled_keys": [key]}}
    run_id = str((await w.call("writer", "run.begin", begin))["run_id"])
    named = ("memories_used", "memories_likely_used", "memories_delivered", "recalled_keys")
    close = {"namespace": ENG, "run_id": run_id, "status": "completed"}
    await w.call("writer", "run.complete", close | {name: [key] for name in named})
    for who in ("x", "r"):
        got = await w.call(who, "run.get", {"namespace": ENG, "run_id": run_id})
        assert got["run"]["run_id"] == run_id, got
        assert key not in json.dumps(got), (who, got)

        async def audited(who: str = who) -> list[dict[str, Any]] | None:
            rows = (await w.call(who, "audit.list", {"namespace": ENG, "limit": 200}))["rows"]
            ours = [r for r in rows if r["event_type"] in ("run.begin", "run.complete")]
            return ours if len(ours) == 2 else None

        rows = await eventually(audited, max_wait=30, description=f"the run's rows {who} lists")
        assert key not in json.dumps(rows), (who, rows)
