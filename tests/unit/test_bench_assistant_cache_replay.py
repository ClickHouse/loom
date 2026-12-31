"""The prompt-cache replay's verdicts on built arms, its golden match, and its fixture."""

from __future__ import annotations

import email.message
import io
import urllib.error
import urllib.request
from typing import Any

import pytest

from bench import assistant_cache_replay as replay
from bench.assistant_cache_replay import Arm, Counts, Ledger, Question


def _arm(name: str, *, cost: float, matches: int = 18, errors: int = 0) -> Arm:
    return Arm(name, answers=20 - errors, errors=errors, matches=matches, cost_usd=cost)


@pytest.mark.parametrize(
    ("cached", "uncached", "expected"),
    [
        # 40% cheaper with one match fewer: within the allowance.
        (_arm("cached", cost=0.6, matches=17), _arm("uncached", cost=1.0), "pass"),
        (_arm("cached", cost=0.65), _arm("uncached", cost=1.0), "pass"),
        # Not cheaper enough.
        (_arm("cached", cost=0.75), _arm("uncached", cost=1.0), "fail"),
        # Cheaper, but two matches fewer.
        (_arm("cached", cost=0.5, matches=16), _arm("uncached", cost=1.0), "fail"),
        # An errored question in either arm gives no verdict.
        (_arm("cached", cost=0.5, errors=1), _arm("uncached", cost=1.0), "withheld"),
        (_arm("cached", cost=0.5), _arm("uncached", cost=1.0, errors=1), "withheld"),
        (_arm("cached", cost=0.5, errors=20), _arm("uncached", cost=1.0), "withheld"),
    ],
)
def test_the_verdict(cached: Arm, uncached: Arm, expected: str) -> None:
    assert replay.verdict(cached, uncached) == expected


def test_the_saving_compares_the_mean_cost_an_answer() -> None:
    # The totals differ by 60% and the means by 20%: the saving is judged on the means.
    cached = Arm("cached", answers=10, errors=0, matches=9, cost_usd=0.4)
    uncached = Arm("uncached", answers=20, errors=0, matches=9, cost_usd=1.0)
    assert cached.mean_cost == pytest.approx(0.04) and uncached.mean_cost == pytest.approx(0.05)
    assert replay.verdict(cached, uncached) == "fail"
    assert replay.verdict(cached, uncached, min_saving=0.15) == "pass"


@pytest.mark.parametrize(
    ("greeting", "question", "expected"),
    [
        # The question read 80% of the prefix the greeting had cached, though the greeting
        # read most of it from an earlier answer and wrote only its own tail.
        (Counts(900, 100, 1), Counts(800, 50, 1), "pass"),
        (Counts(0, 1000, 1), Counts(800, 50, 1), "pass"),
        (Counts(900, 100, 1), Counts(799, 50, 1), "fail"),
        (Counts(0, 0, 1), Counts(0, 0, 1), "withheld"),
        # A second turn reads what its own answer's first turn wrote.
        (Counts(0, 1000, 1), Counts(2000, 50, 2), "withheld"),
        (Counts(500, 1000, 2), Counts(800, 50, 1), "withheld"),
    ],
)
def test_the_pair_verdict(greeting: Counts, question: Counts, expected: str) -> None:
    assert replay.pair_verdict(greeting, question) == expected


def test_a_match_needs_the_golden_support_and_every_ref_verified() -> None:
    question = Question("q", "?", "supported", ("acme/a.md", "acme/b.md"))
    cited = [{"ref": "acme/a.md", "verified": True}, {"ref": "acme/b.md", "verified": True}]
    assert replay.matches({"support": "supported", "citations": cited}, question)
    assert not replay.matches({"support": "unsupported", "citations": cited}, question)
    unverified = [cited[0], {"ref": "acme/b.md", "verified": False}]
    assert not replay.matches({"support": "supported", "citations": unverified}, question)
    abstained = Question("none", "?", "none", ())
    assert replay.matches({"support": "none", "citations": []}, abstained)


def test_the_fixture_holds_twenty_golden_questions_over_its_documents() -> None:
    docs, questions = replay.load_fixture()
    uris = {doc["source_uri"] for doc in docs}
    assert len(docs) == 30 == len(uris)
    assert all(doc["content"].strip() and doc["title"] for doc in docs)
    assert len(questions) == 20 == len({q.id for q in questions})
    for q in questions:
        assert q.question.strip() and q.support in {"supported", "none"}
        assert set(q.refs) <= uris and bool(q.refs) == (q.support == "supported")


def test_the_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        replay.main(["--help"])
    assert e.value.code == 0
    assert "--pair" in capsys.readouterr().out


def test_a_route_without_cache_markers_is_withheld_before_any_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    posted: list[str] = []
    monkeypatch.setattr(
        replay.Server, "setting", lambda self, name: {"name": name, "value": "openai"}
    )
    monkeypatch.setattr(replay.Server, "post", lambda self, path, body, **_: posted.append(path))
    assert replay.main(["--org", "acme"]) == 3
    assert posted == []
    assert "verdict: withheld" in capsys.readouterr().out


LEDGER = Ledger("https://clickhouse.example.com:8443", "reader", "", "acme_ledger")


def _refused(request: urllib.request.Request, timeout: float) -> Any:
    body = io.BytesIO(b"Code: 497. Not enough privileges")
    raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", email.message.Message(), body)


def test_a_clickhouse_refusal_of_the_ledger_read_names_its_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", _refused)
    with pytest.raises(SystemExit, match="ClickHouse HTTP 403: Code: 497"):
        replay.ledger_counts(LEDGER, "acme", "bench-cache-pair-acme", 2)


def test_the_ledger_read_names_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[bytes] = []

    def empty(request: urllib.request.Request, timeout: float) -> Any:
        assert isinstance(request.data, bytes)
        sent.append(request.data)
        return io.BytesIO(b"")

    monkeypatch.setattr(urllib.request, "urlopen", empty)
    assert replay.ledger_counts(LEDGER, "acme", "bench-cache-pair-acme", 0) == []
    (sql,) = sent
    assert b"FROM acme_ledger.agent_events " in sql


def test_a_pair_run_whose_ledger_read_is_refused_stops_before_any_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[str] = []
    monkeypatch.setattr(
        replay.Server, "setting", lambda self, name: {"name": name, "value": "anthropic"}
    )
    monkeypatch.setattr(replay.Server, "post", lambda self, path, body, **_: posted.append(path))
    monkeypatch.setattr(urllib.request, "urlopen", _refused)
    argv = ["--org", "acme", "--pair", "--ch-url", LEDGER.url]
    with pytest.raises(SystemExit, match="ClickHouse HTTP 403"):
        replay.main(argv)
    assert posted == []


def test_a_database_name_that_is_not_an_identifier_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as e:
        replay.main(["--org", "acme", "--ch-database", "loom.agent_events --"])
    assert e.value.code == 2
    assert "is not a database name" in capsys.readouterr().err
