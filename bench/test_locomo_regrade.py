"""Exercise archive-only scoring through the provider's HTTP boundary."""

import argparse
import asyncio
import csv
import json

import httpx
import pytest

from bench import locomo_regrade as rg


def archives(tmp_path):
    args = argparse.Namespace(
        external=tmp_path / "external.csv",
        ask=tmp_path / "ask.csv",
        plan=False,
        cache=tmp_path / "cache.db",
        judge_model="test-judge",
    )
    for reader, path in (("external", args.external), ("ask", args.ask)):
        rows = []
        for i, (cat, generated) in enumerate(
            (
                ("1", "full" if reader == "ask" else "partial"),
                ("2", "same"),
                ("5", "unknown" if reader == "ask" else "guess"),
            )
        ):
            rows.append(
                dict(
                    sample_id="c1",
                    question_index=str(i),
                    category=cat,
                    question=f"Question {i}?",
                    gold="" if cat == "5" else "reference",
                    generated=generated,
                    reader=reader,
                    label="CORRECT",
                )
            )
        with path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows if reader == "external" else reversed(rows))
    return args


@pytest.mark.parametrize("failure", [503, "ambiguous"])
def test_regrade_resumes_and_excludes_unpaired_labels(tmp_path, monkeypatch, capsys, failure):
    args = archives(tmp_path)
    monkeypatch.setenv("BENCH_OPENAI_API_KEY", "local-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://test.invalid/v1")
    requests = []

    def handle(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"]
        answer = prompt.split("Generated answer: ")[1].split("\n")[0]
        requests.append(answer)
        if len(requests) == 2 and isinstance(failure, int):
            return httpx.Response(failure)
        label = "WRONG" if answer in ("partial", "guess") else "CORRECT"
        if answer in ("unknown", "guess"):
            assert "abstains" in prompt and "Gold answer:" not in prompt
        else:
            assert "every substantive item" in prompt
        content = "unclear" if len(requests) == 2 and failure == "ambiguous" else label
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        rg.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handle), **kw)
    )
    args.plan = True
    assert asyncio.run(rg.run(args)) == 0
    assert json.loads(capsys.readouterr().out)["distinct_requests"] == 5
    assert not args.cache.exists() and not requests
    args.plan = False
    assert asyncio.run(rg.run(args)) == 1
    partial = json.loads(capsys.readouterr().out)
    assert partial["error"] and not partial["all_requests_graded"]
    assert partial["http_requests_this_run"] == 2
    assert partial["metrics"]["qa"]["scored_pairs"] == 0
    assert partial["rows"][0]["external"] == "WRONG"
    assert partial["rows"][0]["ask"] is None
    assert asyncio.run(rg.run(args)) == 0
    complete = json.loads(capsys.readouterr().out)
    assert requests == ["partial", "full", "full", "same", "guess", "unknown"]
    assert complete["all_requests_graded"] and complete["attempted_this_run"] == 4
    qa = complete["metrics"]["qa"]
    assert qa["scored_pairs"] == 2 and qa["delta_pp"] == 50
    assert qa["categories"]["1"] == dict(
        total_pairs=1,
        scored_pairs=1,
        external_correct=0,
        ask_correct=1,
        ask_only_correct=1,
        external_only_correct=0,
    )
    adv = complete["metrics"]["adversarial_abstention"]
    assert adv["scored_pairs"] == 1 and adv["delta_pp"] == 100
    assert all(
        v["wire_settings"][0]["model"] == args.judge_model for v in complete["grades"].values()
    )
    assert asyncio.run(rg.run(args)) == 0
    assert json.loads(capsys.readouterr().out)["attempted_this_run"] == 0
    args.judge_model = "another-judge"
    assert asyncio.run(rg.run(args)) == 0
    assert json.loads(capsys.readouterr().out)["attempted_this_run"] == 5


@pytest.mark.parametrize(
    "fault", ["duplicate", "missing", "category", "gold", "question", "reader"]
)
def test_archive_mismatch_fails_before_spending(tmp_path, fault):
    args = archives(tmp_path)
    with args.ask.open(newline="") as f:
        rows = list(csv.DictReader(f))
    if fault == "duplicate":
        rows.append(rows[0])
    elif fault == "missing":
        rows.pop()
    else:
        rows[0][fault] = "1" if fault == "category" else "changed"
    with args.ask.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(ValueError):
        asyncio.run(rg.run(args))
    assert not args.cache.exists()


def test_archived_reader_failure_has_no_score(tmp_path):
    args = archives(tmp_path)
    with args.ask.open(newline="") as f:
        rows = list(csv.DictReader(f))
    rows[0].update(label="ERROR", generated="")
    with args.ask.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    pairs, prompts = rg.pair_archives(args.external, args.ask)
    answers = {ident: {"label": "CORRECT"} for ident in prompts}
    report = rg.paired_report(pairs, answers)
    assert report["metrics"]["qa"]["scored_pairs"] == 2
    adv = report["metrics"]["adversarial_abstention"]["categories"]["5"]
    assert adv["total_pairs"] == 1 and adv["scored_pairs"] == 0
    assert report["rows"][-1]["ask_old"] == "ERROR"
    assert report["rows"][-1]["ask"] is None
