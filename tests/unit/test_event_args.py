"""agent_events.args projection: identifiers verbatim, free
text digested, everything else dropped, identity never duplicated, bounded,
never raises."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any

import pytest
from pydantic import AfterValidator, BaseModel, TypeAdapter

from server.core import request_work as rw
from server.identity.app import policy_gate
from server.identity.domain import policy_rules
from server.memory.domain.rerank_names import BUILTIN_OPENAI, BUILTIN_PICK
from server.observability import event_args
from server.observability.consumer import explicit_consumer
from server.observability.event_args import (
    IDENTIFIER_KEYS,
    IDENTITY_KEYS,
    TEXT_KEYS,
    UNPLACED_ROW_KEYS,
    coverage_columns,
    project_args,
    project_result,
    request_work_columns,
)
from server.operations.arguments import CARRIED_KEYS
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import BUILTIN_COHERE, BUILTIN_LOCAL, Settings
from server.settings.catalog import LOCAL_RERANK_MODELS, RERANK_NAME_RE


def _sha16(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class _Knobs(BaseModel):
    """A made-up input that declares a count and a flag."""

    top_k: int = 0
    pinned: bool = False


def test_identifiers_are_kept_verbatim_and_identity_is_not_duplicated():
    out = project_args(
        {
            "org": "acme",
            "namespace": "team",
            "agent": "bot",
            "user_id": "u",
            "session_id": "s",
            "run_id": "r",
            "memory_key": "prefs.editor",
            "memory_type": "preference",
            "top_k": 5,
            "pinned": True,
        },
        _Knobs,
    )
    assert out["memory_key"] == "prefs.editor"
    assert out["memory_type"] == "preference"
    assert out["top_k"] == "5"
    assert out["pinned"] == "true"
    assert not (set(out) & IDENTITY_KEYS), out
    assert "_sha256" in out


def test_the_position_a_continued_call_reads_from_is_kept():
    """A call that continues a cut reply is told from the call it continues by the
    position it names, its `reply_offset` and `reply_item_offset`, which a count of a
    read's calls skips; the digest it is sent with is not kept."""
    sent = {"source_uri": "doc://a", "reply_offset": 0, "reply_item_offset": 7}
    out = project_args({**sent, "reply_set": "a" * 32}, _input("knowledge.get"))
    assert (out["reply_offset"], out["reply_item_offset"]) == ("0", "7")
    assert "reply_set" not in out
    assert "reply_offset" not in project_args({"source_uri": "doc://a"}, None)


def test_free_text_is_digested_never_stored():
    value = "The user prefers vim keybindings and dark mode."
    out = project_args({"memory_key": "k", "value": value, "query": "vim"}, None)
    assert out["value"] == f"sha256:{_sha16(value)}/{len(value)}"
    assert out["query"] == f"sha256:{_sha16('vim')}/3"
    joined = json.dumps(out)
    assert "prefers vim" not in joined
    assert "dark mode" not in joined


def test_same_arguments_same_digest_regardless_of_key_order():
    a = project_args({"memory_key": "k", "value": "v", "org": "o"}, None)
    b = project_args({"org": "o", "value": "v", "memory_key": "k"}, None)
    assert a == b
    assert a["_sha256"] == b["_sha256"]
    # identity fields do not participate in the whole-call digest
    c = project_args({"memory_key": "k", "value": "v", "org": "other"}, None)
    assert c["_sha256"] == a["_sha256"]


def test_unknown_keys_and_nested_structures_are_dropped():
    out = project_args(
        {
            "memory_key": "k",
            "metadata": {"a": 1},
            "some_future_field": "x",
            "namespace_scope": {"mode": "all"},
        },
        None,
    )
    assert set(out) == {"_sha256", "memory_key"}


def test_lists_of_scalars_join_and_truncate():
    out = project_args({"tags": ["a", "b", "c"], "memory_ids": list(range(25))}, None)
    assert out["tags"] == "a,b,c"
    assert out["memory_ids"].endswith(",+5")
    assert out["memory_ids"].startswith("0,1,2,")


def test_long_identifier_is_clipped_and_digest_carries_text_length():
    long_key = "k" * 1000
    out = project_args({"memory_key": long_key, "content": long_key}, None)
    assert len(out["memory_key"]) == 200
    assert out["memory_key"].endswith("…")
    assert out["content"].endswith("/1000")


def test_dates_render_iso_and_messages_digest_as_json():
    when = datetime(2026, 9, 11, 20, 0, tzinfo=UTC)
    msgs = [{"role": "user", "content": "secret plans"}]
    out = project_args({"valid_at": when, "messages": msgs}, None)
    assert out["valid_at"] == when.isoformat()
    canon = json.dumps(msgs, sort_keys=True, separators=(",", ":"))
    assert out["messages"] == f"sha256:{_sha16(canon)}/{len(canon)}"
    assert "secret" not in json.dumps(out)


def test_a_capture_held_for_review_is_projected():
    """Fails when the ledger cannot tell a capture held for its writer's review from one
    served at once: the share of held captures is read from `args['proposed']`."""
    model = _input("memory.set_from_messages")
    held = project_args(
        {"session_id": "s1", "proposed": True, "messages": [{"content": "x"}]}, model
    )
    served = project_args({"session_id": "s1", "proposed": False}, model)
    assert (held["proposed"], served["proposed"]) == ("true", "false")


def test_garbage_input_never_raises():
    assert project_args(None, None) == {}
    assert project_args("not a dict", None) == {}
    assert project_args({}, None) == {}

    class Weird:
        def __str__(self):
            raise RuntimeError("boom")

    out = project_args({"memory_key": Weird(), "value": Weird()}, None)
    assert isinstance(out, dict)


def test_a_source_filter_is_stored_as_its_count_and_the_order_verbatim():
    """A search's sources and kinds are stored as how many it sent, never the names, and
    its order and date basis as sent: fails when a source name reaches the ledger."""
    out = project_args(
        {
            "query": "deploy",
            "sources": ["team-wiki", "runbooks"],
            "kinds": ["web"],
            "order": "recent",
            "date": "created",
        },
        _input("search.query"),
    )
    assert (out["sources"], out["kinds"]) == ("2", "1")
    assert (out["order"], out["date"]) == ("recent", "created")
    assert "team-wiki" not in json.dumps(out)
    assert "sources" not in project_args({"sources": "team-wiki"}, None)


def test_the_namespaces_a_search_names_are_stored_as_their_count():
    """Fails when a namespace a search named reaches the ledger: the caller may not read
    it, and a row that named it would tell that it was asked for."""
    out = project_args({"query": "deploy", "namespaces": ["team", "acme-private"]}, None)
    assert out["namespaces"] == "2"
    assert "acme-private" not in json.dumps(out)


def test_refs_to_exclude_are_stored_as_their_count_and_the_fold_switches_verbatim():
    """Fails when a memory key a search leaves out reaches the ledger, or whether copies
    fold is not recorded."""
    sent = {"exclude": ["prefs/editor", "doc:x"], "dedupe": False, "collapse_documents": True}
    out = project_args({"query": "deploy", **sent}, _input("search.query"))
    assert (out["exclude"], out["dedupe"], out["collapse_documents"]) == ("2", "false", "true")
    assert "prefs/editor" not in json.dumps(out)


def test_the_ranking_preferences_and_the_rewrite_switch_are_stored_as_sent():
    """Fails when a search's preferences or its rewrite switch, closed enums, are not
    recorded verbatim."""
    sent = {"query": "deploy", "prefer": ["recent", "current"], "rewrite": "on"}
    out = project_args(sent, _input("search.query"))
    assert (out["prefer"], out["rewrite"]) == ("recent,current", "on")


def test_the_copies_a_search_folded_are_counted_once():
    """Fails when the folds are not summed, or a search that folded none records a zero."""
    folded = {"same_text": 2, "replaced": 1}
    knowledge = project_result(
        {"results": [], "dedupe_collapsed": folded}, op_name="knowledge.search"
    )
    search = project_result(
        {"knowledge": {"results": [], "dedupe_collapsed": folded}}, op_name="search.query"
    )
    assert knowledge["out_dedupe_collapsed"] == search["out_dedupe_collapsed"] == "3"
    none = project_result({"knowledge": {"results": []}}, op_name="search.query")
    assert "out_dedupe_collapsed" not in none


