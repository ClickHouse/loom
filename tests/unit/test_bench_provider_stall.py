"""bench/provider_stall.py without a Loom server: the row checker holds a stalled answer to
its bound, its `degraded` entry and the reference list, the stub sorts each provider call
by the prompt the server sends and times how long a caller waits on a stall, and `compare`
finds a list that moved between two runs."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

import bench.provider_stall as ps
from server.memory.app.extract import with_strict_examples_preamble
from server.memory.domain.search_prompts import (
    _HYDE_PROMPT,
    _LLM_TRIPLE_PROMPT,
    _VERB_SYNONYM_PROMPT,
)
from server.memory.domain.set_expansion import collective_phrases

ROWS = {row.name: row for row in ps.contract()}
HYDE = ROWS["hyde"]


def _answer(**kw: Any) -> ps.Answer:
    fields: dict[str, Any] = {
        "query": "Where does Lena Okafor teach?",
        "status": 200,
        "elapsed_s": 6.2,
        "calls": ["hyde:stall", "query:answer"],
        "held_s": [6.02],
        "degraded": ["memory.search: hyde_dropped (TimeoutError)"],
        "keys": ["people/lena/job", "people/maria/sister"],
    }
    return ps.Answer(**(fields | kw))


def test_a_stalled_answer_without_its_degraded_entry_fails_the_row() -> None:
    reference = [_answer(calls=[], held_s=[], degraded=[], elapsed_s=0.1)]
    assert ps.check_row(HYDE, [_answer()], reference, slack_s=2.0) == []
    problems = ps.check_row(HYDE, [_answer(degraded=[])], reference, slack_s=2.0)
    assert problems == [
        "'Where does Lena Okafor teach?' names no 'memory.search: hyde_dropped' in degraded []"
    ]
    # Another leg's entry is not the row's.
    other = _answer(degraded=["llm: judge_skipped (TimeoutError)"])
    assert ps.check_row(HYDE, [other], reference, slack_s=2.0)


def test_the_row_fails_a_late_unreached_or_moved_answer() -> None:
    reference = [_answer(calls=[], degraded=[])]
    late = ps.check_row(HYDE, [_answer(held_s=[8.5])], reference, slack_s=1.0)
    assert late == ["'Where does Lena Okafor teach?' waited 8.50s on a call, bound 6.0s"]
    unreached = ps.check_row(HYDE, [_answer(calls=["query:answer"])], reference, slack_s=2.0)
    assert unreached == ["'Where does Lena Okafor teach?' never reached the hyde call"]
    moved = ps.check_row(HYDE, [_answer(keys=["people/maria/sister"])], reference, slack_s=2.0)
    assert len(moved) == 1 and "the reference" in moved[0]
    assert ps.check_row(HYDE, [_answer()], [], slack_s=2.0) == [
        "'Where does Lena Okafor teach?' has no reference answer"
    ]


def test_a_refused_write_must_answer_5xx_and_leave_nothing() -> None:
    row = ROWS["set_embed_fail"]
    refused = ps.Answer(query=row.queries[0], status=500, elapsed_s=2.6, calls=["embed:fail"] * 3)
    assert ps.check_row(row, [refused], [], slack_s=2.0) == []
    landed = ps.Answer(**(refused.__dict__ | {"written": True}))
    assert ps.check_row(row, [landed], [], slack_s=2.0)
    answered = ps.Answer(**(refused.__dict__ | {"status": 200}))
    assert ps.check_row(row, [answered], [], slack_s=2.0)


def test_an_error_row_needs_its_code() -> None:
    row = ROWS["query_embed"]
    timed_out = ps.Answer(
        query=row.queries[0],
        status=503,
        elapsed_s=5.1,
        calls=["query:stall", "query:stall"],
        held_s=[2.51, 2.5],
        error_code="EMBED_TIMEOUT",
    )
    assert ps.check_row(row, [timed_out], [], slack_s=2.0) == []
    internal = ps.Answer(**(timed_out.__dict__ | {"status": 500, "error_code": "INTERNAL_ERROR"}))
    assert ps.check_row(row, [internal], [], slack_s=2.0)


def test_every_row_stalls_its_call_and_keeps_its_own_texts() -> None:
    """The server caches per org and text: a row that shared a query or an instance phrase
    with an earlier row would meet the answer that row left, not the provider."""
    seen: set[str] = set()
    for row in ps.contract():
        action = row.stall.get(row.stalled)
        assert action in ("stall", "fail"), row.name
        assert (row.bound_s > 0) == (action == "stall"), row.name
        assert row.compared == bool(row.degraded), row.name
        texts = set(row.queries) | {p for q in row.queries for p in collective_phrases(q)}
        assert not seen & texts, row.name
        seen |= texts
    assert ps.WARM_UP not in seen


def test_the_stub_sorts_calls_by_the_prompt_the_server_sends() -> None:
    stub = ps.Stub(dim=8, stall_s=0.0, queries={"Who keeps Biscuit?"})
    stub.plan = {"synonyms": "stall", "embed": "nothing"}

    def chat(system: str, user: str = "q") -> tuple[int, dict[str, Any]]:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        return stub.chat({"messages": messages})

    status, _ = chat(with_strict_examples_preamble(_VERB_SYNONYM_PROMPT))
    assert status == 503
    status, body = chat(_HYDE_PROMPT, "Question: Who keeps Biscuit?")
    assert status == 200 and body["choices"][0]["message"]["content"] == ""
    status, body = chat("Answer from the memories.")
    assert status == 200
    status, body = stub.embeddings({"input": ["Who keeps Biscuit?"]})
    assert status == 200 and body["data"][0]["embedding"] == ps.trigram_vector(
        "Who keeps Biscuit?", 8
    )
    status, body = stub.embeddings({"input": ["sister"]})
    assert body["data"][0]["embedding"] == [-1 / math.sqrt(8)] * 8  # opposite every row
    assert [str(call) for call in stub.since(0)] == [
        "synonyms:stall",
        "hyde:answer",
        "other:answer",
        "query:answer",
        "embed:nothing",
    ]


def test_triples_answer_one_triple_and_nothing_answers_none() -> None:
    stub = ps.Stub(dim=8, stall_s=0.0, queries=set())
    system = with_strict_examples_preamble(_LLM_TRIPLE_PROMPT)
    user = "Who runs the Harbor Bakery?"
    body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    _, answered = stub.chat(body)
    assert json.loads(answered["choices"][0]["message"]["content"])[0]["v"] == "runs"
    stub.plan = {"triples": "nothing"}
    _, nothing = stub.chat(body)
    assert nothing["choices"][0]["message"]["content"] == "[]"


def test_compare_finds_a_list_that_moved_between_two_runs(tmp_path: Path) -> None:
    def write(name: str, keys: list[str]) -> str:
        answer = {"query": "q", "keys": keys}
        path = tmp_path / name
        path.write_text(
            json.dumps({"rows": {"hyde": {"stalled": [answer], "reference": [answer]}}})
        )
        return str(path)

    ch, pg = write("ch.json", ["a", "b"]), write("pg.json", ["a", "b"])
    assert ps.main(["compare", ch, pg]) == 0
    assert ps.main(["compare", ch, write("moved.json", ["b", "a"])]) == 1


def test_the_stub_times_a_stall_until_the_caller_hangs_up() -> None:
    stub = ps.Stub(dim=8, stall_s=10.0, queries=set())
    stub.plan = {"rerank": "stall"}
    server = stub.serve(0)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/rerank"
        with pytest.raises(httpx.ReadTimeout):
            httpx.post(url, json={"candidates": []}, timeout=0.3)
        driver = ps.Driver(stub, "http://unused", "org", "ns")
        (call,) = driver.settled(0)
    finally:
        stub.stopping.set()
        server.shutdown()
    assert str(call) == "rerank:stall"
    assert call.held_s is not None and 0.3 <= call.held_s < 2.0


def test_the_run_needs_a_server_on_the_scalar_gates() -> None:
    """Gates calibrated on the stub's vectors mark distinct corpus facts as duplicates, and
    a calibration probe is an embed a row could stall."""

    def driver(adaptive: dict[str, Any]) -> ps.Driver:
        def health(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"adaptive_thresholds": adaptive})

        d = ps.Driver(ps.Stub(dim=8, stall_s=0.0, queries=set()), "http://loom", "org", "ns")
        d.http = httpx.Client(transport=httpx.MockTransport(health))
        return d

    assert driver({"calibration_hash": None, "ready": True}).scalar_gates()
    assert not driver({"calibration_hash": "c84e771ee904efbe", "ready": True}).scalar_gates()
    assert not driver({"calibration_hash": None, "ready": False}).scalar_gates()


def test_a_store_refusal_is_resent_and_a_provider_error_is_not() -> None:
    sent: list[str] = []

    def loom(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["query"])
        if len(sent) == 1:
            return httpx.Response(503, json={"detail": {"code": "BACKEND_UNAVAILABLE"}})
        return httpx.Response(503, json={"detail": {"code": "EMBED_TIMEOUT"}})

    driver = ps.Driver(ps.Stub(dim=8, stall_s=0.0, queries=set()), "http://loom", "org", "ns")
    driver.http = httpx.Client(transport=httpx.MockTransport(loom))
    answer = driver.send(ps.SEARCH, "q", {}, {"query": "stall"})
    assert sent == ["q", "q"] and answer.error_code == "EMBED_TIMEOUT"
