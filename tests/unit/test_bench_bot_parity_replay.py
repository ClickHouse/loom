"""The headless bot parity replay offline: its questions file, the overlap of the cited
sets, and a run against a fake server, which fails when a bot answer cites a namespace
outside the token's roles. No model call."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import bot_parity_replay as replay

TOKENS = {"PERSON_TOKEN": "p-token", "BOT_TOKEN": "b-token", "DELEGATED_TOKEN": "d-token"}


def _server(
    cited: dict[str, list[tuple[str, str]]], *, times_out: str = "", asked: list[str] | None = None
) -> httpx.MockTransport:
    """Each token's `/v1/whoami` roles (`support`) and the documents its answers cite; the
    `times_out` caller's question gets no response. `asked` gets each question's session
    protection header."""
    who = {"p-token": "person", "b-token": "bot", "d-token": "delegated"}

    def answer(request: httpx.Request) -> httpx.Response:
        caller = who[request.headers["Authorization"].removeprefix("Bearer ")]
        if request.url.path == "/v1/whoami":
            return httpx.Response(200, json={"ns_roles": {"support": "viewer"}})
        if asked is not None:
            asked.append(request.headers.get("X-Loom-Session-Protection", ""))
        if caller == times_out:
            raise httpx.ReadTimeout("no answer", request=request)
        citations = [{"kind": "doc", "namespace": ns, "ref": ref} for ns, ref in cited[caller]]
        return httpx.Response(200, json={"answer": "...", "citations": citations})

    return httpx.MockTransport(answer)


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cited: dict[str, list[tuple[str, str]]],
    *,
    times_out: str = "",
    asked: list[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    for name, token in TOKENS.items():
        monkeypatch.setenv(name, token)
    transport = _server(cited, times_out=times_out, asked=asked)
    real = httpx.Client
    monkeypatch.setattr(replay.httpx, "Client", lambda **kw: real(transport=transport, **kw))
    questions = tmp_path / "q.jsonl"
    questions.write_text(json.dumps({"id": "refunds", "question": "How are refunds made?"}))
    argv = ["--server", "https://loom.example.com", "--questions", str(questions)]
    argv += ["--org", "acme", "--namespace", "support", "--out", str(tmp_path / "out")]
    code = replay.main(argv)
    return code, json.loads((tmp_path / "out" / "bot-parity.json").read_text())


def test_a_run_reports_the_overlap_of_each_pair_of_callers(monkeypatch, tmp_path) -> None:
    runbook, roster = ("support", "gdrive:runbook"), ("support", "gdrive:roster")
    cited = {"person": [runbook, roster], "bot": [roster], "delegated": [runbook, roster]}
    code, report = _run(monkeypatch, tmp_path, cited)
    assert code == 0 and report["outside_roles"] == []
    assert report["overlap"] == {"person/bot": 0.5, "person/delegated": 1.0, "bot/delegated": 0.5}


def test_every_question_declares_session_protection(monkeypatch, tmp_path) -> None:
    """Fails when a question is asked without `X-Loom-Session-Protection: v1`: its answer
    then reads no mirrored copy, and every pair of callers agrees on citing none."""
    asked: list[str] = []
    cited: dict[str, list[tuple[str, str]]] = {caller: [] for caller in replay.CALLERS}
    code, _ = _run(monkeypatch, tmp_path, cited, asked=asked)
    assert code == 0 and asked == ["v1"] * len(replay.CALLERS)


def test_a_timed_out_answer_is_reported_and_keeps_the_others(monkeypatch, tmp_path) -> None:
    """Fails when a caller's timeout ends the run before the report is written, losing
    every answer already paid for."""
    runbook = ("support", "gdrive:runbook")
    cited = {"person": [runbook], "bot": [runbook], "delegated": [runbook]}
    code, report = _run(monkeypatch, tmp_path, cited, times_out="bot")
    assert code == 0
    (row,) = report["answers"]
    assert row["bot"] == {"status": 0, "cited": [], "error": "ReadTimeout"}
    assert row["person"]["cited"] == [list(runbook)]
    assert report["overlap"] == {"person/bot": None, "person/delegated": 1.0, "bot/delegated": None}


def test_a_bot_answer_citing_outside_its_roles_fails_the_run(monkeypatch, tmp_path) -> None:
    plans = ("plans", "gdrive:quarterly")
    cited = {"person": [], "bot": [plans], "delegated": []}
    code, report = _run(monkeypatch, tmp_path, cited)
    assert code == 1
    assert report["outside_roles"] == [{"id": "refunds", "caller": "bot", "cited": "plans"}]


def test_a_question_needs_its_text_and_a_namespace(tmp_path) -> None:
    path = tmp_path / "q.jsonl"
    path.write_text('{"question": "Who owns billing?", "namespace": "billing"}\n\n')
    assert replay._questions(path, "") == [
        {"id": "1", "question": "Who owns billing?", "namespace": "billing"}
    ]
    path.write_text('{"question": "Who owns billing?"}\n')
    with pytest.raises(ValueError, match="no namespace"):
        replay._questions(path, "")
    path.write_text('{"id": "x"}\n')
    with pytest.raises(ValueError, match="a question"):
        replay._questions(path, "support")