def test_the_knowledge_leg_s_reranker_reaches_the_ledger():
    """Fails when a search does not record which reranker ordered its knowledge head or
    why it was skipped, or records a reranker for a leg that names none."""

    def answer(rerank: dict[str, Any] | None) -> dict[str, Any]:
        legs = [{"leg": "memory"}, {"leg": "knowledge", "rerank": rerank}]
        return {"knowledge": {"results": []}, "coverage": {"complete": True, "legs": legs}}

    skipped = {"endpoint": "fixture", "state": "skipped", "reason": "timeout", "words": "x"}
    for op in ("search.query", "knowledge.search"):
        out = project_result(answer(skipped), op_name=op)
        assert (out["out_rerank_endpoint"], out["out_rerank_state"]) == ("fixture", "skipped")
        assert out["out_rerank_reason"] == "timeout"
    applied = project_result(
        answer({"endpoint": "builtin:local", "state": "applied"}), op_name="search.query"
    )
    assert applied["out_rerank_state"] == "applied" and "out_rerank_reason" not in applied
    for result, op in ((answer(None), "search.query"), (answer(skipped), "memory.search")):
        assert not [k for k in project_result(result, op_name=op) if k.startswith("out_rerank")]


# Reranker names a search's field takes. A row holds the first five: at most 200
# characters, each a letter of either case, a digit or one of `._:/-`. The others have a
# space, a comma, 201 characters, a line break at the end or a letter outside ASCII.
_ROW_RERANKERS = (
    "none",
    "builtin:openai",
    "builtin:openai:Model-One",
    "builtin:cohere:model_two/v2.1:beta",
    "builtin:openai:" + "m" * 185,
)
_OTHER_RERANKERS = (
    "builtin:openai:doc://made-up/one doc://made-up/two",
    "builtin:cohere:plans,two",
    "builtin:openai:" + "m" * 186,
    "builtin:openai:model-one\n",
    "builtin:openai:mod\u00e8le-un",
)


def test_a_row_names_the_knowledge_leg_s_reranker_only_in_that_form():
    """Fails when the row of a search holds another `out_rerank_endpoint` than the name
    its knowledge leg states, whole, for a name of the form a row holds; holds one for a
    name of another form; or loses `out_rerank_state` or `out_rerank_reason` with it."""

    def answer(endpoint: str) -> dict[str, Any]:
        rerank = {"endpoint": endpoint, "state": "skipped", "reason": "timeout"}
        return {"coverage": {"complete": True, "legs": [{"leg": "knowledge", "rerank": rerank}]}}

    for op in ("search.query", "knowledge.search"):
        for name in ("", *_ROW_RERANKERS):
            out = project_result(answer(name), op_name=op)
            assert out["out_rerank_endpoint"] == name, (op, name)
        for name in _OTHER_RERANKERS:
            out = project_result(answer(name), op_name=op)
            assert "out_rerank_endpoint" not in out, (op, name)
            assert (out["out_rerank_state"], out["out_rerank_reason"]) == ("skipped", "timeout")


def test_bounded_entry_count():
    raw = {k: "x" for k in sorted(IDENTIFIER_KEYS)}
    raw.update({k: "y" for k in sorted(TEXT_KEYS)})
    out = project_args(raw, None)
    assert len(out) <= 32


def test_agent_event_row_carries_kind_and_args():
    from server.observability.events import AgentEvent

    e = AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s",
        operation="memory.set",
        request_id="r",
        latency_ms=1,
        success=True,
        kind="request",
        args={"memory_key": "k"},
    )
    row = e.to_row()
    assert row["kind"] == "request"
    assert row["args"] == {"memory_key": "k"}
    # a worker row defaults to no args and must declare itself
    w = AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="-",
        user_id="-",
        session_id="-",
        operation="worker.x",
        request_id="",
        latency_ms=1,
        success=True,
        kind="worker",
    )
    assert w.to_row()["args"] == {}
    assert w.to_row()["kind"] == "worker"


def test_retrieval_outcome_fields_project_as_out_identifiers():
    """The search outcome (abstain, its code, fallback legs,
    calibrated risk) lands on agent_events so the wild abstain rate is a
    GROUP BY, not a log grep."""
    from server.observability.event_args import project_result

    out = project_result(
        {
            "results": [{"memory_key": "m1"}],
            "abstain": True,
            "abstain_code": "below_threshold",
            "fallback_rounds_used": 1,
            "retrieval_risk": "abstain",
            "retrieval_confidence": 0.1234,
            "route_agreement": 0.5,
            "summary_hits": 2,
            "abstain_reason": "free text never stored",
        }
    )
    assert out["out_abstain"] == "true"
    assert out["out_abstain_code"] == "below_threshold"
    assert out["out_fallback_rounds_used"] == "1"
    assert out["out_retrieval_risk"] == "abstain"
    assert out["out_retrieval_confidence"] == "0.1234"
    assert out["out_summary_hits"] == "2"
    assert "out_abstain_reason" not in out
    assert "out_results" not in out


def test_ask_consistency_verdict_is_projected_onto_the_ledger() -> None:
    """The answer-vs-citation verdict rides agent_events.args as
    out_consistency / out_consistency_score; the note (free text) does not."""
    from server.observability.event_args import project_result

    out = project_result(
        {
            "consistency": "contradicted",
            "consistency_score": 0.12,
            "consistency_note": "contradicts [m1]: blue",
            "answer": "long text",
        }
    )
    assert out["out_consistency"] == "contradicted"
    assert out["out_consistency_score"] == "0.12"
    assert "out_consistency_note" not in out and "out_answer" not in out


def test_every_memory_ask_identifier_key_reaches_the_row() -> None:
    """The result budget must hold every identifier key memory.ask returns; a
    shared cap below the key count would silently drop `out_source`,
    `out_summary_hits` and `out_timeline_rows`."""
    from server.memory.api.models_ask import MemoryAskOutput
    from server.observability.event_args import (
        _MAX_RESULT_ENTRIES,
        IDENTIFIER_KEYS,
        IDENTITY_KEYS,
        project_result,
    )

    keys = [
        k for k in MemoryAskOutput.model_fields if k in IDENTIFIER_KEYS and k not in IDENTITY_KEYS
    ]
    assert len(keys) <= _MAX_RESULT_ENTRIES - 8, "leave headroom for the next decision's key"
    out = MemoryAskOutput(answer="a", source="synthesized", route_reason="weak_top_hit")
    projected = project_result(out)
    assert (
        projected["out_source"] == "synthesized" and projected["out_route_reason"] == "weak_top_hit"
    )
    assert "out_timeline_rows" in projected and "out_summary_hits" in projected


def test_a_sectioned_search_records_its_hits_across_sections() -> None:
    from server.memory.api.models_loom_search import SearchOutput
    from server.observability.event_args import project_result
    from tests.unit._search_plan import SEARCHED

    answered = SearchOutput(
        memory={"results": [{"memory_key": "a"}, {"memory_key": "b"}]},
        knowledge={"results": [{"source_uri": "doc.md"}]},
        conversations={"error": "timeout", "results": []},
        coverage=SEARCHED,
    )
    assert project_result(answered)["out_section_hits"] == "3"
    empty = SearchOutput(memory={"results": []}, coverage=SEARCHED)
    assert project_result(empty)["out_section_hits"] == "0"
    # An abstaining memory section keeps its hits as evidence, not as an answer; the
    # profile section answers nearly any query by meaning, so it is not counted.
    abstained = SearchOutput(
        memory={"abstain": True, "results": [{"memory_key": "a"}]},
        profile={"results": [{"label": "role"}]},
        tracker={"verdict": "duplicate", "results": [{"number": 7}]},
        coverage=SEARCHED,
    )
    # The duplicate-check verdict answers whether a defect is filed, not a recall.
    assert project_result(abstained)["out_section_hits"] == "0"
    # A result with no sections records nothing.
    assert "out_section_hits" not in project_result({"results": [1, 2]})


