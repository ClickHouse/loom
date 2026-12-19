"""bench/window_classes.py: the default each class picks, the gates, class assignment, the
embedder bound, the reply bound, the record and the replay export's refusal, with no
server, no model and no spend."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import window_classes as wc
from server.knowledge.domain.chunking import WINDOW_MARGIN
from server.knowledge.domain.discussion import discussion_kind

PASS = {"verdict": "pass"}
FAIL = {"verdict": "fail"}


def _size(ndcg: float, ndcg_gate: dict[str, Any], recall_gate: dict[str, Any]) -> dict[str, Any]:
    return {"ndcg10": ndcg, "recall10": 0.5, "gate": {"ndcg": ndcg_gate, "recall": recall_gate}}


def _arm(scores: dict[str, float], *, reply_chars: float = 1000.0) -> wc.Arm:
    per_query = {q: {"ndcg@10": v, "recall@10": v} for q, v in scores.items()}
    return wc.Arm(per_query, windows=10, chars_per_window=1200.0, reply_chars=reply_chars)


def _class_set(n_queries: int, n_docs: int = wc.MIN_CLASS_DOCS) -> wc.ClassSet:
    return wc.ClassSet(
        docs=[{"source_uri": f"beir:prose/d{i}", "content": "text"} for i in range(n_docs)],
        queries={f"prose/q{i}": f"query {i}" for i in range(n_queries)},
    )


def _corpus(root: Path, rows: list[dict[str, Any]], queries: dict[str, str]) -> Path:
    (root / "qrels").mkdir(parents=True)
    (root / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    lines = "".join(json.dumps({"_id": q, "text": t}) + "\n" for q, t in queries.items())
    (root / "queries.jsonl").write_text(lines)
    judged = "".join(f"{q}\t{rows[0]['_id']}\t1\n" for q in queries)
    (root / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\n" + judged)
    return root


class FakeServer:
    """The candidate's settings routes: a window setting past `bound` is refused as the
    server refuses it, any other is in force at once."""

    base_url = "http://candidate.example.com"

    def __init__(self, bound: int | None) -> None:
        self.bound = bound
        self.values: dict[str, Any] = {}
        self.sets: list[dict[str, Any]] = []

    def post(self, path: str, body: dict[str, Any]) -> Any:
        if path == "/v1/admin/settings.set":
            self.sets.append(body)
            if self.bound is not None and body.get("value", 0) > self.bound:
                request = httpx.Request("POST", f"{self.base_url}{path}")
                detail = {"code": "VALIDATION_FAILED", "reason": "past_embedder_limit"}
                answer = {"detail": {**detail, "limit": self.bound}}
                response = httpx.Response(422, json=answer, request=request)
                raise httpx.HTTPStatusError("422", request=request, response=response)
            self.values[body["name"]] = None if body.get("clear") else body["value"]
            return {"ok": True}
        if path == "/v1/admin/settings.list":
            name = body["prefix"]
            return {"settings": [{"name": name, "value": self.values.get(name)}]}
        raise AssertionError(f"unexpected call {path}")

    def settings(self, prefix: str) -> dict[str, dict[str, Any]]:
        rows = self.post("/v1/admin/settings.list", {"prefix": prefix})["settings"]
        return {r["name"]: r for r in rows}


def _run(candidate: FakeServer, monkeypatch: pytest.MonkeyPatch) -> wc.Run:
    run = wc.Run(candidate, candidate, "bench", [256, 320, 400, 512], 4.0, "model-a")  # type: ignore[arg-type]

    def arm(server: Any, cls: str, arm: str, s: wc.ClassSet) -> wc.Arm:
        return _arm({q: 0.5 for q in s.queries})

    monkeypatch.setattr(wc.Run, "arm", lambda self, *a: arm(*a))
    return run


def test_default_is_best_passing_ndcg() -> None:
    sized = {
        320: _size(0.41, PASS, PASS),
        400: _size(0.43, PASS, PASS),
        512: _size(0.47, FAIL, PASS),  # the best nDCG@10, but its gate failed
    }
    assert wc.choose(sized, 400) == (400, "pass", "400 has the best nDCG@10 of the passing sizes")
    # a tie picks the smaller size
    tied = {320: _size(0.43, PASS, PASS), 400: _size(0.43, PASS, PASS)}
    assert wc.choose(tied, 400)[:2] == (320, "pass")
    # none passing keeps the catalog's default
    assert wc.choose({512: _size(0.47, FAIL, FAIL)}, 400) == (
        400,
        "fail",
        "no size passed: the default stays 400",
    )
    straddles = {320: _size(0.4, FAIL, PASS), 400: _size(0.4, {"verdict": "unresolved"}, PASS)}
    assert wc.choose(straddles, 400)[:2] == (400, "unresolved")


def test_gates_pass_an_equal_size_and_fail_a_worse_one() -> None:
    today = _arm({f"q{i}": 0.6 for i in range(wc.MIN_CLASS_QUERIES)})
    same = _arm({f"q{i}": 0.6 for i in range(wc.MIN_CLASS_QUERIES)})
    worse = _arm({f"q{i}": 0.5 for i in range(wc.MIN_CLASS_QUERIES)})
    s = _class_set(wc.MIN_CLASS_QUERIES)
    record = wc.class_record(s, today, {320: same, 400: worse}, 400, 4.0)
    assert record["arms"]["320"]["gate"]["ndcg"]["verdict"] == "pass"
    assert record["arms"]["320"]["gate"]["recall"]["verdict"] == "pass"
    # 10 points worse on every query: the upper bound is below the -3 point margin
    assert record["arms"]["400"]["gate"]["ndcg"] == {
        "verdict": "fail",
        "delta_pp": -10.0,
        "lb_pp": -10.0,
        "ub_pp": -10.0,
    }
    assert (record["default"], record["verdict"]) == (320, "pass")
    assert record["catalog_default"] == 400


def test_class_withheld_below_300_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = FakeServer(bound=None)
    run = wc.Run(candidate, candidate, "bench", [320], 4.0, "model-a")  # type: ignore[arg-type]

    def no_arm(*_: Any) -> wc.Arm:
        raise AssertionError("a withheld class runs no arm")

    monkeypatch.setattr(wc.Run, "arm", no_arm)
    row = {"name": "knowledge_window_tokens_prose", "default": 400, "source": "default"}
    record = run.measure("prose", _class_set(wc.MIN_CLASS_QUERIES - 1), row)
    assert record["verdict"] == "withheld"
    assert record["reason"] == "n < 300"
    assert record["default"] == 400 and record["arms"] == {}
    assert candidate.sets == []  # no setting was touched


def test_corpus_label_disagreement_refuses(tmp_path: Path) -> None:
    code = [{"_id": f"src/m{i}.py", "text": "def f():\n    return 1\n"} for i in range(8)]
    # a file name with no extension: content_class reads it as prose
    prose = [{"_id": f"notes{i}", "text": "A plain sentence of notes."} for i in range(2)]
    root = _corpus(tmp_path / "code", code + prose, {"q1": "a function"})
    with pytest.raises(wc.Stop) as refused:
        wc.class_sets({"code": root}, None)
    assert refused.value.code == 2
    assert "content_class puts 80% of its 10 documents in code" in str(refused.value)


def test_a_class_under_1000_documents_refuses(tmp_path: Path) -> None:
    rows = [{"_id": f"d{i}", "text": "A plain sentence."} for i in range(5)]
    root = _corpus(tmp_path / "prose", rows, {"q1": "a sentence"})
    with pytest.raises(wc.Stop) as refused:
        wc.class_sets({"prose": root}, None)
    assert refused.value.code == 2
    assert str(refused.value) == "class prose has 5 documents; a class needs at least 1,000"


def test_chat_and_transcript_corpora_are_written_as_discussions(tmp_path: Path) -> None:
    rows = [{"_id": f"t{i}", "text": "Ana: hello\nBo: hi"} for i in range(3)]
    docs, _, _ = wc.labelled("chat", _corpus(tmp_path / "chat", rows, {"q": "hello"}))
    chats = wc.as_discussions(docs, wc.LABEL_KINDS["chat"])
    assert {wc.class_of(d) for d in chats} == {"chat"}
    meetings = wc.as_discussions(docs, wc.LABEL_KINDS["transcript"])
    assert {wc.class_of(d) for d in meetings} == {"transcript"}
    # the marker of each kind is the metadata the server reads the kind from
    assert {k: discussion_kind(m) for k, m in wc.DISCUSSION_METADATA.items()} == {
        "chat": "chat",
        "meeting": "meeting",
    }


def test_replay_query_takes_its_best_judged_documents_class() -> None:
    classes = {"a.py": "code", "b": "prose", "c": "tables"}
    assert wc.query_class({"b": 1, "a.py": 2, "c": 2}, classes) == "code"
    assert wc.query_class({"c": 1, "b": 1}, classes) == "tables"  # the first on a tie
    assert wc.query_class({"zz": 3, "b": 0}, classes) is None


def test_size_above_embedder_limit_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = 512
    bound = math.floor(limit * (1 - WINDOW_MARGIN))
    assert bound == 460
    candidate = FakeServer(bound)
    run = _run(candidate, monkeypatch)
    arms = run.sized("prose", _class_set(wc.MIN_CLASS_QUERIES))
    assert sorted(arms) == [256, 320, 400]
    assert (run.bound, run.dropped) == (460, [512])
    # the next class drops 512 without asking the server again
    candidate.sets.clear()
    assert sorted(run.sized("code", _class_set(wc.MIN_CLASS_QUERIES))) == [256, 320, 400]
    assert [b["value"] for b in candidate.sets] == [256, 320, 400]
    record = run.record({}, {"build_commit": "c", "version": "2"}, {"version": "1"}, 0.82, "qrels")
    assert "Past the candidate embedder's bound of 460 tokens: 512" in wc.render(record)


def test_window_settings_are_put_back_however_the_class_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = FakeServer(bound=None)
    run = wc.Run(candidate, candidate, "bench", [320], 4.0, "model-a")  # type: ignore[arg-type]
    calls: list[str] = []

    def arm(self: wc.Run, server: Any, cls: str, arm: str, s: wc.ClassSet) -> wc.Arm:
        calls.append(arm)
        if arm != wc.TODAY:
            raise RuntimeError("the arm failed")
        return _arm({q: 0.5 for q in s.queries})

    monkeypatch.setattr(wc.Run, "arm", arm)
    name = "knowledge_window_tokens_prose"
    row = {"name": name, "default": 400, "source": "override", "value": 288}
    with pytest.raises(RuntimeError):
        run.measure("prose", _class_set(wc.MIN_CLASS_QUERIES), row)
    assert calls == [wc.TODAY, "320"]
    # the earlier override is set again, not cleared
    assert candidate.sets == [{"name": name, "value": 320}, {"name": name, "value": 288}]


def test_a_setting_not_in_force_stops_the_run() -> None:
    candidate = FakeServer(bound=None)
    name = "knowledge_window_tokens_prose"
    candidate.values[name] = 400  # every read answers the value before the change
    ticks = iter(range(0, 100, 10))
    with pytest.raises(wc.Stop) as stopped:
        wc.wait_in_force(candidate, name, 320, clock=lambda: next(ticks), sleep=lambda _: None)  # type: ignore[arg-type]
    assert stopped.value.code == 3
    assert str(stopped.value) == f"{name} is 400, not 320, 30 s after it was set"


def test_reply_growth_bound() -> None:
    def classes(chosen: float) -> dict[str, Any]:
        arms = {wc.TODAY: {"reply_chars": 1000.0}, "320": {"reply_chars": chosen}}
        return {"prose": {"arms": arms, "default": 320, "n_queries": 300}}

    ratio, covered = wc.reply_ratio(classes(1110.0))
    assert covered == ["prose"] and ratio == pytest.approx(1.11)
    with pytest.raises(wc.Stop) as grew:
        wc.check_replies(ratio)
    assert grew.value.code == 4
    assert str(grew.value) == "replies grow 11.0%: above the 10% bound"
    wc.check_replies(wc.reply_ratio(classes(1100.0))[0])
    # a class not measured at its default is left out
    withheld = {"code": {"arms": {}, "default": 400, "n_queries": 10}}
    assert wc.reply_ratio({**classes(1000.0), **withheld}) == (1.0, ["prose"])


def test_report_carries_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_doc, secret_query = "acme-quarterly-plan-text", "where is the acme roadmap"
    query_id, address = "replay/q-acme-0001", "beir:replay/docs.example.com/plan.md"
    s = wc.ClassSet(
        docs=[{"source_uri": address, "content": secret_doc}] * wc.MIN_CLASS_DOCS,
        queries={f"{query_id}-{i}": secret_query for i in range(wc.MIN_CLASS_QUERIES)},
    )
    today = _arm({q: 0.5 for q in s.queries}, reply_chars=900.0)
    same = _arm({q: 0.5 for q in s.queries}, reply_chars=950.0)
    classes = {"prose": wc.class_record(s, today, {320: same}, 400, 4.0)}
    candidate = FakeServer(bound=None)
    run = wc.Run(candidate, candidate, "bench", [320], 4.0, "model-a")  # type: ignore[arg-type]
    record = run.record(classes, {"build_commit": "c", "version": "2"}, {"version": "1"}, 0.82, "x")
    text = json.dumps(record) + "\n".join(wc.render(record))
    for private in (secret_doc, secret_query, query_id, address, "acme"):
        assert private not in text
    assert record["reply_ratio"] == round(950 / 900, 4)
    assert record["stride_chars"] == {"prose": round(1200 * 0.82)}
    assert "knowledge_window_tokens_prose: 400 -> 320" in wc.render(record)


def test_export_refuses_repo_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(wc.ROOT)
    argv = ["export-replay", "--recording", "r.jsonl", "--id-map", "m.csv", "--org", "acme"]
    assert wc.main([*argv, "--out", "bench/out/x"]) == 2
    assert "write it outside the repository" in capsys.readouterr().err
    assert not (wc.ROOT / "bench" / "out" / "x").exists()


def test_a_replay_query_is_judged_on_its_recorded_top_10(tmp_path: Path) -> None:
    parity = wc.parity_recording()
    lines = [
        {
            "query_id": "q1",
            "class": "semantic",
            "query": "refund window",
            "namespace": "support",
            "recorded_at": "2026-01-02T00:00:00+00:00",
            "ranked": [{"id": f"b{i}", "link": ""} for i in range(12)],
        }
    ]
    (tmp_path / "r.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    rows = "".join(f"b{i},doc/{i % 11}.md,,mapped,\n" for i in range(12))
    (tmp_path / "m.csv").write_text("baseline_id,address,namespace,state,reason\n" + rows)
    recording = parity.read_recording(tmp_path / "r.jsonl")
    id_map = parity.read_id_map(tmp_path / "m.csv")
    assert wc.placements(recording, id_map, None)["b3"] == ["support"]
    # b11 shares b0's address; b1 was not read
    addresses = {f"b{i}": f"doc/{i % 11}.md" for i in range(12) if i != 1}
    queries, qrels = wc.replay_judgements(recording, None, addresses)
    assert queries == {"q1": "refund window"}
    assert qrels == {"q1": {f"doc/{i}.md": 1 for i in range(10) if i != 1}}
