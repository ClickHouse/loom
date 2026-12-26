"""The parity replay's judged phase (`bench/baseline_judged.py`) against the parity fake
server and a scripted judge: the refusals before any request, no judge call without
`--judge`, the pool, the reads of a `search.query` replay at the present time, the graded
measures, a judge error, the human audit sample and the agreement it gives, the gate's
trust, both presentation orders, judgements read back, an interrupted phase, and a report
that is deterministic and holds no text."""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import stat
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.parity import replay
from loom.parity.recording import read_id_map, read_recording

from bench import _gate, baseline_replay
from bench import baseline_judged as bj
from bench import beir_knowledge as bk
from bench.judge_configs import fingerprint_of
from server.tracker.domain.test_signal import wilson_lower
from tests.unit.judged_fake import (
    BODY,
    EDITED,
    HEALTH,
    REAL_CLIENT,
    Judge,
    by_suffix,
    serve_judged,
)
from tests.unit.parity_fake import FIXTURES, TOKENS, ParityServer

BASE = "http://loom.example.test"
ROOT = Path(__file__).resolve().parents[2]
MODEL = "acme-judge-large"
FP = fingerprint_of("baseline_judged", models=(MODEL,))
LINK = "https://baseline.example.test/"
SNAPSHOT = ROOT / "bench" / "fixtures" / "judge_trust" / "snapshot.json"
RECORDING = FIXTURES / "recording.jsonl"
REFUSED_GATE = (
    "parity: the judged pool's grades are a model's; label the human audit sample "
    "(0 of {drawn} labelled) before --gate"
)


def argv(out: Path, *extra: str, classes: str | None = "semantic") -> list[str]:
    """The flags of a run over the shared fixture; `classes` None replays every class."""
    return [
        "--recording",
        str(RECORDING),
        "--map",
        str(FIXTURES / "idmap.csv"),
        "--principal-token",
        "bot=env:BOT_TOKEN",
        "--principal-token",
        "person=env:PERSON_TOKEN",
        "--k",
        "3",
        *(("--classes", classes) if classes else ()),
        "--server",
        BASE,
        "--out",
        str(out),
        *extra,
    ]


def judged(out: Path, *extra: str) -> int:
    return baseline_replay.main(argv(out, "--judge", "--judge-model", MODEL, *extra))


def report(out: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((out / "parity-report.json").read_text())
    return loaded


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def judgements(out: Path) -> list[dict[str, Any]]:
    """The rows of `out`'s judged file after its first, which names the phase alone."""
    phase, *made = rows(out / "judged.jsonl")
    assert phase.keys() == bj._NAMED
    return made


def gate(block: dict[str, Any], cls: str, metric: str) -> dict[str, Any]:
    return next(g for g in block["gates"] if (g["class"], g["metric"]) == (cls, metric))


def label_all(out: Path, grade: int = 2) -> Path:
    """A labels file grading every drawn document `grade`, by one labeler."""
    path = out.parent / f"{out.name}-labels.jsonl"
    drawn = rows(out / "audit.jsonl")
    path.write_text(
        "".join(
            json.dumps({"audit_id": d["audit_id"], "grade": grade, "labeler": "rater-7f3a"}) + "\n"
            for d in drawn
        )
    )
    return path


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch) -> ParityServer:
    for var, token in TOKENS.items():
        monkeypatch.setenv(var, token)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    server = ParityServer().install(monkeypatch)
    serve_judged(server)
    return server


@pytest.fixture
def judge(monkeypatch: pytest.MonkeyPatch) -> Judge:
    return Judge().install(monkeypatch)