def test_an_assistant_op_records_how_many_rows_it_found() -> None:
    from server.observability.event_args import project_result

    hits = {"results": [{"memory_key": "a"}, {"memory_key": "b"}]}
    assert project_result(hits, op_name="memory.search")["out_hits"] == "2"
    assert project_result({"entries": []}, op_name="memory.list")["out_hits"] == "0"
    # An abstention found nothing, whatever weak hits it keeps.
    abstained = {"abstain": True, "results": [{"memory_key": "a"}]}
    assert project_result(abstained, op_name="memory.ask")["out_hits"] == "0"
    # Other ops, and a call with no op name, carry none.
    assert "out_hits" not in project_result(hits, op_name="memory.bulk_get")
    assert "out_hits" not in project_result(hits)
    # An inspection finds the subject's own and read rows, nested in their views.
    inspected = {"own": {"newest": [{"memory_key": "a"}], "total": 4}, "others": {"newest": []}}
    assert project_result(inspected, op_name="memory.inspect")["out_hits"] == "1"
    empty = {"own": {"newest": [], "total": 0}, "others": {"newest": []}}
    assert project_result(empty, op_name="memory.inspect")["out_hits"] == "0"
    # A presence answer finds only where the symbol is present.
    absent = {"definitions": [], "presence": [{"verdict": "absent"}, {"verdict": "unknown"}]}
    assert project_result(absent, op_name="code.symbol")["out_hits"] == "0"
    present = {"definitions": [], "presence": [{"verdict": "present"}, {"verdict": "absent"}]}
    assert project_result(present, op_name="code.symbol")["out_hits"] == "1"
    # Only the presence answer is read by verdict: another list counts every row.
    findings = {"findings": [{"verdict": "absent"}, {"verdict": "ok"}]}
    assert project_result(findings, op_name="namespace.audit")["out_hits"] == "2"
    # A get's miss is its found flag, kept as it was.
    miss = project_result({"found": False, "tags": []}, op_name="memory.get")
    assert miss["out_found"] == "false" and "out_hits" not in miss


def test_code_rank_keeps_the_requested_method_separate_from_observed_work() -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.observability.event_args import _CODE_RANK_COUNTS, _SESSION_RANK_COUNTS

    def requested(method: Any) -> str | None:
        return project_args({"connectivity": method}, CodeSearchInput).get("connectivity")

    assert requested("weighted") == "weighted"
    assert requested("src/private") is None and requested({"path": "secret"}) is None
    assert "connectivity" not in project_args({"connectivity": "support"}, None)
    work = {
        "connectivity_support": 1,
        "connectivity_candidates": 3,
        "focus_paths": 0,
        "delivered_ranges": 2,
        "overlap_swaps": 0,
        "connectivity_secret": 8,
        "path": "secret",
    }
    answer = {"retrieval_work": work}
    projected = project_result(answer, op_name="code.search", names=False)
    assert projected["out_code_rank"] == (
        "connectivity_candidates=3,connectivity_support=1,observed=1"
    )
    assert projected["out_session_rank"] == ("delivered_ranges=2,focus_paths=0,overlap_swaps=0")
    assert "out_code_rank" not in project_result(answer, op_name="memory.search")
    all_counts = dict.fromkeys((*_CODE_RANK_COUNTS, *_SESSION_RANK_COUNTS), 2**32 - 1)
    packed = project_result({"retrieval_work": all_counts}, op_name="code.search")
    assert len(packed["out_code_rank"].split(",")) == len(_CODE_RANK_COUNTS) + 1
    assert len(packed["out_session_rank"].split(",")) == len(_SESSION_RANK_COUNTS)


def test_code_rank_never_turns_missing_or_malformed_work_into_a_skip() -> None:
    def packed(work: Any) -> str | None:
        return project_result({"retrieval_work": work}, op_name="code.search").get("out_code_rank")

    assert packed({}) == "observed=1"
    assert packed(None) is None
    assert packed({"connectivity_partial": 1}) == "connectivity_partial=1,observed=1"
    for value in (True, 1.2, -1, 2**32, "path", ["file"]):
        assert packed({"connectivity_edges": value, "connectivity_support": 1}) is None


def test_a_read_records_what_it_served_whatever_it_abstained_on() -> None:
    from server.memory.api.models_loom_search import SearchOutput
    from server.observability.event_args import project_result
    from tests.unit._search_plan import SEARCHED

    # An abstention keeps its hits in the answer: none found, two served.
    abstained = project_result(
        {"abstain": True, "results": [{"memory_key": "a"}, {"memory_key": "b"}]},
        op_name="memory.search",
    )
    assert (abstained["out_hits"], abstained["out_served_n"]) == ("0", "2")
    for op in ("memory.ask", "knowledge.search", "code.search"):
        served = project_result({"abstain": True, "results": [{}, {}, {}]}, op_name=op)
        assert served["out_served_n"] == "3", op
    listed = project_result({"entries": []}, op_name="memory.list")
    assert listed["out_served_n"] == "0"
    # A sectioned search serves every section's hits, each abstaining or not, its profile
    # sections among them, where `out_section_hits` counts the recall sections that answered.
    sectioned = SearchOutput(
        memory={"abstain": True, "results": [{"memory_key": "a"}]},
        knowledge={"abstain": True, "results": [{"source_uri": "doc.md"}]},
        profile={"results": [{"label": "role"}]},
        conversations={"results": []},
        coverage=SEARCHED,
    )
    projected = project_result(sectioned, op_name="search.query")
    assert (projected["out_section_hits"], projected["out_served_n"]) == ("0", "3")
    # A read of several documents serves those it found; one of a document keeps its flag.
    items = [{"found": True}, {"found": False}, {"found": None, "deferred": True}]
    several = project_result({"found": True, "items": items}, op_name="knowledge.get")
    assert (several["out_found"], several["out_served_n"]) == ("true", "1")
    assert "out_served_n" not in project_result({"found": True}, op_name="knowledge.get")
    # A count only; an op that serves no such list, or a write's `found`, records none.
    assert abstained["out_served_n"].isdigit()
    assert "out_served_n" not in project_result({"found": True}, op_name="memory.delete")
    assert "out_served_n" not in project_result({"results": [{}]}, op_name="memory.bulk_get")


def test_a_read_counts_the_items_its_reply_carried() -> None:
    from server.observability.event_args import project_result

    # `carried` names the answer's items a cut reply, or a continued page, carried.
    entries = {"entries": [{"memory_key": f"k{i}"} for i in range(200)]}
    cut = project_result(entries, op_name="memory.list", carried={"entries": (0, 60, 200)})
    page = project_result(entries, op_name="memory.list", carried={"entries": (60, 120, 200)})
    assert (cut["out_served_n"], page["out_served_n"]) == ("60", "60")
    # `out_hits` counts the handler's answer either way.
    assert cut["out_hits"] == page["out_hits"] == "200"
    sections = {
        "memory": {"results": [{}, {}, {}], "abstain": False},
        "knowledge": {"results": [{}, {}], "abstain": True},
        "conversations": {"results": [{}]},
    }
    carried = {"memory.results": (0, 3, 3), "knowledge.results": (0, 1, 2)}
    sectioned = project_result(sections, op_name="search.query", carried=carried)
    # A list the page served nothing of counts 0.
    later = project_result(
        sections,
        op_name="search.query",
        carried={"memory.results": (3, 3, 3), "knowledge.results": (1, 2, 2)},
    )
    assert (sectioned["out_served_n"], later["out_served_n"]) == ("5", "2")
    items = {"found": True, "items": [{"found": True}, {"found": False}, {"found": True}]}
    several = project_result(items, op_name="knowledge.get", carried={"items": (0, 2, 3)})
    assert several["out_served_n"] == "1"
    # A search whose recall sections are empty still carried its live sources' rows, its
    # tracker's records and its profile sections: a count, never a 0 that reads as an
    # empty read.
    elsewhere = {
        "memory": {"results": []},
        "knowledge": {"results": []},
        "profile": {"results": [{}]},
        "tracker": {"results": [{}], "closest": [{}], "nearest": [{}, {}], "signals": ["s"]},
        "live": {"live": True, "results": [], "op_results": [{}, {}]},
    }
    projected = project_result(elsewhere, op_name="search.query")
    assert (projected["out_section_hits"], projected["out_served_n"]) == ("0", "7")
    # An empty index, and three hits of the asker's live sources.
    live = {"results": [], "live": {"results": [{}, {}, {}], "sources": [{}]}}
    knowledge = project_result(live, op_name="knowledge.search")
    assert (knowledge["out_hits"], knowledge["out_served_n"]) == ("0", "3")
    cut = project_result(live, op_name="knowledge.search", carried={"live.results": (0, 2, 3)})
    assert cut["out_served_n"] == "2"


