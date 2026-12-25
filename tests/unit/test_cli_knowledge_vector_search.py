"""`loom knowledge vector-search status|set`: the op body each command sends and what
it prints.

A defect these fail on: a `set` without `--apply` that changes the method, a status
that prints the index's time without its recall, a reference line invented where the
benchmark has no row, a method outside the closed set sent to the server, a
`set --json` that words the answer or drops a field of it, a `--json` that turns a
dry run into a write, a status that leaves out a vector class's default, and a state
line, a status's or a set's, that words a phase or its sentence apart from the dashboard.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_source
from server.cli import knowledge_vector_search as cli
from tests.unit.cli_notes import NOTED, NOTES

Call = tuple[str, dict[str, Any]]
PHASES = json.loads(
    (Path(__file__).resolve().parents[2] / "frontend/src/lib/vectorPhase.fixture.json").read_text(
        encoding="utf-8"
    )
)


def _answer(**over: Any) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "method": "brute_force",
        "state": "off",
        "serving": False,
        "reason": "",
        "detail": "",
        "embedding_model": "m",
        "embedding_dim": 3072,
        "chunks_live": 1_200_000,
        "chunks_indexed": 0,
        "dead_share": 0.0,
        "parts": 0,
        "checked_recall": None,
        "built_at": None,
        "verified_at": None,
        "index_bytes": 0,
        "memory_bytes": 0,
        "estimate": {"storage_bytes": 8 << 30, "memory_bytes": 3 << 29, "build_seconds": 1500},
        "reference": {
            "chunks": 1_000_000,
            "dims": 3072,
            "recall_hnsw": 0.972,
            "recall_brute_force": 1.0,
            "p95_hnsw_ms": 41.0,
            "p95_brute_force_ms": 612.4,
        },
        "eligible": True,
        "refusal": "",
        "changed": False,
    }
    return answer | over


class _Calls(list[Call]):
    """Each op a command sent, and the answer the next one is shown."""

    answer: dict[str, Any]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    """The ops a command sends; each answer is shown as the shared caller shows it."""
    seen = _Calls()
    seen.answer = _answer()

    def _call(
        args: Any, op: str, body: dict[str, Any], show: Callable[[dict[str, Any]], None] | None
    ) -> int:
        seen.append((op, body))
        if show is not None:
            show(seen.answer)
        return 0

    monkeypatch.setattr(cli, "_call", _call)
    return seen


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_vector_search_cli(parser.add_subparsers(required=True))
    return parser.parse_args(["vector-search", *argv])


def test_set_without_apply_sends_a_dry_run(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _parse("set", "--namespace", "docs", "hnsw")
    assert args.func(args) == 0
    assert calls == [("knowledge.vector_search_set", {"method": "hnsw", "dry_run": True})]
    out = capsys.readouterr().out
    assert out.startswith("Dry run: nothing changed.")
    assert "(p95, default search)" in out and "8.0 GiB more storage" in out

    calls.answer = _answer(
        method="hnsw", state="building", reason="building", detail="Why.", changed=True
    )
    args = _parse("set", "--namespace", "docs", "hnsw", "--apply")
    assert args.func(args) == 0
    assert calls[1] == ("knowledge.vector_search_set", {"method": "hnsw", "dry_run": False})
    # The state line is the status's, in the dashboard's words.
    assert capsys.readouterr().out.splitlines()[:2] == [
        "Method: hnsw (set)",
        "State: Building: Why.",
    ]
    args = _parse("set", "--namespace", "docs", "brute_force", "--apply")
    assert args.func(args) == 0
    assert calls[2] == ("knowledge.vector_search_set", {"method": "brute_force", "dry_run": False})


def test_a_dry_run_prints_the_refusal(calls: _Calls, capsys: pytest.CaptureFixture[str]) -> None:
    refusal = "This namespace has 41,200 chunks. The index is offered from 200,000."
    calls.answer = _answer(eligible=False, refusal=refusal)
    args = _parse("set", "--namespace", "docs", "hnsw")
    assert args.func(args) == 0
    assert f"hnsw may not be set: {refusal}" in capsys.readouterr().out


def test_status_prints_recall_beside_time(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """One sentence holds both methods' recall and both times, so neither figure is
    read without the other."""
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert calls == [("knowledge.vector_search_status", {})]
    out = capsys.readouterr().out
    assert (
        "Benchmark at 1,000,000 chunks of 3,072 dimensions (synthetic vectors): brute force "
        "found 1,000 of every 1,000 true top-ten results in 612 ms; the HNSW index found 972 "
        "in 41 ms (p95, default search)."
    ) in out
    assert out.splitlines()[0] == "Method: brute_force (Brute force (full scan))"
    assert "about 25 min to build" in out and "hnsw may be set." in out


def test_status_of_an_index_prints_its_state_and_its_checked_recall(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    calls.answer = _answer(
        method="hnsw",
        state="building",
        reason="merging",
        detail="ClickHouse is merging the index's parts.",
        chunks_indexed=900_000,
        parts=7,
        checked_recall=0.9933,
        index_bytes=7 << 30,
        memory_bytes=1 << 30,
    )
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "State: Building (merging): ClickHouse is merging the index's parts." in out
    assert "900,000 of 1,200,000 chunks indexed in 7 parts" in out
    assert "7.0 GiB on disk, 1.0 GiB loaded" in out and "0.993" in out


def test_status_of_a_serving_index_says_which_searches_it_serves(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """`serving` is decided for the search that sets only its query, and the line says so."""
    calls.answer = _answer(method="hnsw", state="ready", serving=True)
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == "State: Ready, serving searches that set only their query"


def test_status_prints_one_line_a_replica(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cold replica says searches read the scan; a restart's load time is printed."""
    calls.answer = _answer(
        method="hnsw",
        state="ready",
        reason="warming",
        detail="Why.",
        replicas=[
            {
                "replica": "1",
                "warm": True,
                "warmed_at": "2026-01-02T03:04:05Z",
                "warmup_seconds": 12.5,
            },
            {
                "replica": "2",
                "warm": True,
                "warmed_at": "2026-01-02T03:04:06Z",
                "warmup_seconds": None,
            },
            {"replica": "3", "warm": False, "warmed_at": None, "warmup_seconds": None},
        ],
    )
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == "State: Loading on replicas: Why."
    at = lines.index(
        "Replica 1: warm since 2026-01-02T03:04:05Z, loaded in 12.5 s after a restart."
    )
    assert lines[at + 1] == "Replica 2: warm since 2026-01-02T03:04:06Z."
    assert lines[at + 2] == "Replica 3: cold, searches read the scan."