def test_judged_flags_refuse_before_any_request(
    srv: ParityServer,
    judge: Judge,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "out"
    for extra, line in (
        (("--judge",), "--judge needs --judge-model"),
        (
            ("--judge", "--judge-model", MODEL, "--from-judged", str(tmp_path / "j.jsonl")),
            "pass --judge to judge or --from-judged to reuse judgements, not both",
        ),
        (("--gate",), "--gate is read by the judged phase alone: pass --judge or --from-judged"),
        (
            ("--judge", "--judge-model", MODEL, "--judge-calibration", "0.9,0.1,50,50"),
            "--judge-calibration does not apply: the judged gates compare graded scores",
        ),
        *(
            (
                ("--from-judged", str(tmp_path / "j.jsonl"), flag, value),
                f"{flag} is read by --judge alone: --from-judged calls no judge",
            )
            for flag, value in (
                ("--judged-out", str(tmp_path / "again.jsonl")),
                ("--human-audit-out", str(tmp_path / "audit.jsonl")),
                ("--judge-workers", "2"),
            )
        ),
        (
            ("--from-judged", str(tmp_path / "j.jsonl"), "--human-audit-share", "0.5"),
            "--human-audit-share is read by --judge alone: --from-judged draws the sample again",
        ),
    ):
        with pytest.raises(SystemExit) as e:
            baseline_replay.main(argv(out, *extra))
        assert e.value.code == 2
        assert line in capsys.readouterr().err
    assert srv.requests == []
    with pytest.raises(SystemExit) as e:
        judged(out, "--judge-model", "fake-judge")  # the last --judge-model wins
    assert e.value.code == "judge model 'fake-judge' is unknown or fake: no judged numbers"
    # A file the phase reads or writes refuses the run before the replay's first query.
    missing, blocked = tmp_path / "missing.json", tmp_path / "a-file"
    blocked.write_text("")
    for extra, line in (
        (("--trust-snapshot", str(missing)), f"{missing}: cannot read the trust snapshot"),
        (("--trust-thresholds", str(missing)), f"{missing}: cannot read the trust thresholds"),
        (("--human-audit-labels", str(missing)), f"--human-audit-labels {missing}: "),
        (("--judged-out", str(blocked / "j.jsonl")), "the file cannot be written there"),
        (("--human-audit-out", str(blocked / "a.jsonl")), "the file cannot be written there"),
    ):
        assert judged(out, *extra) == 2
        assert line in capsys.readouterr().err
    # A server address the replay refuses is refused before its health is asked, unprinted.
    sent = len(srv.requests)
    assert judged(out, "--server", "https://user:secret@loom.example.test") == 2
    err = capsys.readouterr().err
    assert err.startswith("parity: the server: ") and "secret" not in err
    assert len(srv.requests) == sent
    assert baseline_replay.main(argv(out, "--from-judged", str(missing))) == 2
    assert f"--from-judged {missing}: " in capsys.readouterr().err
    serve_judged(srv, {**HEALTH, "embedding_model": "fake-embed"})
    with pytest.raises(SystemExit) as e:
        judged(out)
    assert e.value.code == "embedding model 'fake-embed' is unknown or fake: no numbers"
    # A health answer that is no JSON object, such as a proxy's page, refuses the run.
    for page in (httpx.Response(200, text="<html>sign in</html>"), httpx.Response(200, json=[])):
        srv.override = lambda path, body, token, page=page: page
        with pytest.raises(SystemExit) as e:
            judged(out)
        assert e.value.code == f"parity: {BASE}/v1/health answered no JSON object: no judged run"
    assert set(srv.paths()) == {"/v1/health"}
    assert judge.requests == []
    assert not out.exists()


def test_without_judge_no_model_is_called(srv: ParityServer, judge: Judge, tmp_path: Path) -> None:
    mapped = ["--principal-token", "reference=env:REF_TOKEN"]
    out = tmp_path / "out"
    assert baseline_replay.main(argv(out, *mapped, classes=None)) == 1
    assert judge.requests == []
    assert "/v1/health" not in srv.paths()
    expected = (FIXTURES / "expected_report.json").read_text()
    assert (out / "parity-report.json").read_text() == expected


def test_the_pool_is_the_union_by_link(srv: ParityServer, judge: Judge, tmp_path: Path) -> None:
    result = asyncio.run(
        replay.replay(
            read_recording(RECORDING),
            read_id_map(FIXTURES / "idmap.csv"),
            base_url=BASE,
            tokens={"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]},
            default_token=None,
            options=replay.ReplayOptions(k=3),
        )
    )
    s2 = bj.pool("s2", result.ranked["s2"])
    assert [(i.link.removeprefix(LINK), i.address, i.in_baseline, i.in_loom) for i in s2] == [
        ("s2-a", "doc:s2-a", 1, 1),
        ("s2-b", "doc:s2-b", 2, 3),
        ("s2-c", None, 3, None),  # excluded: no text, so never graded
        ("s2-x", "doc:s2-x", None, 2),  # Loom's alone
    ]
    # Loom's hit carries the link of a baseline document the map does not name.
    f2 = {i.link.removeprefix(LINK): i for i in bj.pool("f2", result.ranked["f2"])}
    assert (f2["f2-c"].address, f2["f2-c"].in_baseline, f2["f2-c"].in_loom) == ("doc:f2-u", 3, 3)
    unmapped = replay.Ranked(
        (replay.RankedHit("", f"{LINK}u-1", "unmapped"), replay.RankedHit("doc:k", "", "present")),
        (replay.RankedHit("doc:k", f"{LINK}k", namespace="docs"),),
    )
    assert bj.pool("u", unmapped) == [
        bj.PoolItem("u", f"{LINK}u-1", None, "", 1, None),
        bj.PoolItem("u", "doc:k", "doc:k", "", 2, 1),  # joined by its address
    ]
    # Two baseline ids of one link, and two of one address with no link, are one document
    # each, at the first rank: counted twice, its gain would lift the baseline's nDCG past 1.
    twice = replay.Ranked(
        (
            replay.RankedHit("", f"{LINK}t", "unmapped"),
            replay.RankedHit("doc:t", f"{LINK}t", "present", "docs"),
            replay.RankedHit("doc:v", "", "present", "docs"),
            replay.RankedHit("doc:v", "", "present", "docs"),
        ),
        (replay.RankedHit("doc:t", f"{LINK}t", namespace="docs"),),
    )
    items = bj.pool("t", twice)
    assert items == [
        bj.PoolItem("t", f"{LINK}t", "doc:t", "docs", 1, 1),  # the second id has its text
        bj.PoolItem("t", "doc:v", "doc:v", "docs", 3, None),
    ]
    base, _ = bj._sides(items, [i.link for i in items])
    assert bj.graded_ndcg(base, {f"{LINK}t": 2, "doc:v": 1}, 2) <= 1
    drawn = bj.draw_audit(items, 1.0, seed=0)
    assert len({a.audit_id for a in drawn}) == len(drawn) == 2

    out = tmp_path / "out"
    assert judged(out) == 0
    assert "doc:s2-x" in judge.relevance() and "doc:s2-c" not in judge.relevance()
    # The judged phase reads each document as its query's time saw it, as the replay does,
    # each read under the request id the phase gives it, which no other phase's carries.
    of = rows(out / "judged.jsonl")[0]["replay"]
    reader = {f"Bearer {TOKENS['BOT_TOKEN']}": "bot", f"Bearer {TOKENS['PERSON_TOKEN']}": "person"}

    def judged_get(body: dict[str, Any], headers: dict[str, str]) -> bool:
        key = f"{body.get('namespace')}|{body.get('source_uri')}|{body.get('known_as_of')}"
        label = reader.get(headers.get("authorization", ""), "")
        return headers.get("x-request-id") == replay.request_id(of, "judged-get", label, key)

    reads = [(path, body) for path, body, headers in srv.requests if judged_get(body, headers)]
    recorded_at = {q.query_id: q.recorded_at for q in read_recording(RECORDING).queries}
    assert reads and {p for p, _ in reads} == {"/v1/knowledge.get"}
    for _, body in reads:
        qid = body["source_uri"].removeprefix("doc:").split("-", 1)[0]
        stamp = recorded_at[qid].isoformat(timespec="milliseconds").replace("+00:00", "Z")
        assert (body["known_as_of"], body["consumer"]) == (stamp, replay.CONSUMER), body
    graded = {(r["query_id"], r["link"].removeprefix(LINK)) for r in judgements(out)}
    assert ("s2", "s2-x") in graded and ("s2", "s2-c") not in graded
    # A document edited since its query's time is judged on the passages of that time.
    assert ("s1", EDITED.removeprefix("doc:")) in graded
    [doc] = [u.split("Document:\n", 1)[1] for _, u in judge.requests if f"\n{EDITED}." in u]
    assert doc == f"{EDITED}. The acme handbook\n\nkeeps this page current."
    [row] = report(out)["judged"]["pool"]
    assert row == {
        "class": "semantic",
        "pooled": 13,
        "both": 11,
        "baseline_only": 1,
        "loom_only": 1,
        "unjudged_baseline": 1,
        "unjudged_loom": 0,
        "no_relevant": 0,
        "broken": 0,
    }


def test_labels_that_share_a_token_read_each_document_once(srv: ParityServer) -> None:
    recording = read_recording(RECORDING)
    result = asyncio.run(
        replay.replay(
            recording,
            read_id_map(FIXTURES / "idmap.csv"),
            base_url=BASE,
            tokens={"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]},
            default_token=None,
            options=replay.ReplayOptions(k=3, classes=frozenset({"semantic"})),
        )
    )
    shared = {"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["BOT_TOKEN"]}
    replayed = replay.Replayed(recording, result, BASE, shared, TOKENS["DEFAULT_TOKEN"])
    assert "viewer-token" not in repr(replayed)
    # s1 replays as bot and s4 as person, both at one time: one read of the document.
    queries = [q for q in recording.queries if q.query_id in ("s1", "s4")]
    pools = {q.query_id: [bj.PoolItem(q.query_id, LINK, "doc:s1-a", "docs", 1, 1)] for q in queries}
    sent = len(srv.requests)
    texts = asyncio.run(bj.read_texts(replayed, queries, pools, "digest"))
    assert texts == {"s1": {LINK: "doc:s1-a. " + BODY}, "s4": {LINK: "doc:s1-a. " + BODY}}
    [(path, body, headers)] = srv.requests[sent:]
    assert (path, body["source_uri"], headers["authorization"]) == (
        "/v1/knowledge.get",
        "doc:s1-a",
        f"Bearer {TOKENS['BOT_TOKEN']}",
    )


def test_a_search_query_replay_judges_the_text_of_now(srv: ParityServer) -> None:
    """Fails when the judged phase of a `search.query` replay, which reads at the present,
    sends a time with its reads, or reads back the judged file of a replay through the
    other op."""
    recording = read_recording(RECORDING)
    tokens = {"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]}
    result = asyncio.run(
        replay.replay(
            recording,
            read_id_map(FIXTURES / "idmap.csv"),
            base_url=BASE,
            tokens=tokens,
            default_token=None,
            options=replay.ReplayOptions(k=3, classes=frozenset({"semantic"}), op="search.query"),
        )
    )
    replayed = replay.Replayed(recording, result, BASE, tokens, None)
    queries = [q for q in recording.queries if q.query_id == "s1"]
    pools = {"s1": [bj.PoolItem("s1", LINK, "doc:s1-a", "docs", 1, 1)]}
    sent = len(srv.requests)
    texts = asyncio.run(bj.read_texts(replayed, queries, pools, "digest"))
    assert texts == {"s1": {LINK: "doc:s1-a. " + BODY}}
    [(path, body, _)] = srv.requests[sent:]
    assert path == "/v1/knowledge.get" and "known_as_of" not in body
    by_time = {**result.inputs, "op": "knowledge.search"}
    assert bj.replay_id(result.inputs, pools) != bj.replay_id(by_time, pools)


def test_metrics_match_hand_computed_values(
    srv: ParityServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    s2 = {"doc:s2-a": 2, "doc:s2-x": 1, "doc:s2-b": 0}
    Judge(lambda address: s2.get(address, by_suffix(address))).install(monkeypatch)
    assert judged(tmp_path / "out") == 0
    metrics = {m["system"]: m for m in report(tmp_path / "out")["judged"]["metrics"]}
    # s2: the baseline ranks a (2) and b (0), its c unjudged; Loom a, x (1), b. The other
    # three queries rank a (2), b (1), c (0) in both systems.
    ideal = 2 + 1 / math.log2(3)
    assert metrics["baseline"] == {
        "class": "semantic",
        "system": "baseline",
        "queries": 4,
        "ndcg": round((3 + 2 / ideal) / 4, 4),
        "recall": round((3 + 0.5) / 4, 4),
    }
    assert (metrics["loom"]["ndcg"], metrics["loom"]["recall"]) == (1.0, 1.0)
    qrels = {"a": 2, "b": 1, "z": 0}
    ranked = ["z", "b", "x", "a"]
    assert bj.graded_ndcg(ranked, qrels, 10) == bk.score(ranked, qrels)["ndcg@10"]


def test_a_judge_error_breaks_the_query_in_both_arms(
    srv: ParityServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replies = {"doc:s2-x": None, "doc:s3-b": "a fine page"}  # a failed call, a reply unread
    Judge(lambda address: replies.get(address, by_suffix(address))).install(monkeypatch)
    out = tmp_path / "out"
    assert judged(out) == 0
    errors = {r["link"].removeprefix(LINK): r["error"] for r in judgements(out)}
    assert errors["s2-x"] == "call_failed: HTTPStatusError" and errors["s3-b"] == "unparsed"
    block = report(out)["judged"]
    assert {r["id"]: r["outcome"] for r in block["rows"]} == {
        "s1": "measured",
        "s2": "judge_error",
        "s3": "judge_error",
        "s4": "measured",
    }
    ndcg = gate(block, "semantic", "ndcg")
    assert ndcg["verdict"] == "withheld"  # 2 of 4 broken is past the 0.05 limit
    for arm in ("health_a", "health_b"):
        assert ndcg[arm]["broken"] == 2 and ndcg[arm]["reasons"] == {"judge_error": 2}
    assert judged(tmp_path / "lenient", "--gate-failure-limit", "0.5") == 0
    lenient = gate(report(tmp_path / "lenient")["judged"], "semantic", "ndcg")
    assert lenient["verdict"] != "withheld" and lenient["n"] == 2


def ask(
    judge: Judge,
    call: Callable[[httpx.AsyncClient], Awaitable[Any]],
    failures: Sequence[int | httpx.Response | None] = (),
) -> tuple[Any, int]:
    """`call`'s result over a client whose first sends fail as `failures` says (a status,
    a failed answer, or None for a timeout) and whose later ones `judge` answers, and the
    sends made."""
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        if sent > len(failures):
            return await judge.handler(request)
        if (failure := failures[sent - 1]) is None:
            raise httpx.ReadTimeout("slow", request=request)
        if isinstance(failure, httpx.Response):
            return failure
        return httpx.Response(failure, json={"error": {"message": "busy"}})

    async def asked() -> Any:
        async with REAL_CLIENT(transport=httpx.MockTransport(handler)) as client:
            return await call(client)

    return asyncio.run(asked()), sent


def test_a_call_the_provider_failed_is_sent_again(
    judge: Judge, monkeypatch: pytest.MonkeyPatch
) -> None:
    def grade(client: httpx.AsyncClient) -> Awaitable[tuple[int | None, str]]:
        return bj.grade_one(client, MODEL, "q", "doc:s1-a. text")  # graded 2

    # A 429, a 5xx or a timeout is the provider's: the request goes again, and a rate
    # limit that outlasts every send is a judge error.
    assert ask(judge, grade, [429]) == ((2, ""), 2)
    assert ask(judge, grade, [None, 503]) == ((2, ""), 3)
    failed = (None, "call_failed: HTTPStatusError")
    assert ask(judge, grade, [429] * bj.JUDGE_ATTEMPTS) == (failed, bj.JUDGE_ATTEMPTS)
    assert ask(judge, grade, [401]) == (failed, 1)  # a refused request goes once
    compared = ask(judge, lambda client: bj.compare_once(client, MODEL, "q", "a", "b"), [500])
    assert compared == ("tie", 2)
    # A grade given as a digit reads as one, as a comparison's "1" or 1 does.
    for reply, want in (
        ('{"grade": "1"}', (1, "")),
        ('{"grade": true}', (None, "unparsed")),
        ('{"grade": "3"}', (None, "unparsed")),
    ):
        assert ask(Judge(lambda address, reply=reply: reply), grade) == (want, 1)
    # A failed answer's Retry-After sets the wait before the next send; without one the
    # wait doubles from JUDGE_BACKOFF_S.
    backoff = bj._backoff
    waits: list[float] = []

    def recorded(attempt: int, failed: httpx.Response | None) -> float:
        waits.append(backoff(attempt, failed))
        return 0.0

    monkeypatch.setattr(bj, "JUDGE_BACKOFF_S", 1.0)
    monkeypatch.setattr(bj, "_backoff", recorded)
    limited = httpx.Response(429, headers={"Retry-After": "30"}, json={"error": {}})
    assert ask(judge, grade, [limited, 503, None]) == ((2, ""), bj.JUDGE_ATTEMPTS)
    assert waits == [30.0, 2.0, 4.0]
    # An HTTP date reads as the seconds until it, a past one as none; the wait is capped,
    # and a header that is neither falls back to the doubling backoff.
    later = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)
    past = format_datetime(datetime(2000, 1, 1, tzinfo=UTC), usegmt=True)
    for retry_after, wait in (("600", 60.0), (later, 60.0), (past, 0.0), ("soon", 1.0)):
        assert backoff(0, httpx.Response(429, headers={"Retry-After": retry_after})) == wait


def test_the_audit_sample_is_seeded_and_blind(
    srv: ParityServer, judge: Judge, tmp_path: Path
) -> None:
    items = [bj.PoolItem(f"q{n % 7}", f"{LINK}{n}", f"doc:{n}", "docs", 1, 1) for n in range(40)]
    items += [bj.PoolItem("q0", f"{LINK}none", None, "", 2, None)]
    first = bj.draw_audit(items, 0.2, seed=3)
    assert first == bj.draw_audit(list(reversed(items)), 0.2, seed=3)
    assert len(first) == math.ceil(0.2 * 40) and all(a.address for a in first)
    assert {a.audit_id for a in first} != {a.audit_id for a in bj.draw_audit(items, 0.2, seed=4)}
    assert len(bj.draw_audit(items[:10], 0.7, seed=3)) == 7

    out = tmp_path / "out"
    assert judged(out, "--human-audit-share", "0.5") == 0
    drawn = rows(out / "audit.jsonl")
    assert len(drawn) == math.ceil(0.5 * 12)  # s2's excluded document has no text
    for d in drawn:
        assert set(d) == {"audit_id", "query_id", "query", "address", "link"}
    for name in ("audit.jsonl", "judged.jsonl"):
        assert stat.S_IMODE((out / name).stat().st_mode) == 0o600
    assert report(out)["judged"]["audit"]["drawn"] == len(drawn)
    for share in ("0", "1.5", "x"):
        with pytest.raises(SystemExit) as e:
            judged(out, "--human-audit-share", share)
        assert e.value.code == 2


def test_agreement_from_labels(
    srv: ParityServer, judge: Judge, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    drawn = {a: bj.AuditItem(a, "q", f"{LINK}{a}", f"doc:{a}") for a in ("a1", "a2", "a3", "a4")}
    labels = tmp_path / "labels.jsonl"
    votes = [("a1", 2, "p"), ("a1", 2, "q"), ("a1", 0, "r"), ("a2", 1, "p"), ("a2", 0, "q")]
    votes += [("a3", 0, "p")]
    labels.write_text(
        "".join(json.dumps({"audit_id": a, "grade": g, "labeler": w}) + "\n" for a, g, w in votes)
    )
    assert bj.majority(bj.read_labels(labels), drawn) == {"a1": 2, "a3": 0}  # a2's tie drops it
    row = bj.agreement("all", [(2, 2), (1, 0), (0, 0), (2, 1)])
    assert (row["labelled"], row["exact"], row["binary"]) == (4, 0.5, 0.75)
    assert row["exact_lower"] == round(wilson_lower(2, 4), 4)
    assert row["binary_lower"] == round(wilson_lower(3, 4), 4)
    assert row["confusion"] == {"0/0": 1, "1/0": 1, "2/1": 1, "2/2": 1}
    none = bj.agreement("all", [])
    assert [none[k] for k in ("exact", "exact_lower", "binary", "binary_lower")] == [None] * 4
    labels.write_text(json.dumps({"audit_id": "zz", "grade": 1, "labeler": "p"}) + "\n")
    with pytest.raises(replay.InputError, match="labels file names zz, which this seed did not"):
        bj.majority(bj.read_labels(labels), drawn)

    out = tmp_path / "out"
    assert judged(out) == 0
    labelled = label_all(out, grade=1)
    again = tmp_path / "again"
    extra = ("--from-judged", str(out / "judged.jsonl"), "--human-audit-labels", str(labelled))
    assert baseline_replay.main(argv(again, *extra)) == 0
    audit = report(again)["judged"]["audit"]
    assert audit["drawn"] == audit["labelled"] == 3
    assert [a["scope"] for a in audit["agreement"]] == ["all", "semantic"]
    for name in ("parity-report.json", "parity-report.md"):
        assert "rater-7f3a" not in (again / name).read_text()
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"audit_id": "zz", "grade": 1, "labeler": "p"}) + "\n")
    capsys.readouterr()
    refused = ("--from-judged", str(out / "judged.jsonl"), "--human-audit-labels", str(bad))
    assert baseline_replay.main(argv(tmp_path / "bad", *refused)) == 2
    assert "labels file names zz, which this seed did not draw" in capsys.readouterr().err
    # The second step draws the sample again with the share the judged file records.
    half = tmp_path / "half"
    assert judged(half, "--human-audit-share", "0.5") == 0
    assert {r["audit_share"] for r in rows(half / "judged.jsonl")} == {0.5}
    reread = tmp_path / "reread"
    assert baseline_replay.main(argv(reread, "--from-judged", str(half / "judged.jsonl"))) == 0
    assert report(reread)["judged"]["audit"]["drawn"] == len(rows(half / "audit.jsonl")) == 6
    mixed = tmp_path / "mixed.jsonl"
    edited = rows(half / "judged.jsonl")
    edited[0]["audit_share"] = 0.2
    mixed.write_text("".join(json.dumps(r) + "\n" for r in edited))
    capsys.readouterr()
    assert baseline_replay.main(argv(tmp_path / "other", "--from-judged", str(mixed))) == 2
    assert f"--from-judged {mixed} records no one audit share" in capsys.readouterr().err
    assert not (tmp_path / "other").exists()


def test_gate_needs_labels_and_is_advisory_without_snapshot(
    srv: ParityServer,
    judge: Judge,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "out"
    assert judged(out) == 0
    capsys.readouterr()
    # Loom must beat the baseline by 1 pp; the two systems tie, so the interval falls short.
    reuse = ["--from-judged", str(out / "judged.jsonl"), "--gate", "--gate-min-delta", "1"]
    assert baseline_replay.main(argv(tmp_path / "unlabelled", *reuse)) == 1
    assert REFUSED_GATE.format(drawn=3) in capsys.readouterr().err
    assert "judged" in report(tmp_path / "unlabelled")  # the other reports still print

    reuse += ["--human-audit-labels", str(label_all(out))]
    trusted = json.loads(SNAPSHOT.read_text())

    def run(name: str, fingerprint: str | None) -> tuple[int, dict[str, Any]]:
        extra: tuple[str, ...] = ()
        if fingerprint:
            snapshot = tmp_path / f"{name}-snapshot.json"
            snapshot.write_text(json.dumps({**trusted, "fingerprint": fingerprint}))
            extra = ("--trust-snapshot", str(snapshot))
        code = baseline_replay.main(argv(tmp_path / name, *reuse, *extra))
        return code, report(tmp_path / name)["judged"]

    # Four queries are too few for the interval alone: the sign-flip test does not confirm
    # its fail, so even a trusted judge's gate reads unresolved.
    for name, fingerprint, verdict, statistical in (
        ("few", None, "advisory", "unresolved"),
        ("few-trusted", FP, "unresolved", None),
    ):
        code, block = run(name, fingerprint)
        ndcg = gate(block, "semantic", "ndcg")
        assert (code, ndcg["verdict"], ndcg["statistical_verdict"]) == (0, verdict, statistical)
        assert ndcg["small_sample"]["side"] == "less" and ndcg["small_sample"]["confirms"] is False
    # A class of FEW_CLUSTERS queries carries the interval's verdict alone, as the fixture's
    # four do with the rule lifted.
    monkeypatch.setattr(_gate, "FEW_CLUSTERS", 0)
    code, block = run("advisory", None)
    ndcg = gate(block, "semantic", "ndcg")
    assert (code, ndcg["verdict"], ndcg["statistical_verdict"]) == (0, "advisory", "fail")
    assert ndcg["trust"] == f"no trust snapshot for {FP}"
    for fingerprint, want, verdict in ((FP, 1, "fail"), ("jf1:" + "0" * 32, 0, "advisory")):
        code, block = run(f"snapshot-{want}", fingerprint)
        assert code == want
        assert gate(block, "semantic", "ndcg")["verdict"] == block["verdict"] == verdict


def test_pairwise_runs_both_orders_length_matched(
    srv: ParityServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    j = Judge(better=lambda first, second: "1").install(monkeypatch)  # the first, either way
    out = tmp_path / "out"
    assert judged(out, "--pairwise") == 0
    compared = j.comparisons()
    assert len(compared) == 2 * 4
    by_pair: dict[frozenset[str], list[tuple[str, str]]] = {}
    for first, second in compared:
        assert len(first) == len(second) <= bj.ANSWER_CHARS
        by_pair.setdefault(frozenset((first, second)), []).append((first, second))
    for shown in by_pair.values():
        if len(shown) == 2:  # two distinct lists: each shown first once
            assert shown[0] == shown[1][::-1]
    [row] = report(out)["judged"]["pairwise"]
    assert (row["compared"], row["ties"], row["wins"], row["losses"]) == (4, 4, 0, 0)
    # A judge that prefers whichever list it reads first tells no verdict in either order.
    assert (row["order_dependent"], row["position_consistency"], row["broken"]) == (4, 0.0, 0)
    assert bj.outcome("1", "1") == "tie" and bj.outcome("1", "2") == "baseline"
    assert bj.outcome("2", "1") == "loom" and bj.outcome(None, "1") is None
    long, short = "word " * 2000, "a few words"
    a, b = bj.length_matched(long, short)
    assert (a, b) == (long[: len(short)], short)
    a, b = bj.length_matched(long, long + "more")
    assert len(a) == len(b) == bj.ANSWER_CHARS
    broken = {("s1", "baseline_first"): None, ("s1", "loom_first"): "1"}
    assert bj._pairwise_rows({"semantic": ["s1", "s2"]}, broken)[0]["broken"] == 1


def test_from_judged_reuses_and_checks_one_fingerprint(
    srv: ParityServer,
    judge: Judge,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "out"
    assert judged(out, "--pairwise") == 0
    sent = len(judge.requests)
    again = tmp_path / "again"
    extra = ("--from-judged", str(out / "judged.jsonl"), "--pairwise")
    assert baseline_replay.main(argv(again, *extra)) == 0
    assert len(judge.requests) == sent
    first, second = report(out)["judged"], report(again)["judged"]
    assert {**first, "judge_model": ""} == second
    # The judge the file names may be named again, and no other.
    named = tmp_path / "named"
    assert baseline_replay.main(argv(named, *extra, "--judge-model", MODEL)) == 0
    assert report(named)["judged"] == first
    other = fingerprint_of("baseline_judged", models=("acme-judge-small",))
    capsys.readouterr()
    assert baseline_replay.main(argv(named, *extra, "--judge-model", "acme-judge-small")) == 2
    assert f"--judge-model acme-judge-small judges as {other}, not as {FP}" in (
        capsys.readouterr().err
    )
    # The judgements of another replay: here one of other k, whose pool differs.
    capsys.readouterr()
    assert baseline_replay.main(argv(tmp_path / "k2", *extra, "--k", "2")) == 2
    assert "is of another replay" in capsys.readouterr().err
    assert not (tmp_path / "k2").exists()
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    capsys.readouterr()
    assert baseline_replay.main(argv(tmp_path / "empty", "--from-judged", str(empty))) == 2
    assert f"{empty}: no judge fingerprint" in capsys.readouterr().err
    mixed = tmp_path / "mixed.jsonl"
    lines = (out / "judged.jsonl").read_text().splitlines()
    lines[0] = json.dumps({**json.loads(lines[0]), "judge": other})
    mixed.write_text("\n".join(lines) + "\n")
    capsys.readouterr()
    assert baseline_replay.main(argv(tmp_path / "mixed", "--from-judged", str(mixed))) == 2
    err = capsys.readouterr().err
    assert FP in err and other in err
    assert not (tmp_path / "mixed").exists()
    # A judgement of a document the replay did not pool, and a query compared in one order;
    # the first line, of another judge, left out.
    unpooled = [json.dumps({**json.loads(lines[1]), "link": f"{LINK}elsewhere"}), *lines[2:]]
    one_order = lines[1:-1]  # the last comparison's second order
    for name, kept, extra, line in (
        ("unpooled", unpooled, (), "judgement 1 is not of a document or a query this replay"),
        ("one-order", one_order, ("--pairwise",), "holds no order-swapped comparison of query s4"),
    ):
        edited = tmp_path / f"{name}.jsonl"
        edited.write_text("\n".join(kept) + "\n")
        assert (
            baseline_replay.main(argv(tmp_path / name, "--from-judged", str(edited), *extra)) == 2
        )
        assert line in capsys.readouterr().err
        assert not (tmp_path / name).exists()

    # A phase that judged nothing still names its judge, its replay and its share, so its
    # second step reads back as one, where an empty file names no judge.
    async def no_text(*_: Any) -> dict[str, dict[str, str]]:
        return {}

    monkeypatch.setattr(bj, "read_texts", no_text)
    nothing = tmp_path / "nothing"
    assert judged(nothing) == 0
    assert judgements(nothing) == []
    reread = argv(tmp_path / "reread", "--from-judged", str(nothing / "judged.jsonl"))
    assert baseline_replay.main(reread) == 0
    first = report(nothing)["judged"]
    assert report(tmp_path / "reread")["judged"] == {**first, "judge_model": ""}
    assert first["audit"]["drawn"] == 0 and first["gates"] == []


@pytest.mark.parametrize("interrupt", [asyncio.CancelledError, KeyboardInterrupt])
def test_an_interrupted_judged_phase_keeps_its_judgements_and_the_replays_report(
    interrupt: type[BaseException],
    srv: ParityServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[str] = []

    def grade(address: str) -> int:
        asked.append(address)
        if len(asked) == 3:
            raise interrupt  # an interrupt while the third grade is asked for
        return by_suffix(address)

    Judge(grade).install(monkeypatch)
    out = tmp_path / "out"
    assert judged(out, "--judge-workers", "1") == 130
    *made, last = judgements(out)
    assert last == {"stopped": True, "judge": FP, "replay": made[0]["replay"], "audit_share": 0.2}
    kept = {r["link"].removeprefix(LINK) for r in made}
    assert {a.removeprefix("doc:") for a in asked[:2]} <= kept
    assert asked[2].removeprefix("doc:") not in kept
    assert {r["judge"] for r in made} == {FP}
    written = report(out)
    assert written["complete"] and "judged" not in written
    assert not (out / "audit.jsonl").exists()
    assert "parity: interrupted after the replay" in capsys.readouterr().err
    # Read back, the judgements of a stopped phase would leave the rest unjudged.
    reused = ("--from-judged", str(out / "judged.jsonl"))
    assert baseline_replay.main(argv(tmp_path / "again", *reused)) == 2
    assert "stopped part way; judge again with --judge" in capsys.readouterr().err
    assert not (tmp_path / "again").exists()


def test_report_is_deterministic_and_text_free(
    srv: ParityServer, judge: Judge, tmp_path: Path
) -> None:
    assert judged(tmp_path / "one", "--pairwise") == 0
    assert judged(tmp_path / "two", "--pairwise") == 0
    for name in ("parity-report.json", "parity-report.md", "judged.jsonl", "audit.jsonl"):
        assert (tmp_path / "one" / name).read_bytes() == (tmp_path / "two" / name).read_bytes()
    texts = [q.query for q in read_recording(RECORDING).queries]
    for name in ("parity-report.json", "parity-report.md"):
        written = (tmp_path / "one" / name).read_text()
        assert BODY not in written
        assert not [t for t in texts if t in written]
    shutil.rmtree(tmp_path / "two")
    assert judged(tmp_path / "two", "--show-queries") == 0
    shown = {r["id"]: r.get("query") for r in report(tmp_path / "two")["judged"]["rows"]}
    assert shown["s1"] == "how do we rotate the signing keys"
    assert BODY not in (tmp_path / "two" / "parity-report.json").read_text()