def test_a_memory_search_counts_the_hits_of_the_namespaces_its_caller_took_up() -> None:
    from server.observability.event_args import project_result

    # Under `namespace_scope: "taken_up"` the home namespace can answer nothing while the
    # taken-up namespaces answer: the reply carried those hits.
    hit = {"memory_key": "a", "namespace": "other", "author": "b"}
    taken_up = {"results": [], "taken_up_results": [hit, {**hit, "memory_key": "b"}]}
    assert project_result(taken_up, op_name="memory.search")["out_served_n"] == "2"
    both = {"results": [{"memory_key": "c"}], "taken_up_results": [{"memory_key": "a"}]}
    assert project_result(both, op_name="memory.search")["out_served_n"] == "2"
    # The fit cuts `results` alone, so a cut reply carries every taken-up hit.
    cut = project_result(both, op_name="memory.search", carried={"results": (0, 0, 1)})
    assert cut["out_served_n"] == "1"


def test_a_count_of_finds_reads_0_for_an_answer_of_rows_that_are_no_find() -> None:
    from server.observability.event_args import project_result

    def served(op: str, answer: dict[str, object]) -> str:
        return project_result(answer, op_name=op)["out_served_n"]

    # Fuzzy candidates, and presence verdicts that are not `present`, are no find.
    assert served("code.symbol", {"definitions": [], "candidates": [{"name": "f"}]}) == "0"
    assert served("code.symbol", {"presence": [{"verdict": "absent"}]}) == "0"
    assert served("code.symbol", {"presence": [{"verdict": "present"}]}) == "1"
    # A report's clean check, a finding that flagged no row, is no find.
    clean = {"healthy": True, "findings": [{"code": "a", "count": 0}, {"code": "b", "count": 0}]}
    for op in ("namespace.validate", "namespace.audit"):
        assert served(op, clean) == "0", op
        flagged = {"findings": [{"code": "a", "count": 0}, {"code": "b", "count": 4}]}
        assert served(op, flagged) == "1", op
        # `out_hits`, which the support label reads, still counts every finding.
        assert project_result(clean, op_name=op)["out_hits"] == "2", op


def test_a_worklist_counts_the_rows_it_listed_and_a_taxonomy_its_tags_and_entities() -> None:
    from server.observability.event_args import project_result

    def read(op: str, answer: dict[str, object]) -> dict[str, str]:
        return project_result(answer, op_name=op)

    # The rows a worklist lists count, memory rows and other things alike, never its kinds.
    kinds = [{"kind": "stale", "total": 30}, {"kind": "upstream_changed", "total": 3}]
    listed = {"kinds": kinds, "items": [{"memory_key": "a"}] * 30, "entries": [{}] * 3}
    assert read("namespace.worklist", listed)["out_served_n"] == "33"
    # A call that names no kind, or asks for counts alone, lists no row: 0, whatever waits.
    totals = read("namespace.worklist", {"kinds": kinds, "items": [], "entries": []})
    assert (totals["out_hits"], totals["out_served_n"]) == ("2", "0")
    # A worklist's `items` are rows, not documents a read found.
    assert read("namespace.worklist", {"items": [{"found": False}]})["out_served_n"] == "1"
    taxonomy = {"tags": [{}, {}], "entities": [{}], "memory_types": [{}], "communities": [{}]}
    assert read("namespace.taxonomy", taxonomy)["out_served_n"] == "3"
    # A summary is counts: it records none, and its row reads NULL.
    summary = {"type_counts": [{"memory_type": "fact", "count": 4}], "top_entities": [{}]}
    assert "out_served_n" not in read("namespace.summary", summary)


def test_a_live_request_finds_only_the_calls_that_answered_rows() -> None:
    from server.observability.event_args import project_result

    calls = [
        {"status": "ok", "row_count": 3},
        {"status": "partial", "row_count": 1},
        {"status": "ok", "row_count": 0},
        {"status": "rate_limited", "row_count": 2},
    ]
    projected = project_result({"calls": calls}, op_name="live.query")
    assert projected["out_hits"] == projected["out_served_n"] == "2"
    refused = {"calls": [{"status": "refused", "row_count": None}]}
    assert project_result(refused, op_name="live.query")["out_hits"] == "0"


def test_a_worklist_answer_is_a_find_only_when_a_kind_holds_a_waiting_thing() -> None:
    from server.observability.event_args import project_result

    def hits(totals: list[int], **more: object) -> str:
        kinds = [{"kind": f"k{n}", "total": total} for n, total in enumerate(totals)]
        answer = {"kinds": kinds, "items": [], "entries": [], **more}
        return project_result(answer, op_name="namespace.worklist")["out_hits"]

    # A call that names no kind lists no row: the totals say whether anything waits.
    assert hits([3, 0, 1]) == "2"
    assert hits([0, 0, 0]) == "0"
    # A kind that was not read has no total and is no find.
    withheld = [{"kind": "review", "cause": "role", "listing_role": "admin", "code": ""}]
    assert hits([0, 0], not_listed=withheld) == "0"
    # A kind's row that carries no total is no find.
    answer = {"kinds": [{"kind": "conflict"}, {"kind": "proposal", "total": 0}]}
    assert project_result(answer, op_name="namespace.worklist")["out_hits"] == "0"


def test_an_outcome_records_whether_its_label_landed() -> None:
    from server.memory.api.models_temporal import MemoryOutcomeOutput
    from server.observability.event_args import project_result

    landed = MemoryOutcomeOutput(recorded=True, evidence_count_after=1)
    missed = MemoryOutcomeOutput(recorded=False, evidence_count_after=0)
    assert project_result(landed)["out_recorded"] == "true"
    assert project_result(missed)["out_recorded"] == "false"


def _citation_check_args(quote: str = "keeps every pinned row") -> dict:
    return {
        "org": "acme",
        "namespace": "kb",
        "citations": [{"ref": {"key": "runbooks/retention.md", "version": 3}, "quote": quote}],
    }


def test_a_citation_check_records_its_verdict_and_reason_counts() -> None:
    """The verdict mix of a deployment is a query on the ledger: both maps are on the
    row as `name=count` pairs, largest first, and an empty one is left off."""
    from server.knowledge.api.models_citations import CitationAnswer, KnowledgeCitationsCheckOutput
    from server.observability.event_args import project_result

    out = KnowledgeCitationsCheckOutput(
        citations=[
            CitationAnswer(verdict="found", recheck="0:12:" + "a" * 64, text_sha256="b" * 64),
            CitationAnswer(verdict="unchecked", reason="superseded"),
            CitationAnswer(verdict="unchecked", reason="missing"),
            CitationAnswer(verdict="unchecked", reason="superseded"),
        ],
        verdict_counts={"found": 1, "not_in_cited_revision": 0, "unchecked": 3},
        reason_counts={"superseded": 2, "missing": 1},
        note="n",
        state_counts={"resolved": 1, "unresolved": 1, "stale": 2, "quote_not_found": 0},
    )
    assert project_result(out, op_name="knowledge.citations.check") == {
        "out_verdict_counts": "unchecked=3,found=1,not_in_cited_revision=0",
        "out_reason_counts": "superseded=2,missing=1",
        "out_state_counts": "stale=2,resolved=1,unresolved=1,quote_not_found=0",
    }
    all_found = out.model_copy(update={"reason_counts": {}})
    assert "out_reason_counts" not in project_result(all_found)
    # The counts are kept on a row no check placed in a namespace too.
    assert "out_state_counts" in project_result(out, names=False)


def test_a_draft_check_keeps_its_counts_and_no_address() -> None:
    """A draft is digested, and the citations found in it are not on the row: only the
    counts of their states and reasons are."""
    from server.knowledge.api.models_citations import (
        KnowledgeCitationsCheckInput,
        KnowledgeCitationsCheckOutput,
        TextCitation,
    )
    from server.observability.event_args import project_result

    raw = {"org": "acme", "namespace": "kb", "text": "See https://example.com/secret-page"}
    row = project_args(raw, KnowledgeCitationsCheckInput)
    assert row["text"].startswith("sha256:") and "secret" not in json.dumps(row)
    cited = TextCitation(
        kind="link", start=4, end=35, ref="https://example.com/secret-page", state="resolved"
    )
    out = KnowledgeCitationsCheckOutput(
        citations=[],
        verdict_counts={"found": 0, "not_in_cited_revision": 0, "unchecked": 0},
        note="n",
        state_counts={"resolved": 1, "unresolved": 0, "stale": 0, "quote_not_found": 0},
        text_citations=[cited],
    )
    projected = project_result(out, op_name="knowledge.citations.check")
    assert projected["out_state_counts"] == "resolved=1,quote_not_found=0,stale=0,unresolved=0"
    assert "secret" not in json.dumps(projected)


