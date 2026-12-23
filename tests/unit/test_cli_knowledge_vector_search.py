"""`loom knowledge vector-search status|set`: the op body each command sends and what
it prints.

A defect these fail on: a `set` without `--apply` that changes the method, a status
that prints the index's time without its recall, a reference line invented where the
benchmark has no row, a method outside the closed set sent to the server, a
`set --json` that words the answer or drops a field of it, a `--json` that turns a
dry run into a write, a status that leaves out a vector class's default, an `ivf`
line that fails on a generation whose cluster count is not recorded, that the feature
page shows otherwise or that hides clusters due their upkeep, and an `ivf`
namespace's status that names another method or an index state.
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
ROOT = Path(__file__).resolve().parents[2]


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

    args = _parse("set", "--namespace", "docs", "hnsw", "--apply")
    assert args.func(args) == 0
    assert calls[1] == ("knowledge.vector_search_set", {"method": "hnsw", "dry_run": False})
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
    assert "State: building (merging): ClickHouse is merging the index's parts." in out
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
    assert lines[1] == "State: ready, serving searches that set only their query"


@pytest.mark.parametrize(
    ("reason", "limit", "line"),
    [
        ("held", "vector_index_memory_org_share_max", "held by vector_index_memory_org_share_max"),
        ("queued", "vector_index_builds_in_flight", "queued (vector_index_builds_in_flight)"),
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
    assert capsys.readouterr().out.splitlines()[1] == f"State: building, {line}: Why."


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


def test_status_prints_the_copy_line_with_the_statuss_own_progress_figure(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """The copy line prints the status's whole percent, never one of its own: the
    dashboard prints the same figure. A ready copy is one word; a server that reports
    no copy gets no line."""
    calls.answer = _answer(
        vector_copy={
            "state": "backfilling",
            "copied": 1_234_567,
            "total": 2_939_445,
            "progress": 41,
            "started_at": "2026-12-01T10:00:00Z",
            "ready_at": None,
            "reason": "",
        }
    )
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    assert (
        "Vector copy: backfilling 41% (1,234,567 of 2,939,445 rows) since 2026-12-01T10:00:00Z"
    ) in capsys.readouterr().out.splitlines()
    calls.answer = _answer(vector_copy={"state": "ready", "copied": 9, "total": 9, "progress": 100})
    assert args.func(args) == 0
    assert "Vector copy: ready" in capsys.readouterr().out.splitlines()
    calls.answer = _answer()
    assert args.func(args) == 0
    assert "Vector copy" not in capsys.readouterr().out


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


def _ivf_block(**over: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "generation": 3,
        "clusters": 240,
        "clusters_capped_by": "",
        "probes": 64,
        "codes_multiplier": 50,
        "fresh_rows": 1_200,
        "checked_recall": 0.981,
        "checked_recall_strict": 0.975,
        "phase": "ready",
        "detail": "",
    }
    return block | over


def test_the_ivf_line_names_what_the_generation_records() -> None:
    # the line the feature page shows, as a ready namespace's status gives it
    page = (ROOT / "docs/features/document-vector-search.md").read_text()
    [line] = cli._ivf({"ivf": _ivf_block()})
    assert line == (
        "ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 "
        "(strict 0.975), fresh tier 1,200 rows; build ready."
    )
    assert f"\n{line}\n" in page
    # a build that waits says what for
    waiting = _ivf_block(phase="verifying", detail="The build waits for ClickHouse.")
    assert cli._ivf({"ivf": waiting})[0].endswith(
        "; build verifying. The build waits for ClickHouse."
    )
    # a generation whose detail records no cluster count names none
    unrecorded = _ivf_block(clusters=None, checked_recall=None, phase="clustering")
    assert cli._ivf({"ivf": unrecorded}) == [
        "ivf: generation 3, probes 64, multiplier 50, fresh tier 1,200 rows; build clustering."
    ]
    # every count takes thousands separators, as the dashboard prints it
    wide = _ivf_block(generation=1_024, probes=4_096, codes_multiplier=1_000)
    assert cli._ivf({"ivf": wide})[0].startswith(
        "ivf: generation 1,024, 240 clusters, probes 4,096, multiplier 1,000, recall"
    )
    whole = _ivf_block(generation=0, clusters=None, detail="Read as one cluster.")
    assert cli._ivf({"ivf": whole})[0].startswith("ivf: read as one cluster, probes 64")
    assert cli._ivf({"ivf": None}) == [] and cli._ivf({}) == []


def test_status_of_an_ivf_namespace_names_the_method_and_no_index_state(
    calls: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    """The op answers `brute_force` and `off` for a namespace whose method row says
    `ivf`, which `set` does not write: the command names `ivf` and prints its line,
    which holds the build's phase, in place of an index state."""
    calls.answer = _answer(ivf=_ivf_block())
    args = _parse("status", "--namespace", "docs")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [
        "Method: ivf (Clusters of the coded copy)",
        cli._ivf({"ivf": _ivf_block()})[0],
    ]
    assert not any(line.startswith("State:") for line in lines)


def test_the_ivf_line_says_when_the_clusters_are_due_their_upkeep() -> None:
    plain = "ivf: generation 3, 240 clusters, probes 64, multiplier 50, fresh tier 1,200 rows"
    block = _ivf_block(checked_recall=None, phase="")
    assert cli._ivf({"ivf": block}) == [plain + "."]
    assert cli._ivf({"ivf": block | {"recentre_due": True}}) == [plain + ", upkeep due."]