@pytest.mark.parametrize(
    ("reason", "limit", "line"),
    [
        ("held", "vector_index_memory_org_share_max", "Held by vector_index_memory_org_share_max"),
        (
            "queued",
            "vector_index_builds_in_flight",
            "Waiting for a build slot (vector_index_builds_in_flight)",
        ),
    ],
)
def test_status_of_a_waiting_build_names_the_setting(
    calls: _Calls, capsys: pytest.CaptureFixture[str], reason: str, limit: str, line: str
) -> None:
    calls.answer = _answer(
        method="hnsw", state="building", reason=reason, detail="Why.", budget_limit=limit
    )
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert capsys.readouterr().out.splitlines()[1] == f"State: {line}: Why."


def test_the_state_line_words_each_phase_as_the_dashboard_does(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """The phase words, each status's phase and whether its sentence is said are the
    fixture the dashboard's `vectorMethods.test.ts` reads too, so the two never word a
    status apart."""
    assert cli.PHASE_TEXT == PHASES["phase_text"]
    args = _parse("status", "--namespace", "docs")
    for case in PHASES["statuses"]:
        status = {k: v for k, v in case.items() if k not in ("phase", "with_detail")}
        said = (cli.phase(status), cli.with_detail(status))
        assert (status, said) == (status, (case["phase"], case["with_detail"]))
        calls.answer = _answer(**status, detail="Why.")
        assert args.func(args) == 0
        line = capsys.readouterr().out.splitlines()[1]
        assert line.startswith(f"State: {PHASES['phase_text'][case['phase']]}"), (status, line)
        assert line.endswith(": Why.") == case["with_detail"], (status, line)


def test_a_failed_build_answered_building_prints_the_phase_alone(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build whose graphs failed to build is answered with the building reason and
    sentence, which `Build failed` contradicts."""
    detail = "The index is being built. Searches use brute force until it is ready."
    calls.answer = _answer(method="hnsw", state="failed", reason="building", detail=detail)
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert capsys.readouterr().out.splitlines()[1] == "State: Build failed"


def test_an_index_turned_off_for_the_deployment_reads_turned_off(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    calls.answer = _answer(method="hnsw", state="off", reason="disabled", detail="Off.")
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert capsys.readouterr().out.splitlines()[1] == "State: Turned off (disabled): Off."


@pytest.mark.parametrize(
    ("counted", "words"),
    [
        ("observed", "1.0 GiB loaded (observed)."),
        ("block_capacity", "1.0 GiB loaded (block model)."),
    ],
)
def test_status_says_how_the_loaded_bytes_were_counted(
    calls: _Calls, capsys: pytest.CaptureFixture[str], counted: str, words: str
) -> None:
    calls.answer = _answer(
        method="hnsw", state="ready", serving=True, memory_bytes=1 << 30, memory_counted_by=counted
    )
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert words in capsys.readouterr().out


CLASS_DEFAULTS = [
    {"vector_class": "documents", "method": "hnsw", "exact_tables": []},
    {"vector_class": "memory", "method": "codes_first", "exact_tables": []},
    {"vector_class": "code", "method": "codes_first", "exact_tables": ["code_chunks_prefix"]},
    {"vector_class": "conversations", "method": "codes_first", "exact_tables": []},
    {"vector_class": "entities", "method": "codes_first", "exact_tables": []},
    {"vector_class": "tracker", "method": "codes_first", "exact_tables": []},
    {"vector_class": "other", "method": "codes_first", "exact_tables": ["events", "query_nodes"]},
]


def test_status_prints_every_class_default_and_its_exact_tables(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """One line names each class's default method, with the tables it reads exactly; a
    server that reports no defaults gets no line."""
    calls.answer = _answer(class_defaults=CLASS_DEFAULTS)
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert (
        "Class defaults: documents hnsw; memory codes_first; code codes_first (exact: "
        "code_chunks_prefix); conversations codes_first; entities codes_first; tracker "
        "codes_first; other codes_first (exact: events, query_nodes)"
    ) in capsys.readouterr().out.splitlines()
    calls.answer = _answer()
    assert args.func(args) == 0
    assert "Class defaults" not in capsys.readouterr().out


def test_a_width_without_a_benchmark_row_prints_no_figure(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    calls.answer = _answer(reference=None)
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "The benchmark has no row at this vector width." in out and "p95" not in out


def test_status_json_leaves_the_printing_to_the_shared_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no `show` the shared caller prints the op's answer as JSON."""
    shown: list[Any] = []
    monkeypatch.setattr(cli, "_call", lambda a, op, body, show: shown.append(show) or 0)
    args = _parse("status", "--namespace", "docs", "--json")
    assert args.func(args) == 0 and shown == [None]


def test_the_command_refuses_a_method_outside_the_set() -> None:
    with pytest.raises(SystemExit):
        _parse("set", "--namespace", "docs", "ivf")


REFUSAL = "This namespace has 41,200 chunks. The index is offered from 200,000."
SET_HNSW = ("set", "hnsw", "--namespace", "docs", "--org", "acme")


def _sent(dry_run: bool) -> list[Call]:
    """The one call `SET_HNSW` makes, as the shared caller sends it."""
    body = {"org": "acme", "namespace": "docs", "method": "hnsw", "dry_run": dry_run}
    return [("knowledge.vector_search_set", body)]


def _server(monkeypatch: pytest.MonkeyPatch, status: int, answer: dict[str, Any]) -> list[Call]:
    """The shared caller itself runs, against a server that answers every op with
    `answer`; each op and body it was sent is returned."""
    sent: list[Call] = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append((op, body))
        return status, answer

    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(knowledge_source, "post_op", post_op)
    return sent


def test_set_json_prints_the_ops_answer_and_stays_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json` sends a write, when the answer is worded as the text mode
    words it, when a field of it is dropped or changed, and when a dry run that reports
    `eligible: false` exits non-zero or writes on standard error."""
    answer = _answer(eligible=False, refusal=REFUSAL)
    sent = _server(monkeypatch, 200, answer)
    args = _parse(*SET_HNSW, "--json")
    assert args.func(args) == 0
    assert sent == _sent(dry_run=True)
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    assert not printed.out.startswith("Dry run") and printed.err == ""


def test_set_json_with_apply_sends_the_write(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only `--apply` sends the write. Fails when `--json` beside it keeps the call a
    dry run, and when `changed` is not printed as the server answered it."""
    answer = _answer(method="hnsw", state="building", changed=True)
    sent = _server(monkeypatch, 200, answer)
    args = _parse(*SET_HNSW, "--apply", "--json")
    assert args.func(args) == 0
    assert sent == _sent(dry_run=False)
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer and answer["changed"] is True
    assert printed.err == ""


def test_set_json_keeps_a_refusal_on_standard_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refused `set --json` prints anything on standard output, where a
    script reads the answer, exits 0, or words the refusal another way than the text
    mode does."""
    refused = {"detail": {"code": "PRECONDITION_FAILED", "message": REFUSAL}}
    sent = _server(monkeypatch, 409, refused)
    args = _parse(*SET_HNSW, "--apply", "--json")
    assert args.func(args) == 1
    assert sent == _sent(dry_run=False)
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == f"knowledge.vector_search_set → HTTP 409 PRECONDITION_FAILED: {REFUSAL}\n"


@pytest.mark.parametrize(
    "argv",
    [("status", "--namespace", "docs", "--org", "acme"), SET_HNSW, (*SET_HNSW, "--apply")],
    ids=["status", "set", "set-apply"],
)
def test_the_text_ends_with_the_notes_and_the_json_form_prints_none(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    """Fails when a command's text drops the field the server did not apply or the part
    the answer is missing, prints another standard output for an answer that carries
    them, or when `--json`, whose standard output is that answer, prints them as lines."""
    _server(monkeypatch, 200, _answer())
    args = _parse(*argv)
    assert args.func(args) == 0
    plain = capsys.readouterr()
    assert plain.out and plain.err == ""
    _server(monkeypatch, 200, _answer() | NOTED)
    args = _parse(*argv)
    assert args.func(args) == 0
    assert capsys.readouterr() == (plain.out, NOTES)
    args = _parse(*argv, "--json")
    assert args.func(args) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == _answer() | NOTED and printed.err == ""


ENTRY: dict[str, Any] = {
    "org": "acme",
    "namespace": "support",
    "label": "",
    "vector_class": "memory",
    "scope": "shared",
    "scope_kind": "memory",
    "configured": "codes_first",
    "serving": "codes_first",
    "threshold_state": "report",
    "not_helping": False,
    "share": 0.92,
    "binding": "vector_rows",
    "scan_cpu_share": 0.31,
    "scope_vectors": 984_400,
    "projected_p95_ms": 230.0,
    "cpu_ms_per_search": 460.0,
    "filtered_share": 0.04,
    "rate_source": "ledger",
    "recommended": ["hnsw"],
    "cost": {"storage_bytes": 1, "memory_bytes": 1288490189, "build_seconds": 2400},
    "flags": ["method_threshold_passed"],
    "evaluated_at": "2026-01-01T00:00:00Z",
}
MIRROR_ENTRY = ENTRY | {
    "namespace": "handbook",
    "vector_class": "documents",
    "scope": "mirror",
    "scope_kind": "mirror",
    "recommended": [],
    "cost": None,
}


def _report_server(
    monkeypatch: pytest.MonkeyPatch, *pages: dict[str, Any], status: int = 200
) -> list[Call]:
    """A server that answers the report's pages in turn; each body it was sent."""
    sent: list[Call] = []
    answers = list(pages)

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append((op, body))
        return status, answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", post_op)
    return sent


def _page(**over: Any) -> dict[str, Any]:
    page = {
        "entries": [ENTRY],
        "next_cursor": None,
        "last_pass_at": "2026-01-01T00:05:00Z",
        "report_share": 0.8,
    }
    return page | over


def test_report_posts_the_op_with_no_namespace_and_prints_three_lines_a_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _report_server(monkeypatch, _page(entries=[ENTRY, MIRROR_ENTRY]))
    args = _parse("report", "--org", "acme")
    assert args.func(args) == 0
    assert sent == [("knowledge.vector_search_report", {"org": "acme", "page_size": 50})]
    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == [
        " 1  memory  acme/support  shared  codes_first→codes_first  report  92% of the "
        "codes_first row threshold",
        "      scan CPU 31%; projected p95 230 ms, 460 ms CPU per search; filtered 4%",
        "      recommended hnsw (hnsw: 1.2 GiB loaded, about 40 min to build)",
    ]
    assert lines[3].startswith(" 2  documents  acme/handbook  mirrored sources")
    assert lines[5] == f"      {cli.no_recommendation('mirror', None, None)}"


def test_report_text_names_the_command_that_reads_the_next_page(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The cursor is bound to the org and the class, so the line names both; a page read
    from a cursor prints no rank, which counts from the first page."""
    _report_server(monkeypatch, _page(next_cursor="c1"))
    args = _parse("report", "--org", "acme", "--class", "memory")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(" 1  memory  acme/support")
    assert lines[-1] == (
        "More scopes: rerun with --org acme --class memory --cursor c1, or --all for every page."
    )
    _report_server(monkeypatch, _page(next_cursor="c2"))
    args = _parse("report", "--every-org", "--cursor", "c1")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("memory  acme/support")
    assert lines[-1] == "More scopes: rerun with --every-org --cursor c2, or --all for every page."
    # A page size of its own is named too, so the next page holds as many.
    _report_server(monkeypatch, _page(next_cursor="c3"))
    args = _parse("report", "--org", "acme", "--page-size", "10")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == (
        "More scopes: rerun with --org acme --page-size 10 --cursor c3, or --all for every page."
    )


def test_report_every_org_sends_a_null_org(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _report_server(monkeypatch, _page(entries=[]))
    args = _parse("report", "--every-org", "--class", "memory")
    assert args.func(args) == 0
    assert sent == [
        ("knowledge.vector_search_report", {"org": None, "page_size": 50, "vector_class": "memory"})
    ]
    assert capsys.readouterr().out == "No scope is past 80% of its threshold.\n"


def test_report_all_reads_every_page_and_prints_one_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _report_server(
        monkeypatch,
        _page(next_cursor="c1", degraded=["knowledge: watch_stale"]),
        _page(entries=[MIRROR_ENTRY]),
    )
    args = _parse("report", "--org", "acme", "--all", "--json")
    assert args.func(args) == 0
    assert [body.get("cursor") for _, body in sent] == [None, "c1"]
    merged = json.loads(capsys.readouterr().out)
    assert merged == {
        "entries": [ENTRY, MIRROR_ENTRY],
        "last_pass_at": "2026-01-01T00:05:00Z",
        "report_share": 0.8,
        "degraded": ["knowledge: watch_stale"],
    }


def test_report_prints_the_state_line_and_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _report_server(monkeypatch, _page(entries=[], last_pass_at=None))
    args = _parse("report", "--org", "acme")
    assert args.func(args) == 0
    assert capsys.readouterr().out.startswith("Not evaluated yet: the threshold watch")
    refusal = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "every organization"}}
    _report_server(monkeypatch, refusal, status=403)
    args = _parse("report", "--every-org")
    assert args.func(args) == 1
    assert capsys.readouterr().err.startswith("knowledge.vector_search_report → ")


def test_status_prints_the_threshold_line_of_a_reported_scope(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    calls.answer = _answer(
        threshold_state="report",
        evaluated_method="codes_first",
        share=0.844,
        binding="vector_rows",
        projected_p95_ms=211.0,
        cpu_ms_per_search=422.0,
        filtered_share=None,
        recommended=["hnsw"],
        flags=["method_threshold_passed"],
    )
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert (
        "threshold report: 84% of the codes_first row threshold; projected p95 211 ms, "
        "422 ms CPU per search (recommended hnsw)"
    ) in capsys.readouterr().out.splitlines()


def test_the_threshold_line_of_a_mirror_ends_with_its_sentence() -> None:
    line = cli.threshold_line(MIRROR_ENTRY | {"filtered_share": None})
    assert line == [
        "threshold report: 92% of the codes_first row threshold; projected p95 230 ms, 460 ms "
        f"CPU per search. {cli.no_recommendation('mirror', None, None)}"
    ]
    helping = ENTRY | {
        "threshold_state": "clear",
        "binding": "filtered_share",
        "filtered_share": 0.8,
        "flags": ["method_not_helping"],
        "recommended": ["codes_first"],
    }
    assert cli.threshold_line(helping) == [
        "not helping: 80% of reads filtered, key-range or version-resolved, which the graph "
        "does not serve (recommended codes_first)"
    ]
    assert cli.threshold_line(_answer()) == []


def test_a_scope_waiting_on_the_graph_it_set_names_its_build_phase() -> None:
    waiting = ENTRY | {
        "vector_class": "documents",
        "scope": "",
        "configured": "hnsw",
        "pending_build": "held",
        "recommended": [],
        "cost": None,
    }
    (line,) = cli.threshold_line(waiting)
    assert line.endswith(f"CPU per search. {cli.no_recommendation('', 'held', None)}")
    assert cli._report_rows(1, waiting)[2] == f"      {cli.no_recommendation('', 'held', None)}"


def test_a_scope_whose_graph_is_refused_names_the_refusal() -> None:
    refused = ENTRY | {
        "vector_class": "documents",
        "scope": "",
        "configured": "hnsw",
        "graph_refused": "below_minimum",
        "recommended": [],
        "cost": None,
    }
    sentence = cli.no_recommendation("", None, "below_minimum")
    assert "fewer live chunks than the graph minimum" in sentence
    (line,) = cli.threshold_line(refused)
    assert line.endswith(f"CPU per search. {sentence}")
    assert cli._report_rows(1, refused)[2] == f"      {sentence}"