def test_instructions_plan_offer_args_kept() -> None:
    """A plan's ledger row says whether it only counted rules and when the plugin last
    printed the offer, so offer → plan conversion is one query; the files, the remote
    URL and the target stay off the row."""
    out = project_args(
        {
            "org": "o",
            "count_only": True,
            "offer_shown_at": 1765500000,
            "files": [{"path": "AGENTS.md", "text": "PGPASSWORD=x"}],
            "repo": "https://u:t@github.com/o/r.git",
            "target_path": "AGENTS.md",
            "limit": 10,
        },
        _input("memory.instructions_plan"),
    )
    assert out["count_only"] == "true"
    assert out["offer_shown_at"] == "1765500000"
    assert not {"files", "repo", "target_path", "org"} & set(out), out


def test_a_citation_checks_quotes_are_digested_never_stored() -> None:
    raw = _citation_check_args()
    row = project_args(raw, None)
    payload = json.dumps(raw["citations"], sort_keys=True, separators=(",", ":"))
    assert row["citations"] == f"sha256:{_sha16(payload)}/{len(payload)}"
    assert "pinned" not in json.dumps(row)


def test_a_restricted_namespace_drops_the_citations_before_the_digest() -> None:
    """In a restricted namespace the quotes are removed before the row's digest is
    taken, so neither a `citations` entry nor `_sha256` covers them."""
    import server.identity.app.namespace_classification as nc
    from server.observability.event_args import redact_args

    nc.reset()
    nc._cache["acme"] = (1e12, frozenset({"kb"}))
    try:
        rows = [
            project_args(redact_args(_citation_check_args(quote), "acme", "kb"), None)
            for quote in ("keeps every pinned row", "another quote entirely")
        ]
    finally:
        nc.reset()
    assert all("citations" not in row for row in rows)
    assert rows[0]["_sha256"] == rows[1]["_sha256"]
    assert rows[0]["_sha256"] != project_args(_citation_check_args(), None)["_sha256"]


# --- the size of a context pack on its event row ---------------------------------------


def _pack(tokens: int, sizes: dict[str, int]) -> Any:
    from server.memory.api.models_context import ContextBlock, ContextPackOutput

    blocks = [
        ContextBlock(
            label=f"recall.{name}",
            section=name,
            rendered="the section body",
            tokens_estimate=size,
            citations=[f"memory:home/{name}"],
        )
        for name, size in sizes.items()
    ]
    return ContextPackOutput(
        rendered="the section body",
        sections=dict.fromkeys(sizes, "the section body"),
        blocks=blocks,
        section_count=len(blocks),
        token_budget=1200,
        tokens_estimate=tokens,
    )


def test_a_pack_result_projects_its_tokens_and_sections() -> None:
    """Fails when `out_pack_tokens` differs from the answer's `tokens_estimate`, when a
    section's own estimate is missing from `out_pack_sections`, or when the row holds a
    section's text or citation."""
    from server.observability.event_args import project_result

    out = project_result(
        _pack(910, {"memories": 310, "other_namespaces": 400, "decisions": 200}),
        op_name="context.pack",
    )
    assert out["out_pack_tokens"] == "910"
    assert out["out_pack_sections"] == "other_namespaces=400,memories=310,decisions=200"
    stored = json.dumps(out)
    assert "the section body" not in stored and "memory:home" not in stored


def test_sections_are_packed_largest_first_and_bounded() -> None:
    """Fails when the sections are not ordered by size and then by name, or the packed
    text of every default section at five digits each is cut at 400 characters."""
    from server.memory.domain.context_layout import _DEFAULT_SECTION_ORDER
    from server.observability.event_args import project_result

    sizes = {name: 10_000 + (n % 3) for n, name in enumerate(_DEFAULT_SECTION_ORDER)}
    packed = project_result(_pack(99_999, sizes), op_name="context.pack")["out_pack_sections"]
    assert not packed.endswith("…")
    ordered = sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0]))
    assert packed == ",".join(f"{name}={size}" for name, size in ordered)


def test_a_marked_row_keeps_neither_key() -> None:
    """Fails when a row marked private keeps the pack's size or its section names."""
    from server.observability.event_args import marked_request_args

    args = {"out_pack_tokens": "910", "out_pack_sections": "memories=310", "out_ch_statements": "4"}
    assert marked_request_args(args) == {"out_ch_statements": "4"}


def test_a_locate_answer_projects_its_entry_count_and_states() -> None:
    """Fails when `out_entries` is not the number of entries answered, when `out_states`
    leaves out a match's state, a match answered by its listing state alone (`listing`) or
    an entry that names nothing (`unrecognised`), or when the row holds a link, an address
    or a keep-out entry's id."""
    from server.knowledge.api.models_source_locate import (
        KnowledgeSourceLocateEntry,
        KnowledgeSourceLocateHolder,
        KnowledgeSourceLocateMatch,
        KnowledgeSourceLocateOutput,
        KnowledgeSourceLocateUnrecognised,
    )
    from server.observability.event_args import project_result

    held = KnowledgeSourceLocateHolder(entry_id="sx_1", created_at="2026-03-04", whole=True)
    answer = KnowledgeSourceLocateOutput(
        entries=[
            KnowledgeSourceLocateEntry(
                entry="https://example.com/a",
                matches=[
                    KnowledgeSourceLocateMatch(state="indexed", address="notion:a"),
                    KnowledgeSourceLocateMatch(
                        state="excluded", address="notion:b", reason="person", holders=[held]
                    ),
                    KnowledgeSourceLocateMatch(source="drive", listing_state="fresh"),
                ],
            ),
            KnowledgeSourceLocateEntry(
                entry="https://example.com/b",
                matches=[],
                unrecognised=KnowledgeSourceLocateUnrecognised(
                    message="link not recognised", kinds_not_reading=[]
                ),
            ),
            KnowledgeSourceLocateEntry(
                entry="notion:c", matches=[KnowledgeSourceLocateMatch(state="indexed")]
            ),
        ]
    )
    out = project_result(answer, op_name="knowledge.source.locate")
    assert out["out_entries"] == "3"
    assert out["out_states"] == "indexed=2,excluded=1,listing=1,unrecognised=1"
    stored = json.dumps(out)
    for trace in ("example.com", "notion:", "sx_1", "drive"):
        assert trace not in stored, trace
    assert "out_states" not in project_result(answer, op_name="knowledge.source.list")


def test_another_ops_result_is_unchanged() -> None:
    """Fails when the result of another op that answers a `tokens_estimate` gains a key."""
    from server.observability.event_args import project_result

    pack = _pack(910, {"memories": 310})
    for op_name in ("memory.for_file", "code.context_pack", ""):
        out = project_result(pack, op_name=op_name)
        assert "out_pack_tokens" not in out and "out_pack_sections" not in out, op_name


def test_a_result_with_no_sections_still_records_the_event() -> None:
    """Fails when a pack whose `blocks` is empty, absent or of another shape raises in
    the projection, loses `out_pack_tokens` or the rest of the row, or writes a sections
    key; and when a size that is no count is written."""
    from server.observability.event_args import project_result

    base = _pack(42, {}).model_dump()
    absent = {k: v for k, v in base.items() if k != "blocks"}
    odd = [{**base, "blocks": "memories"}, {**base, "blocks": [7, {"section": 3}, None]}]
    for result in (base, absent, *odd):
        out = project_result(result, op_name="context.pack")
        assert out["out_pack_tokens"] == "42", result.get("blocks")
        assert "out_pack_sections" not in out
        assert out["out_token_budget"] == "1200"
    for size in (True, -1, "910", None):
        result = {**_pack(0, {"memories": 310}).model_dump(), "tokens_estimate": size}
        out = project_result(result, op_name="context.pack")
        assert "out_pack_tokens" not in out, size
        assert out["out_pack_sections"] == "memories=310"


def test_write_guard_is_projected() -> None:
    """Fails when a knowledge write's ledger row loses its guard or what it did: the share
    of guarded writes and of their conflicts is read from these keys."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertOutput
    from server.knowledge.domain.write_outcome import DocumentCurrent
    from server.observability.event_args import project_result

    sent = {"source_uri": "docs/a.md", "expected_revision": 6, "content": "x"}
    args = project_args(sent, _input("knowledge.upsert"))
    assert (args["source_uri"], args["expected_revision"]) == ("docs/a.md", "6")
    current = DocumentCurrent(revision=7, content_sha256="s", actor="human:dana", written_at=None)
    answer = KnowledgeUpsertOutput(
        doc_id="d",
        chunks_created=0,
        chunks_superseded=0,
        embedding_model="m",
        embedding_dim=4,
        outcome="conflict",
        revision=7,
        written=False,
        conflict=True,
        current=current,
        note="Not written.",
    )
    out = project_result(answer)
    assert (out["out_outcome"], out["out_written"], out["out_conflict"]) == (
        "conflict",
        "false",
        "true",
    )


def _lowered(uri: str, section_key: str | None, chunk: int = 0) -> tuple[str, str, int]:
    """Note a render's hit of `uri` in `docs`, lowered for a mark on `section_key`."""
    served = ("docs", uri, chunk)
    rw.note_lowered_hit(served, ("docs", uri), section_key)
    return served


def test_marked_sections_reach_the_ledger() -> None:
    """The knowledge hits a reply served lower for an open mark are named on its row,
    each once and at most ten; a comma in an address splits no entry and a long address
    keeps its section key."""
    bag = rw.begin()
    served = [_lowered("doc://a,b.md", "k"), _lowered("doc://" + "x" * 300, "kx")]
    served += [_lowered(f"doc://guide-{i}.md", f"k{i}") for i in range(12)]
    rw.note_served_hits([*served, _lowered("doc://guide-0.md", "k0", chunk=1)])
    marked = json.loads(request_work_columns(bag)["out_marked_sections"])
    assert marked == [
        "docs|doc://a,b.md#k",
        "docs|doc://" + "x" * 154 + "#kx",
        *(f"docs|doc://guide-{i}.md#k{i}" for i in range(8)),
    ]


def test_only_the_hits_a_reply_serves_reach_the_ledger() -> None:
    """Fails when a render's lowered hit is named though the reply dropped it, or though
    the render that served it ranked it as fresh."""
    bag = rw.begin()
    kept = _lowered("doc://kept.md", "k")
    _lowered("doc://dropped.md", "k")  # trimmed from the reply
    renewed = _lowered("doc://renewed.md", "k")
    _lowered("doc://renewed.md", None)  # the render the reply serves found no open mark
    rw.note_served_hits([kept, renewed])
    assert json.loads(request_work_columns(bag)["out_marked_sections"]) == ["docs|doc://kept.md#k"]
    bag = rw.begin()
    _lowered("doc://unserved.md", "k")
    assert "out_marked_sections" not in request_work_columns(bag)


def test_a_vector_leg_that_read_a_scan_for_a_cold_graph_reaches_the_ledger() -> None:
    """Each reason once, comma-joined; a request with none names nothing, and a note
    outside a request is dropped."""
    bag = rw.begin()
    assert "out_vector_fallback" not in request_work_columns(bag)
    rw.note_vector_fallback("cold")
    rw.note_vector_fallback("cold")
    rw.note_vector_fallback("")
    assert request_work_columns(bag)["out_vector_fallback"] == "cold"
    for reason in ("a", "b", "c", "d"):
        rw.note_vector_fallback(reason)
    assert request_work_columns(bag)["out_vector_fallback"] == "cold,a,b,c"


def test_the_words_a_content_searchs_lexical_plan_dropped_reach_the_ledger() -> None:
    """Their count and the limit that bound first; a request that dropped none names
    neither, a later plan replaces an earlier one's note, one that drops none too, and a
    note outside a request is dropped."""
    rw.note_lexical_words_dropped(3, "ast")
    bag = rw.begin()
    rw.note_lexical_words_dropped(0, "")
    assert not any(k.startswith("out_lexical_words") for k in request_work_columns(bag))
    rw.note_lexical_words_dropped(12, "value")
    columns = request_work_columns(bag)
    assert (columns["out_lexical_words_dropped"], columns["out_lexical_words_limit"]) == (
        "12",
        "value",
    )
    rw.note_lexical_words_dropped(0, "")
    assert not any(k.startswith("out_lexical_words") for k in request_work_columns(bag))


def test_the_ledger_names_how_an_idempotency_key_answered_the_call() -> None:
    from server.core import idempotency

    bag = rw.begin()
    assert "out_idempotent_replay" not in request_work_columns(bag)
    idempotency.note("memory.update", "conflict")  # counted, not an answer the row names
    assert "out_idempotent_replay" not in request_work_columns(bag)
    idempotency.note("memory.update", "committed")
    assert request_work_columns(bag)["out_idempotent_replay"] == "committed"


def test_the_vector_legs_reach_the_ledger_whole_and_bounded() -> None:
    """At most 32 legs a row, each with its would-skip reason, the legs past the
    character bound left out whole, and never a mirror's."""
    bag = rw.begin()
    assert "out_vector_legs" not in request_work_columns(bag)
    rw.note_vector_leg("acl-0123456789abcdef01234567", "documents", "", "codes_first", None, None)
    rw.note_vector_leg("docs", "documents", "", "codes_first", None, "filtered")
    rw.note_vector_leg("team", "memory", "private", "hnsw", None, None, leg_stage="conflict")
    legs = json.loads(request_work_columns(bag)["out_vector_legs"])
    assert legs == [
        "docs|documents||codes_first|-|filtered|search",
        "team|memory|private|hnsw|-|-|conflict",
    ]
    bag = rw.begin()
    for i in range(40):
        rw.note_vector_leg(f"ns-{i}", "documents", "", "exact", "filtered", "filtered")
    legs = json.loads(request_work_columns(bag)["out_vector_legs"])
    assert len(bag.vector_legs) == 32 and legs == bag.vector_legs[: len(legs)]
    bag = rw.begin()
    for i in range(32):
        rw.note_vector_leg("n" * 100 + str(i), "documents", "", "exact", None, None)
    packed = request_work_columns(bag)["out_vector_legs"]
    assert len(packed) <= 2048 and 0 < len(json.loads(packed)) < 32


def test_a_withheld_or_mirror_marked_row_keeps_its_vector_legs() -> None:
    """The threshold watch counts the reads of a request that touched a labelled row or
    read a mirror: a shadow's leg is named by its target's `derived` scope, and the
    private projections keep each leg of the noted shape and none naming a reserved
    namespace."""
    from server.observability import ledger
    from server.observability.event_args import marked_request_args, private_work_columns

    bag = rw.begin()
    rw.note_vector_leg("docs", "documents", "", "hnsw", None, "permission")
    rw.note_vector_leg("docs~derived", "documents", "", "codes_first", None, None)
    rw.note_vector_leg("team", "memory", "private", "hnsw", None, None, leg_stage="conflict")
    legs = [
        "docs|documents||hnsw|-|permission|search",
        "docs|documents|derived|codes_first|-|-|search",
        "team|memory|private|hnsw|-|-|conflict",
    ]
    assert bag.vector_legs == legs
    withheld: dict[str, str] = {}
    ledger._add_request_work(withheld, withheld=True)
    assert json.loads(withheld["out_vector_legs"]) == legs
    assert json.loads(marked_request_args(withheld)["out_vector_legs"]) == legs
    odd = [
        "acl-0123456789abcdef01234567|documents||codes_first|-|-|search",
        "crs-0123456789abcdef01234567|code||codes_first|-|-|search",
        "docs~derived|documents||codes_first|-|-|search",
        "docs|documents|doc://a#1|codes_first|-|-|search",
        "docs|documents||codes_first|-|-",
    ]
    columns = {"out_vector_legs": json.dumps([*odd, legs[0]])}
    assert json.loads(private_work_columns(columns)["out_vector_legs"]) == [legs[0]]
    assert "out_vector_legs" not in marked_request_args({"out_vector_legs": json.dumps(odd)})
    assert "out_vector_legs" not in marked_request_args({"out_vector_legs": "not json"})


def test_a_withheld_or_mirror_marked_row_keeps_its_stage_timings() -> None:
    """The threshold watch reads the `conflict` stage of a memory.set that touched a
    labelled row: a withheld row keeps the stages its handler marked, and the private
    projections keep each stage of the packed shape and drop any other."""
    from server.observability import ledger
    from server.observability.event_args import marked_request_args

    bag = rw.begin()
    bag.stage_ms.update(embed=40.2, conflict=250.0)
    withheld: dict[str, str] = {}
    ledger._add_request_work(withheld, withheld=True)
    assert withheld["out_stage_ms"] == "conflict=250,embed=40"
    assert "out_stage_top" not in withheld and "out_stage_total_ms" not in withheld
    packed = "conflict=250,Doc://a=9,embed=40,lexical=x,=3,vector=12"
    assert marked_request_args({"out_stage_ms": packed}) == {
        "out_stage_ms": "conflict=250,embed=40,vector=12"
    }
    assert "out_stage_ms" not in marked_request_args({"out_stage_ms": "doc://a#1=5"})


def test_a_search_answer_puts_its_coverage_on_the_ledger() -> None:
    answer = {
        "coverage": {
            "complete": False,
            "legs": [
                {"leg": "memory", "state": "searched"},
                {"leg": "knowledge", "state": "partial", "reason": "fanout_limit"},
                {"leg": "live:private-wiki", "state": "cut_off", "reason": "deadline"},
            ],
        }
    }
    out = project_result(answer, op_name="search.query")
    assert out["out_coverage_complete"] == "false"
    assert out["out_coverage_legs"] == (
        "memory=searched,knowledge=partial:fanout_limit,live=cut_off:deadline"
    )
    assert "private-wiki" not in json.dumps(out)
    assert "out_coverage_legs" not in project_result(answer, op_name="memory.get")


def test_the_coverage_legs_stay_within_the_bound_and_count_what_was_cut() -> None:
    legs = [{"leg": f"leg{i:03d}", "state": "searched"} for i in range(100)]
    out = coverage_columns({"coverage": {"complete": True, "legs": legs}})
    text = out["out_coverage_legs"]
    assert len(text) <= 400 and out["out_coverage_complete"] == "true"
    kept = text.split(",")[:-1]
    assert text.endswith(f",+{100 - len(kept)}") and kept[0] == "leg000=searched"


def test_an_answer_without_coverage_adds_no_column() -> None:
    assert coverage_columns({"results": []}) == {}
    assert coverage_columns({"coverage": None}) == {}


def test_the_fields_a_read_keeps_are_recorded_by_name():
    out = project_args({"query": "export owner", "fields": ["title", "content"]}, None)
    assert out["fields"] == "title,content"
    # A long list keeps its first names and counts the rest.
    many = project_args({"fields": [f"f{n}" for n in range(25)]}, None)["fields"]
    assert many.endswith(",+5") and many.count(",") == 20
    # Only a list of names is kept: a record write's `fields` maps names to values.
    values = {"fields": {"amount": 42}}
    assert "fields" not in project_args(values, None)
    assert "out_fields" not in project_result(values, op_name="memory.record.write")


def test_a_row_no_check_placed_keeps_the_reply_form_and_leaves_out_field_names():
    result = {
        "format": "table",
        "search_mode": "lexical",
        "snippet_chars": 400,
        "fields": ["title", "content"],
    }
    assert project_result(result, op_name="search.query", names=False) == {
        "out_format": "table",
        "out_search_mode": "lexical",
        "out_snippet_chars": "400",
    }
    assert project_result(result, op_name="search.query")["out_fields"] == "title,content"


def test_a_document_read_records_the_span_it_served():
    from server.core.evidence import TextRange
    from server.knowledge.api.models_knowledge import KnowledgeGetOutput

    page = KnowledgeGetOutput(
        found=True,
        source_uri="handbook/rollback.md",
        content="x" * 1000,
        body_total=2500,
        range=TextRange(char_start=1000, char_end=2000),
        complete=False,
    )
    out = project_result(page, op_name="knowledge.get")
    assert (out["out_body_total"], out["out_char_start"], out["out_char_end"]) == (
        "2500",
        "1000",
        "2000",
    )
    assert out["out_complete"] == "false"
    # Another op's span and a read without `body_total` record none.
    for op_name, result in (
        ("knowledge.search", page),
        ("knowledge.get", KnowledgeGetOutput(found=False, source_uri="handbook/gone.md")),
    ):
        keys = project_result(result, op_name=op_name)
        assert not {"out_body_total", "out_char_start", "out_char_end", "out_complete"} & set(keys)


def test_the_live_sources_a_document_search_asks_are_stored_as_their_count():
    sources = [{"namespace": "acme", "name": "tickets"}, {"namespace": "acme", "name": "wiki"}]
    out = project_args({"query": "export owner", "live_sources": sources}, None)
    assert out["live_sources"] == "2" and "tickets" not in json.dumps(out)


def test_a_facet_search_names_its_counted_fields_and_never_the_values() -> None:
    args = project_args(
        {"query": "q", "facet_counts": ["component", "severity"],
         "facets": {"assignee": "a@example.com"}},
        None,
    )  # fmt: skip
    assert args["facet_counts"] == "component,severity"
    assert "facets" not in args and "a@example.com" not in json.dumps(args)
    answer = {
        "facet_counts": {
            "component": {
                "values": [{"value": "billing", "count": 3}],
                "other_count": 0,
                "missing": 1,
            }
        }
    }
    out = project_result(answer, op_name="knowledge.search")
    assert not any("facet" in key for key in out) and "billing" not in json.dumps(out)


# --- what a row copies under the name of a measurement, a count, a flag or a mode -------

_ADDRESS = "doc://made-up/one"


def _input(op: str) -> type[BaseModel]:
    return OPERATIONS_BY_NAME[op].input_model


def _entries(args: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in args.items() if key != "_sha256"}


def test_an_argument_its_op_declares_is_copied_as_sent_where_the_field_takes_it() -> None:
    """Fails when the row of a `memory.search` holds no `top_k` for a value the field
    takes, or holds it in another form than the call sent; or when the row of a
    `search.query` loses the corpora the call selected, or holds a list with a word the
    field refuses."""
    search, query = _input("memory.search"), _input("search.query")
    for sent in (5, "5", "5.0"):
        assert project_args({"query": "q", "top_k": sent}, search)["top_k"] == str(sent)
    out = project_args({"query": "q", "sections": ["memory", "knowledge"]}, query)
    assert out["sections"] == "memory,knowledge"
    assert "sections" not in project_args({"query": "q", "sections": ["memory", _ADDRESS]}, query)


def test_a_value_its_field_refuses_or_an_argument_its_op_does_not_declare_is_not_copied() -> None:
    """Fails when a row holds an entry under `top_k` for a value `memory.search` refuses
    there, under `rerank` for an address, which names no reranker, under `route` for a
    text longer than `ui.vitals` takes, or under `top_k`, `mode` or `dry_run` for a
    `memory.get`, which declares none of them; or when the digest of the call's arguments
    leaves such an argument out."""
    search, get = _input("memory.search"), _input("memory.get")
    assert not {"top_k", "mode", "dry_run"} & set(get.model_fields)
    calls: list[tuple[type[BaseModel], dict[str, Any], dict[str, Any]]] = [
        (search, {"query": "q"}, {"top_k": refused}) for refused in (_ADDRESS, 100_000, [5])
    ]
    calls.append((get, {"memory_key": "k"}, {"top_k": 5, "mode": "strict", "dry_run": True}))
    # Two declared labels of a text type: a reranker's name, and a route of 64 characters
    # at most.
    calls.append((search, {"query": "q"}, {"rerank": _ADDRESS}))
    calls.append((_input("ui.vitals"), {"lcp_ms": 5}, {"route": "r" * 65}))
    for model, sent, more in calls:
        plain, out = project_args(sent, model), project_args({**sent, **more}, model)
        assert _entries(out) == _entries(plain), more
        assert out["_sha256"] != plain["_sha256"], more


@pytest.mark.parametrize(
    "op",
    [
        "memory.search",
        "memory.search_trace",
        "knowledge.search",
        "search.query",
        "code.search",
        "code.ask",
    ],
)
def test_a_row_copies_a_reranker_s_name_only_in_the_form_a_row_keeps(op: str) -> None:
    """Fails when the row of a search holds another entry under `rerank` than the name
    the call sent, whole, for a name of at most 200 characters of letters, digits and
    `._:/-`; when it holds an entry for a name its field takes that has a space, a comma,
    201 characters, a letter outside ASCII or white space before or after it; or when the
    digest of the call's arguments leaves such a name out."""
    model = _input(op)
    sent = {"question" if op == "code.ask" else "query": "q"}
    plain = project_args(sent, model)
    for name in _ROW_RERANKERS:
        assert project_args({**sent, "rerank": name}, model)["rerank"] == name
    reader = TypeAdapter(model.model_fields["rerank"].rebuild_annotation())
    for name in (*_OTHER_RERANKERS, " none"):
        reader.validate_python(name)  # the op's field takes the name
        out = project_args({**sent, "rerank": name}, model)
        assert _entries(out) == _entries(plain), name
        assert out["_sha256"] != plain["_sha256"], name


def test_a_history_rule_reads_the_reranker_of_the_call_it_judges_only_in_that_form() -> None:
    """Fails when a history rule's leaf that compares `rerank` with the call's own
    (`$args.rerank`) is resolved for a call that names a reranker in a form the ledger
    does not hold, or is unresolved or bound to another name for a name in the form."""
    op = OPERATIONS_BY_NAME["knowledge.search"]
    leaf = policy_rules.Formerly(
        op="formerly",
        within="1h",
        operation="knowledge.search",
        args_equal={"rerank": "$args.rerank"},
    )

    def judged(name: str) -> policy_rules.CompiledLeaf:
        identity = {"org": "org-a", "namespace": "team", "agent": "agent:a"}
        ctx = policy_gate.context_for(op, identity, {"query": "q", "rerank": name})
        return policy_rules.compile_leaf(leaf, ctx)

    for name in _ROW_RERANKERS:
        compiled = judged(name)
        assert not compiled.unresolved and compiled.params["p_av0"] == name, name
    for name in (*_OTHER_RERANKERS, " none"):
        compiled = judged(name)
        assert compiled.unresolved and "p_av0" not in compiled.params, name


@pytest.mark.parametrize("op", ["tracker.duplicate_check", "code.bisect_candidates"])
def test_a_row_copies_the_flag_an_op_declares_under_rerank(op: str) -> None:
    """Fails when the row of an op that declares `rerank` as a flag holds another entry
    under it than `true` or `false`, as the call sent it."""
    model = _input(op)
    assert project_args({"rerank": True}, model)["rerank"] == "true"
    assert project_args({"rerank": False}, model)["rerank"] == "false"


def test_every_reranker_name_the_code_defines_is_one_a_row_keeps() -> None:
    """Fails when a row would hold no entry for a reranker's name the code or a setting
    defines: the empty name, `none`, a builtin alone, `builtin:local` with a pinned alias,
    the default of a search's reranker setting, or a configured endpoint's name of 64
    characters with an upper-case letter, a digit, a `_` and a `-`."""
    endpoint = "E" + "e" * 30 + "_-" + "e" * 30 + "9"
    assert len(endpoint) == 64 and RERANK_NAME_RE.fullmatch(endpoint)
    names = [
        "",
        "none",
        BUILTIN_OPENAI,
        BUILTIN_PICK,
        BUILTIN_COHERE,
        BUILTIN_LOCAL,
        *(f"{BUILTIN_LOCAL}:{alias}" for alias in LOCAL_RERANK_MODELS),
        Settings.model_fields["code_search_rerank_default"].default,
        Settings.model_fields["knowledge_search_rerank_default"].default,
        endpoint,
    ]
    assert [name for name in names if not event_args._RERANKER_NAME.fullmatch(name)] == []


def test_a_field_whose_validator_raises_is_not_copied_and_cuts_no_later_entry() -> None:
    """Fails when a field whose validator raises an error of any class leaves an entry,
    or when the map loses the digest of the arguments or the entry of a field that sorts
    after it."""

    def refuse(value: int) -> int:
        raise RuntimeError("made-up")

    class Counted(BaseModel):
        limit: Annotated[int, AfterValidator(refuse)]
        top_k: int

    out = project_args({"limit": 5, "top_k": 7}, Counted)
    assert _entries(out) == {"top_k": "7"} and "_sha256" in out


def test_no_map_is_copied_under_the_name_of_a_count_a_flag_or_a_mode() -> None:
    """Fails when a row holds an entry for a map sent under such a name: one keyed by any
    text, the shape `session.brief_save` declares for `sections`, or a map of numbers a
    field declares."""

    class Counted(BaseModel):
        limit: dict[str, int]

    model = _input("session.brief_save")
    for sections in ({_ADDRESS: 1}, {"goal": "plain text"}):
        assert _entries(project_args({"sections": sections}, model)) == {}, sections
    assert _entries(project_args({"limit": {"made-up": 1}}, Counted)) == {}
    assert _entries(project_args({"limit": {_ADDRESS: 1}}, _input("memory.get"))) == {}


def test_a_call_of_a_name_no_op_has_copies_only_what_the_server_reads_of_any_call() -> None:
    """Fails when a call with no input model leaves an entry under the name of a count, a
    flag or a mode, or loses the `consumer` tag or the `traffic_class` word; or when a
    text sent under `outcome`, with no model or to `memory.get`, leaves another entry
    than its digest and length."""
    sent = {"memory_key": "k", "top_k": 5, "dry_run": True, "mode": "strict"}
    out = project_args({**sent, "consumer": "ci", "traffic_class": "bench"}, None)
    assert _entries(out) == {"memory_key": "k", "consumer": "ci", "traffic_class": "bench"}
    assert event_args._copied("consumer", "ci", None) == "ci"
    assert event_args._copied("top_k", 5, None) is None
    for model in (None, _input("memory.get")):
        held = project_args({"memory_key": "k", "outcome": "plain text"}, model)["outcome"]
        assert held.startswith("sha256:") and held.endswith("/10") and "plain" not in held


def test_consumer_and_traffic_class_hold_what_the_server_reads_of_the_call() -> None:
    """Fails when the entry under `consumer` is another text than the tag the `consumer`
    column takes, when the entry under `traffic_class` is no class word, on an op that
    declares the field or one that does not, or when a key the transports read of every
    call among `UNPLACED_ROW_KEYS` has no reader of its own."""
    assert set(event_args._TRANSPORT_READ) == CARRIED_KEYS & UNPLACED_ROW_KEYS
    get, summary = _input("memory.get"), _input("cost.summary")
    assert "traffic_class" in summary.model_fields and "traffic_class" not in get.model_fields
    for sent in ("ci", " ci ", "c" * 80, "ci\nbatch", 7):
        tag = explicit_consumer({"consumer": sent})
        assert tag and len(tag) <= 64
        assert project_args({"consumer": sent}, get)["consumer"] == tag, sent
    for unread in ("", " ", "-", True):
        assert "consumer" not in project_args({"consumer": unread}, get), unread
    for model in (get, summary):
        for sent, word in (("bench", "bench"), (" Production ", "production")):
            assert project_args({"traffic_class": sent}, model)["traffic_class"] == word
        for unread in (_ADDRESS, "", 5):
            assert "traffic_class" not in project_args({"traffic_class": unread}, model)


def test_an_input_model_hands_a_field_under_such_a_name_the_value_the_call_sent() -> None:
    """Fails when the input model of an op sets `strict`, `coerce_numbers_to_str`,
    `allow_inf_nan` or a `str_*` option, or when a field it declares under a key of
    `UNPLACED_ROW_KEYS` has a field validator, or its model a model validator, of
    another kind than `after`. A row copies an argument by the field's type and
    constraints alone: with either, a call its op accepts could lose an entry."""
    options = ("strict", "coerce_numbers_to_str", "allow_inf_nan")
    found: list[str] = []
    for op in ALL_OPERATIONS:
        model = op.input_model
        found += [
            f"{op.name}: {option}"
            for option in model.model_config
            if option in options or option.startswith("str_")
        ]
        names = {
            name
            for name, info in model.model_fields.items()
            if UNPLACED_ROW_KEYS & set(event_args._field_keys(info, name))
        }
        decorators = model.__pydantic_decorators__
        early = [
            name
            for name, validator in decorators.field_validators.items()
            if validator.info.mode != "after" and {"*", *names} & set(validator.info.fields)
        ] + [n for n, v in decorators.model_validators.items() if v.info.mode != "after"]
        found += [f"{op.name}: {name}" for name in early if names]
    assert found == []


@pytest.mark.parametrize("op", ["profile.render", "working_memory.render"])
def test_a_render_row_copies_format_as_one_of_its_two_words(op: str) -> None:
    """Fails when the row of a render holds another entry under `format` than `xml` or
    `markdown`, or none for a call that sent one of them; or when the digest of the
    call's arguments leaves the argument out."""
    model = _input(op)
    sent = {"org": "org-a", "namespace": "a", "agent": "ci", "reply_chars": 400}
    plain = project_args(sent, model)
    assert plain["_sha256"] and "format" not in plain
    for word in ("xml", "markdown"):
        assert project_args({**sent, "format": word}, model)["format"] == word
    out = project_args({**sent, "format": _ADDRESS}, model)
    assert _entries(out) == _entries(plain)
    assert out["_sha256"] != plain["_sha256"]
