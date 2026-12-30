"""`loom knowledge vector-search status|set|report`: the op body each command sends and what
it prints.

A defect these fail on: a `set` without `--apply` that changes the method, an apply sent
before its dry run or to a server that ignored the class or the scope, an apply whose
answer ignored either reported as a success, a body that names the class and scope at
their defaults (which a server a release behind ignores), a method outside the closed
set sent to the server, a `--json` that prints two documents or words the answer, a
status that prints a class with no scope, drops a class default, a scope's warning or
the org's budget line, a progress or cluster count printed where the answer holds none
or beside a method other than the `ivf` that serves them, a phase printed for a scope no
build waits for, an older server's status read as a namespace with no vectors or as the
class asked for, a report a server does not serve read as a refusal alone, a report text
that drops a page's notes, a dry run that drops a figure or a warning's setting, a
fallback-only set that sends a method (which would queue a failed build again), a set
that names neither sent at all, a server that ignored the fallback sent the change or
its apply read as a success, a documents scope line set to `hnsw` without its fallback,
or one set to another method with it, and a copy line that prints figures or a time for
a copy in a state other than `backfilling`, or a `backfilling` copy's line without its
start time or its reason.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.auth.unmapped_person import HEADER as UNMAPPED_HEADER
from server.cli import knowledge_source
from server.cli import knowledge_vector_search as cli
from server.cli._client import not_applied_line
from server.knowledge.domain.vector_search_option import duration_text, size
from tests.unit.cli_notes import DEGRADED_NOTE, NOTED, NOTES

Call = tuple[str, dict[str, Any]]
ROOT = Path(__file__).resolve().parents[2]
SET = "knowledge.vector_search_set"
STATUS = "knowledge.vector_search_status"
GIB = 1 << 30
LOADED = int(1.4 * GIB)


def _scope(**over: Any) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "scope": "",
        "label": "",
        "configured": "codes_first",
        "serving": "codes_first",
        "phase": "ready",
        "source": "default",
        "reason": "",
        "detail": "",
        "progress": None,
        "recall": None,
        "clusters": None,
        "rows": None,
        "indexed_rows": None,
        "memory_bytes": None,
        "memory_counted_by": None,
        "parts": None,
        "warnings": [],
    }
    return scope | over


def _class(cls: str, default: str = "codes_first", **over: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "vector_class": cls,
        "default": default,
        "exact_tables": [],
        "embedding_model": "m",
        "embedding_dim": 3072,
        "vector_copy": None,
        "scopes": [],
    }
    return block | over


BUILDING = "The graph is being built; compressed scan serves until it passes its recall check."


def _status(**over: Any) -> dict[str, Any]:
    """An admin's status of a namespace holding documents and memory vectors."""
    documents = _class(
        "documents",
        "hnsw",
        vector_copy={
            "state": "backfilling",
            "copied": 1_234_567,
            "total": 2_939_445,
            "progress": 42,
            "started_at": "2026-12-01T10:00Z",
            "ready_at": None,
            "reason": "",
        },
        scopes=[
            _scope(
                configured="hnsw",
                phase="building",
                source="default",
                detail=BUILDING,
                progress=61,
                rows=2_939_445,
                indexed_rows=1_790_210,
                memory_bytes=LOADED,
                memory_counted_by="block_capacity",
                parts=14,
            )
        ],
    )
    memory = _class("memory", scopes=[_scope()])
    others = [_class(c) for c in ("code", "conversations", "entities", "tracker", "other")]
    status: dict[str, Any] = {
        "classes": [documents, memory, *others],
        "can_change_defaults": False,
        "org_budget": {"memory_share": 0.42, "parts_share": None},
    }
    return status | over


LAYOUT = [
    "documents (default hnsw)",
    "  Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows) since 2026-12-01T10:00Z",
    "  whole namespace: configured hnsw; serving codes_first; building 61%",
    f"    {BUILDING}",
    f"    2,939,445 rows; 1,790,210 indexed; loaded {size(LOADED)} (block model); 14 parts",
    "memory (default codes_first)",
    "  whole namespace: configured codes_first; serving codes_first; ready",
    "Other class defaults: code codes_first, conversations codes_first, entities "
    "codes_first, tracker codes_first, other codes_first.",
    "Organization budget use: memory 42%",
]


def _dry(method: str = "hnsw", **over: Any) -> dict[str, Any]:
    dry: dict[str, Any] = {
        "method": method,
        "partitions": 1,
        "parts": 1,
        "table_parts": 1840,
        "part_budget": 2500,
        "memory_bytes": LOADED,
        "storage_bytes": 20 * GIB,
        "build_seconds": 4200,
        "rebuild_seconds": 4200,
        "cold_load_seconds": 8,
        "dead_row_rebuild_seconds": 7 * 86400,
        "p95_ms": None,
        "cpu_ms_per_search": None,
        "org_share": 0.42,
        "deployment_share": None,
        "clusters": None,
        "warnings": [
            {
                "code": "part_budget",
                "setting": "vector_index_part_budget",
                "text": "The table would hold 1,840 of its 2,500 active parts.",
            },
            {"code": "no_reference", "setting": None, "text": "No benchmark row."},
        ],
    }
    return dry | over


def _set_answer(dry: bool, **over: Any) -> dict[str, Any]:
    status = _status()
    answer = {**status, "dry_run": _dry() if dry else None, "changed": not dry}
    return answer | over


class _Server(list[Call]):
    """Each op and body the shared caller sent, and the answers it gets in turn."""

    answers: list[tuple[int, dict[str, Any]]]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    """The shared caller runs against a server that answers each call with the next of
    `server.answers` (the last one again once they run out)."""
    sent = _Server()
    sent.answers = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append((op, body))
        return sent.answers[min(len(sent), len(sent.answers)) - 1]

    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(knowledge_source, "post_op", post_op)
    return sent


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_vector_search_cli(parser.add_subparsers(required=True))
    return parser.parse_args(["vector-search", *argv, "--namespace", "docs", "--org", "acme"])


def _parse_report(*argv: str) -> argparse.Namespace:
    """The report's flags: it reads an org or every org, no namespace."""
    parser = argparse.ArgumentParser()
    cli.register_knowledge_vector_search_cli(parser.add_subparsers(required=True))
    return parser.parse_args(["vector-search", "report", *argv])


def _run(*argv: str) -> int:
    args = _parse(*argv)
    func: Callable[[argparse.Namespace], int] = args.func
    return func(args)


def _body(**fields: Any) -> dict[str, Any]:
    return {"org": "acme", "namespace": "docs", **fields}


# --- Flags and bodies ---


def test_the_command_refuses_a_method_or_class_outside_the_set() -> None:
    for argv in (
        ("set", "brute"),
        ("set", "hnsw", "--class", "chunks"),
        ("status", "--class", "x"),
    ):
        with pytest.raises(SystemExit):
            _parse(*argv)
    assert _parse("set", "brute_force").method == "brute_force"
    assert _parse("set", "default").method == "default"


def test_the_body_leaves_the_class_and_scope_out_at_their_defaults(server: _Server) -> None:
    server.answers = [(200, _set_answer(True))]
    assert _run("set", "hnsw") == 0
    assert server == [(SET, _body(method="hnsw", dry_run=True))]

    server.clear()
    assert _run("set", "codes_first", "--class", "memory", "--scope", "shared") == 0
    sent = _body(method="codes_first", vector_class="memory", scope="shared", dry_run=True)
    assert server == [(SET, sent)]

    server.clear()
    assert _run("set", "default", "--class", "conversations", "--scope", "agent:bot") == 0
    sent = _body(method="default", vector_class="conversations", scope="agent:bot", dry_run=True)
    assert server == [(SET, sent)]


def test_apply_sends_the_write_only_after_its_dry_run(server: _Server) -> None:
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False))]
    assert _run("set", "hnsw", "--apply") == 0
    assert server == [
        (SET, _body(method="hnsw", dry_run=True)),
        (SET, _body(method="hnsw", dry_run=False)),
    ]


def test_a_refused_dry_run_sends_no_write(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = "This namespace's graph would pass the index memory budget."
    server.answers = [(422, {"detail": {"code": "VALIDATION_ERROR", "message": refusal}})]
    assert _run("set", "hnsw", "--apply", "--json") == 1
    assert server == [(SET, _body(method="hnsw", dry_run=True))]
    printed = capsys.readouterr()
    assert printed.out == "" and f"HTTP 422 VALIDATION_ERROR: {refusal}" in printed.err


@pytest.mark.parametrize("json_flag", [(), ("--json",)], ids=["text", "json"])
def test_set_apply_after_an_unapplied_dry_run_sends_no_write(
    server: _Server, capsys: pytest.CaptureFixture[str], json_flag: tuple[str, ...]
) -> None:
    """A server a release behind ignores `vector_class` and would set the documents
    method: the command stops after the dry run with the not-applied line, no note, and
    1."""
    dry = _set_answer(True, ignored_args=["vector_class", "zz_field"])
    server.answers = [(200, dry), (200, _set_answer(False))]
    assert _run("set", "hnsw", "--class", "memory", "--apply", *json_flag) == 1
    assert server == [(SET, _body(method="hnsw", vector_class="memory", dry_run=True))]
    printed = capsys.readouterr()
    assert printed.err == not_applied_line(["vector_class"]) + "\n"
    if json_flag:
        assert json.loads(printed.out) == dry
    else:
        assert printed.out == ""


@pytest.mark.parametrize("json_flag", [(), ("--json",)], ids=["text", "json"])
def test_an_apply_a_server_ignored_the_class_of_is_no_success(
    server: _Server, capsys: pytest.CaptureFixture[str], json_flag: tuple[str, ...]
) -> None:
    """Behind one load balancer the dry run can reach this release and the apply one a
    release behind, which sets the documents method: the command says so and fails."""
    applied = _set_answer(False, ignored_args=["vector_class", "scope"])
    server.answers = [(200, _set_answer(True)), (200, applied)]
    argv = ("set", "brute_force", "--class", "conversations", "--scope", "agent:bot", "--apply")
    assert _run(*argv, *json_flag) == 1
    assert [body["dry_run"] for _, body in server] == [True, False]
    printed = capsys.readouterr()
    assert printed.err == (
        "not applied by this server: vector_class, scope; the server applied the method to "
        "the documents class's whole namespace instead\n"
    )
    if json_flag:
        assert json.loads(printed.out) == applied
    else:
        assert printed.out.startswith("Dry run: nothing changed. conversations agent:bot: ")
        assert "Applied" not in printed.out and "Unchanged" not in printed.out
    # A server that took the class and ignored the scope set that class's whole namespace.
    server.clear()
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False, ignored_args=["scope"]))]
    assert _run(*argv, *json_flag) == 1
    assert capsys.readouterr().err.endswith("the conversations class's whole namespace instead\n")


def test_a_documents_call_goes_through_whatever_the_server_ignores(server: _Server) -> None:
    server.answers = [(200, _set_answer(True, ignored_args=["zz_field"]))]
    assert _run("set", "hnsw", "--apply") == 0
    assert [body["dry_run"] for _, body in server] == [True, False]


# --- JSON ---


@pytest.mark.parametrize("json_flag", [(), ("--json",)], ids=["text", "json"])
def test_status_with_a_class_an_older_server_ignored_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str], json_flag: tuple[str, ...]
) -> None:
    """A server that ignored `vector_class` did not answer for the class asked for: the
    command prints what it answered, then the not-applied line in place of a note, and
    fails."""
    answer = _status(ignored_args=["vector_class", "zz_field"])
    server.answers = [(200, answer)]
    assert _run("status", "--class", "memory", *json_flag) == 1
    printed = capsys.readouterr()
    notes = [] if json_flag else ["not applied by the server: zz_field"]
    assert printed.err.splitlines() == [*notes, not_applied_line(["vector_class"])]
    if json_flag:
        assert json.loads(printed.out) == answer
    # Without --class nothing was sent that the server could ignore.
    assert _run("status") == 0


def test_status_json_prints_the_answer(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    server.answers = [(200, _status())]
    assert _run("status", "--json") == 0
    assert server == [(STATUS, _body())]
    assert json.loads(capsys.readouterr().out) == _status()
    assert _run("status", "--class", "code", "--json") == 0
    assert server[1] == (STATUS, _body(vector_class="code"))


@pytest.mark.parametrize("apply", [(), ("--apply",)], ids=["dry-run", "apply"])
def test_set_json_prints_one_document(
    server: _Server, capsys: pytest.CaptureFixture[str], apply: tuple[str, ...]
) -> None:
    """The dry run's answer without `--apply`, the write's with it; never both."""
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False))]
    assert _run("set", "hnsw", "--json", *apply) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == _set_answer(not apply) and printed.err == ""


# --- The status layout ---


def test_status_prints_one_block_per_class_that_holds_a_scope(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _status())]
    assert _run("status") == 0
    assert capsys.readouterr().out.splitlines() == LAYOUT


def test_the_copy_line_prints_a_backfilling_copy_by_its_figures_and_another_by_its_state() -> None:
    # This server answers `ready`, with the copy's times; an older one, during a rolling
    # upgrade, the other states. A copy in any state but `backfilling` prints its state alone.
    ready = {
        "state": "ready",
        "copied": 10,
        "total": 10,
        "progress": 100,
        "started_at": "2026-12-01T10:00Z",
        "ready_at": "2026-12-01T11:00Z",
    }
    assert cli.copy_line(ready) == "Vector copy: ready"
    assert cli.copy_line({"state": "queued", "copied": 0, "total": 10, "progress": 0}) == (
        "Vector copy: queued"
    )
    filling = {"state": "backfilling", "copied": 5, "total": 10, "progress": 50}
    assert cli.copy_line(filling) == "Vector copy: backfilling 50% (5 of 10 rows)"
    again = filling | {"started_at": "2026-12-01T10:00Z", "reason": "copy_rows_missing"}
    assert cli.copy_line(again) == (
        "Vector copy: backfilling 50% (5 of 10 rows) since 2026-12-01T10:00Z"
        " (copy rows were missing)"
    )


def test_a_scope_line_leaves_out_what_the_answer_does_not_hold() -> None:
    assert cli.scope_line(_scope(progress=None)) == (
        "whole namespace: configured codes_first; serving codes_first; ready"
    )
    clustered = _scope(scope="shared", configured="ivf", serving="ivf", clusters=1000)
    assert cli.scope_line(clustered) == "shared: configured ivf; serving ivf, 1,000 clusters; ready"
    for none in (None, 0):
        line = cli.scope_line(clustered | {"clusters": none, "phase": "clustering", "progress": 0})
        assert line == "shared: configured ivf; serving ivf; clustering 0%"
    # Clusters no search reads, as with every index switched off, are no figure of the line.
    scanned = clustered | {"serving": "codes_first", "reason": "disabled"}
    assert cli.scope_line(scanned) == "shared: configured ivf; serving codes_first"
    assert cli.scope_line(_scope(scope="agent:bot", label="One agent")).startswith("One agent:")
    assert cli.scope_line(_scope(phase="below_minimum")).endswith("; below the graph minimum")


def _ivf_scope(**over: Any) -> dict[str, Any]:
    """The documents whole-namespace scope read through its third generation's clusters."""
    block = {
        "clusters_capped_by": "",
        "probes": 64,
        "codes_multiplier": 50,
        "checked_recall_strict": 0.975,
        "band": 0,
        "band_held_by": "",
    }
    return (
        _scope(
            configured="ivf",
            serving="ivf",
            source="override",
            recall=0.981,
            clusters=240,
            generation=3,
            fresh_rows=1_200,
            recentre_due=False,
            ivf=block,
        )
        | over
    )


def test_the_ivf_line_names_what_the_clusters_hold() -> None:
    # the lines the feature page shows, as a ready scope's status gives them
    page = (ROOT / "docs/features/document-vector-search.md").read_text()
    scope = _ivf_scope()
    [line] = cli.ivf_line(scope)
    assert line == (
        "ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 "
        "(strict 0.975), fresh tier 1,200 rows"
    )
    assert f"\n  {cli.scope_line(scope)}\n    {line}\n" in page
    # a generation whose detail records no cluster count names none, and a cap follows it
    capped = scope["ivf"] | {"clusters_capped_by": "router"}
    assert cli.ivf_line(_ivf_scope(clusters=None, recall=None, ivf=capped)) == [
        "ivf: generation 3 (capped by router), probes 64, multiplier 50, fresh tier 1,200 rows"
    ]
    # every count takes thousands separators, as the dashboard prints it
    wide = _ivf_scope(generation=1_024, ivf=scope["ivf"] | {"probes": 4_096})
    assert cli.ivf_line(wide)[0].startswith("ivf: generation 1,024, 240 clusters, probes 4,096,")
    whole = _ivf_scope(generation=0, clusters=None, recall=None, recentre_due=True)
    assert cli.ivf_line(whole) == [
        "ivf: read as one cluster, probes 64, multiplier 50, fresh tier 1,200 rows, upkeep due"
    ]
    # a viewer's answer holds no generation, fresh tier or upkeep
    viewer = _ivf_scope(generation=None, fresh_rows=None)
    assert cli.ivf_line(viewer) == [
        "ivf: 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975)"
    ]
    assert cli.ivf_line(_scope()) == [] and cli.ivf_line(_scope(ivf=None)) == []


def test_an_ivf_scope_prints_its_clusters_under_its_sentence(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status()
    status["classes"][0]["scopes"] = [_ivf_scope(detail="A sentence on the build.")]
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("  whole namespace: configured ivf; serving ivf, 240 clusters; ready")
    assert lines[at + 1 : at + 3] == [
        "    A sentence on the build.",
        f"    {cli.ivf_line(_ivf_scope())[0]}",
    ]


def test_a_graph_scope_prints_one_line_a_replica(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cold replica says searches read the scan; a restart's load time is printed."""
    replicas = [
        {
            "replica": "1",
            "warm": True,
            "warmed_at": "2026-01-02T03:04:05Z",
            "warmup_seconds": 12.5,
        },
        {"replica": "2", "warm": True, "warmed_at": "2026-01-02T03:04:06Z", "warmup_seconds": None},
        {"replica": "3", "warm": False, "warmed_at": None, "warmup_seconds": None},
    ]
    status = _status()
    status["classes"][0]["scopes"][0].update(
        phase="warming", reason="warming", detail="Why.", progress=None, replicas=replicas
    )
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("  whole namespace: configured hnsw; serving codes_first; loading on replicas")
    assert lines[at + 1] == "    Why."
    at = lines.index(
        "    Replica 1: warm since 2026-01-02T03:04:05Z, loaded in 12.5 s after a restart."
    )
    assert lines[at + 1 : at + 3] == [
        "    Replica 2: warm since 2026-01-02T03:04:06Z.",
        "    Replica 3: cold, searches read the scan.",
    ]


@pytest.mark.parametrize(
    ("table", "figures", "line"),
    [
        ("chunk_vectors_2", None, "Index table: chunk_vectors_2."),
        (
            "chunk_vectors_2",
            {"table": "chunk_vectors_2", "parts": 812, "budget": 2500, "share": 0.18},
            "Index table: chunk_vectors_2 (812 of 2,500 parts; your organization holds 18% "
            "of its share).",
        ),
        (
            None,
            {"table": "chunk_vectors_3", "parts": 40, "budget": 2500, "share": 0.0},
            "Index table: not placed yet; chunk_vectors_3 holds 40 of 2,500 parts; your "
            "organization holds 0% of its share.",
        ),
    ],
)
def test_status_names_the_index_table_and_its_parts_where_the_server_reports_them(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    table: str | None,
    figures: dict[str, Any] | None,
    line: str,
) -> None:
    """The index table the namespace's index is in, and its active parts against the
    part budget and the org's share of them where the server reports them (to a
    platform admin)."""
    status = _status()
    status["classes"][0]["scopes"][0].update(table=table, part_budget=figures)
    server.answers = [(200, status)]
    assert _run("status") == 0
    assert f"    {line}" in capsys.readouterr().out.splitlines()


def test_status_from_a_server_that_names_no_table_prints_no_table_line(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _status())]
    assert _run("status") == 0
    assert "Index table" not in capsys.readouterr().out


def test_a_scope_prints_its_warnings_and_a_viewer_reads_no_figures(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    warned = _scope(
        scope="agent#1",
        warnings=[{"code": "cold_load", "text": "A sentence on this scope."}],
    )
    status = _status(org_budget=None)
    status["classes"][1]["scopes"].append(warned)
    status["classes"][0]["scopes"][0].update(parts=None, memory_bytes=None)
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[
        lines.index("  agent#1: configured codes_first; serving codes_first; ready") + 1
    ] == ("    A sentence on this scope.")
    assert "    2,939,445 rows; 1,790,210 indexed" in lines
    assert not any(line.startswith("Organization budget use") for line in lines)


def test_a_scope_that_follows_an_unbuilt_default_names_no_phase(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """No build begins for it, so `queued` would promise one: the server's sentence
    below the line says what serves."""
    unbuilt = _scope(
        configured="hnsw",
        serving="brute_force",
        phase="queued",
        reason="default_not_built",
        detail="No build begins for a scope that follows the class default.",
    )
    status = _status()
    status["classes"][1]["scopes"] = [unbuilt]
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("  whole namespace: configured hnsw; serving brute_force")
    assert lines[at + 1] == "    No build begins for a scope that follows the class default."


def test_a_namespace_with_no_vectors_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status(org_budget={"memory_share": None, "parts_share": None})
    for block in status["classes"]:
        block["scopes"] = []
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "This namespace holds no vectors yet."
    assert lines[1].startswith("Other class defaults: documents hnsw, memory codes_first, ")
    assert lines[2] == "Organization budget use: index memory budget switched off"


def test_an_older_servers_flat_status_is_named_not_read_as_empty(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server a release behind answers no `classes`: that is no namespace without
    vectors."""
    server.answers = [(200, {"method": "hnsw", "state": "ready", "chunks_live": 300_000})]
    assert _run("status") == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("The server answers the status of an older release")


def test_one_class_prints_its_block_whatever_it_holds(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status()
    status["classes"] = [_class("code", exact_tables=["loom.code_chunks"])]
    server.answers = [(200, status)]
    assert _run("status", "--class", "code") == 0
    assert capsys.readouterr().out.splitlines() == [
        "code (default codes_first, exact: loom.code_chunks)",
        "Organization budget use: memory 42%",
    ]


def test_the_budget_line_adds_the_parts_share_once_it_is_set() -> None:
    held = {"org_budget": {"memory_share": 0.42, "parts_share": 0.18}}
    assert cli.budget_line(held) == ["Organization budget use: memory 42%, parts 18%"]
    assert cli.budget_line({"org_budget": None}) == []


def test_status_of_a_placed_index_ends_with_the_orgs_share_of_its_tables_parts(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """An admin's status of a namespace whose index is placed names its table and ends
    with the org's share of that table's parts beside its memory share."""
    status = _status(org_budget={"memory_share": 0.42, "parts_share": 0.18})
    status["classes"][0]["scopes"][0]["table"] = "chunk_vectors_2"
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert "    Index table: chunk_vectors_2." in lines
    assert lines[-1] == "Organization budget use: memory 42%, parts 18%"


# --- The dry run ---


def test_set_prints_the_dry_run_and_the_hint(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    dry = _set_answer(True, dry_run=_dry("ivf", clusters=1000, dead_row_rebuild_seconds=None))
    server.answers = [(200, dry)]
    assert _run("set", "ivf", "--class", "memory", "--scope", "shared") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "Dry run: nothing changed. memory shared: ivf.",
        "Partitions: 1; parts: 1; the index table will hold 1,840 of 2,500",
        f"Loaded memory: {size(LOADED)}; storage: {size(20 * GIB)}",
        f"Build: {duration_text(4200)}; rebuild: {duration_text(4200)}; cold load: 8 s",
        "Organization share of loaded memory: 42%",
        "Clusters: 1,000",
        "Warning: The table would hold 1,840 of its 2,500 active parts. (vector_index_part_budget)",
        "Warning: No benchmark row.",
        "Pass --apply to set it.",
    ]


def test_the_dry_run_prints_every_figure_the_answer_holds() -> None:
    lines = cli.dry_run_lines(
        _dry(p95_ms=41.0, cpu_ms_per_search=12.0, deployment_share=0.81, warnings=[])
    )
    assert "Rebuilt for dead rows about every 7 days" in lines
    assert "Search p95: 41 ms; CPU per search: 12 ms" in lines
    assert "Deployment share of loaded memory: 81%" in lines
    scan = cli.dry_run_lines(
        _dry("codes_first", partitions=0, parts=0, dead_row_rebuild_seconds=None, warnings=[])
    )
    assert not any("partitions" in line or "Rebuilt" in line for line in scan)
    assert scan[0].startswith("Loaded memory: ")


def test_the_dry_run_rounds_a_half_up_as_the_dashboard_does() -> None:
    """Python's `round` and format specs round a half to even; the dashboard's dialog
    rounds it up, and the two print one dry run."""
    halves = _dry(
        build_seconds=150,
        rebuild_seconds=9000,
        cold_load_seconds=2.5,
        p95_ms=12.5,
        cpu_ms_per_search=0.5,
        org_share=0.125,
        deployment_share=0.625,
        warnings=[],
    )
    lines = cli.dry_run_lines(halves)
    assert "Build: 3 min; rebuild: 3 h; cold load: 3 s" in lines
    assert "Search p95: 13 ms; CPU per search: 1 ms" in lines
    assert "Organization share of loaded memory: 13%" in lines
    assert "Deployment share of loaded memory: 63%" in lines
    cost = {
        "share": 0.125,
        "searches_per_second": 1_000.5,
        "cpu_seconds_per_search": 0.25,
        "cpu_seconds_per_second": 0.015,
        "source": "measured",
    }
    assert cli.fallback_cost_line("exact", cost).startswith(
        "When the graph cannot serve, the exact scan: 13% of 1,001 searches a second"
    )


def test_set_default_names_the_method_it_resolves_to(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _set_answer(True))]
    assert _run("set", "default") == 0
    assert server == [(SET, _body(method="default", dry_run=True))]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Dry run: nothing changed. documents whole namespace: default (hnsw)."


@pytest.mark.parametrize("changed", [True, False])
def test_apply_prints_the_scope_line_after_one_empty_line(
    server: _Server, capsys: pytest.CaptureFixture[str], changed: bool
) -> None:
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False, changed=changed))]
    assert _run("set", "hnsw", "--apply") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Dry run: nothing changed. documents whole namespace: hnsw."
    verb = "Applied" if changed else "Unchanged"
    assert lines[-2:] == [
        "",
        f"{verb}: whole namespace: configured hnsw; serving codes_first; building 61%",
    ]
    assert "Pass --apply to set it." not in lines


@pytest.mark.parametrize(
    "argv",
    [("status",), ("set", "hnsw"), ("set", "hnsw", "--apply")],
    ids=["status", "set", "apply"],
)
def test_the_text_ends_with_the_notes_and_the_json_form_prints_none(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    """Fails when a command's text drops the field the server did not apply or the part
    the answer is missing, prints another standard output for an answer that carries
    them, or when `--json`, whose standard output is that answer, prints them as lines."""
    answer = _status() if argv[0] == "status" else _set_answer(True)
    server.answers = [(200, answer)]
    assert _run(*argv) == 0
    plain = capsys.readouterr()
    assert plain.out and plain.err == ""
    server.answers = [(200, answer | NOTED)]
    assert _run(*argv) == 0
    assert capsys.readouterr() == (plain.out, NOTES)
    assert _run(*argv, "--json") == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer | NOTED and printed.err == ""


# --- The fallback ---

COST = {
    "share": 0.12,
    "searches_per_second": 0.5,
    "cpu_seconds_per_search": 0.25,
    "cpu_seconds_per_second": 0.015,
    "source": "measured",
}
COST_LINE = (
    "When the graph cannot serve, the exact scan: 12% of 0.5 searches a second, 0.25 CPU "
    "seconds each, 0.015 CPU seconds a second (measured)."
)


def test_a_fallback_alone_sends_no_method(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fallback-only call changes what a cold graph falls to and nothing else: a body
    that named the method would queue its build again."""
    dry = _set_answer(True, dry_run=_dry(fallback_cost=COST, warnings=[]))
    server.answers = [(200, dry), (200, _set_answer(False))]
    assert _run("set", "--fallback", "exact", "--apply") == 0
    assert server == [
        (SET, _body(fallback="exact", dry_run=True)),
        (SET, _body(fallback="exact", dry_run=False)),
    ]
    lines = capsys.readouterr().out.splitlines()
    # It builds nothing, so the configured method's figures the answer holds are not
    # printed: the cost line alone.
    assert lines[:3] == [
        "Dry run: nothing changed. documents whole namespace: fallback exact.",
        COST_LINE,
        "",
    ]
    # A cost the server could not read is said to be so, never left out.
    server.clear()
    server.answers = [(200, _set_answer(True, dry_run=_dry(fallback_cost=None)))]
    assert _run("set", "--fallback", "copy") == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "Dry run: nothing changed. documents whole namespace: fallback copy.",
        "When the graph cannot serve, the coded copy: its cost could not be read.",
    ]


def test_a_cost_figure_prints_whole_from_a_thousand_and_never_in_exponent_form() -> None:
    """The figures print as the dashboard prints them."""
    cost = COST | {
        "searches_per_second": 2_212.6,
        "cpu_seconds_per_search": 0.000123456,
        "cpu_seconds_per_second": 1e-7,
    }
    assert cli.fallback_cost_line("copy", cost) == (
        "When the graph cannot serve, the coded copy: 12% of 2,213 searches a second, "
        "0.000123 CPU seconds each, 0.0000001 CPU seconds a second (measured)."
    )
    assert [cli.figure(n) for n in (0, 0.5, 12.34, 999.4, 999.6, 1_000, 1_234_567.8)] == [
        "0",
        "0.5",
        "12.3",
        "999",
        "1,000",
        "1,000",
        "1,234,568",
    ]


def test_a_method_and_a_fallback_go_in_one_call(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _set_answer(True, dry_run=_dry(fallback_cost=COST)))]
    assert _run("set", "hnsw", "--fallback", "exact") == 0
    assert server == [(SET, _body(method="hnsw", fallback="exact", dry_run=True))]
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Dry run: nothing changed. documents whole namespace: hnsw, fallback exact."
    # The cost line comes before the warnings and the hint.
    assert lines.index(COST_LINE) < lines.index("Warning: No benchmark row.")
    # A call that names no fallback prints no cost line, whatever the answer holds.
    server.clear()
    assert _run("set", "hnsw") == 0
    assert COST_LINE not in capsys.readouterr().out


def test_a_set_with_neither_a_method_nor_a_fallback_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("set") == 2
    assert server == []
    assert capsys.readouterr().err == "Name a method, --fallback or both.\n"
    with pytest.raises(SystemExit):
        _parse("set", "--fallback", "graph")


def test_a_server_that_ignores_the_fallback_gets_no_apply(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _set_answer(True, ignored_args=["fallback"]))]
    assert _run("set", "--fallback", "copy", "--apply") == 1
    assert server == [(SET, _body(fallback="copy", dry_run=True))]
    assert capsys.readouterr().err == not_applied_line(["fallback"]) + "\n"


def test_an_apply_that_ignored_the_fallback_is_no_success(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The method stands; the line says the fallback did not, without a retry hint."""
    applied = _set_answer(False, ignored_args=["fallback"])
    server.answers = [(200, _set_answer(True)), (200, applied)]
    assert _run("set", "hnsw", "--fallback", "exact", "--apply") == 1
    assert capsys.readouterr().err == (
        "not applied by this server: fallback; the server stored the call without it\n"
    )


def test_a_documents_scope_line_names_its_fallback_where_a_graph_is_set() -> None:
    """The fallback answers while a graph cannot serve: a scope set to another method
    reads none, so its line names none."""
    line = cli.scope_line(_scope(configured="hnsw", serving="hnsw", fallback="copy"))
    assert line == "whole namespace: configured hnsw; serving hnsw; ready; fallback copy"
    assert "fallback" not in cli.scope_line(_scope(configured="hnsw", fallback=None))
    assert "fallback" not in cli.scope_line(_scope(configured="ivf", fallback="copy"))


def test_the_mirror_scope_is_sent_and_printed_as_mirrored_sources(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--scope mirror` names the namespace's mirrored sources, sent as the scope id; a
    refusal prints the server's sentence; the status line names the scope in words."""
    refusal = "Mirrored sources are read with a per-row access check."
    server.answers = [(422, {"detail": {"code": "VALIDATION_ERROR", "message": refusal}})]
    assert _run("set", "hnsw", "--scope", "mirror", "--apply") == 1
    assert server == [(SET, _body(method="hnsw", scope="mirror", dry_run=True))]
    assert refusal in capsys.readouterr().err

    mirrored = _scope(scope="mirror", reason="mirror_remedy")
    assert cli.scope_line(mirrored) == (
        "mirrored sources: configured codes_first; serving codes_first; ready"
    )


def test_the_derived_scope_is_sent_and_printed_as_the_derived_shadow(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--scope derived` names the namespace's derived shadow, sent as the scope id; the
    status line names the scope in words, never the shadow's reserved name."""
    server.answers = [(200, _set_answer(True))]
    assert _run("set", "exact", "--scope", "derived") == 0
    assert server == [(SET, _body(method="exact", scope="derived", dry_run=True))]
    capsys.readouterr()

    derived = _scope(scope="derived", configured="exact", serving="exact")
    assert cli.scope_line(derived) == "derived shadow: configured exact; serving exact; ready"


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
    """A server, given with a trailing slash, that answers the report's pages in turn; each
    op or route, and the body it was sent."""
    sent: list[Call] = []
    answers = list(pages)

    def connect(args: argparse.Namespace) -> tuple[str, str]:
        args.server_url = "http://loom.test/"
        return "tok", "flag"

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append((op, body))
        return status, answers.pop(0) if len(answers) > 1 else answers[0]

    def post_json(url: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append((url.removeprefix("http://loom.test"), body))
        return status, answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(knowledge_source, "connect", connect)
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "connect", connect)
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", post_op)
    monkeypatch.setattr(cli, "post_json", post_json)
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
    args = _parse_report("--org", "acme")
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
    args = _parse_report("--org", "acme", "--class", "memory")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(" 1  memory  acme/support")
    assert lines[-1] == (
        "More scopes: rerun with --org acme --class memory --cursor c1, or --all for every page."
    )
    _report_server(monkeypatch, _page(next_cursor="c2"))
    args = _parse_report("--every-org", "--cursor", "c1")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("memory  acme/support")
    assert lines[-1] == "More scopes: rerun with --every-org --cursor c2, or --all for every page."
    # A page size of its own is named too, so the next page holds as many.
    _report_server(monkeypatch, _page(next_cursor="c3"))
    args = _parse_report("--org", "acme", "--page-size", "10")
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == (
        "More scopes: rerun with --org acme --page-size 10 --cursor c3, or --all for every page."
    )


def test_report_every_org_sends_a_null_org_to_the_platform_route(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every org's report is a platform admin's read on its own route, which the op
    refuses."""
    sent = _report_server(monkeypatch, _page(entries=[]))
    args = _parse_report("--every-org", "--class", "memory")
    assert args.func(args) == 0
    assert sent == [
        ("/v1/admin/vector_search.report", {"org": None, "page_size": 50, "vector_class": "memory"})
    ]
    assert capsys.readouterr().out == "No scope is past 80% of its threshold.\n"


def test_report_all_reads_every_page_and_prints_one_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pages' `degraded` and `ignored_args` entries are merged sorted and once each,
    and no note is printed as a line: the document holds them. A page names in
    `ignored_args` only a request header the server did not honour."""
    sent = _report_server(
        monkeypatch,
        _page(next_cursor="c1", degraded=["zz_part"]),
        _page(
            entries=[MIRROR_ENTRY],
            degraded=["knowledge: watch_stale", "zz_part"],
            ignored_args=[UNMAPPED_HEADER],
        ),
    )
    args = _parse_report("--org", "acme", "--all", "--json")
    assert args.func(args) == 0
    assert [body.get("cursor") for _, body in sent] == [None, "c1"]
    printed = capsys.readouterr()
    assert json.loads(printed.out) == {
        "entries": [ENTRY, MIRROR_ENTRY],
        "last_pass_at": "2026-01-01T00:05:00Z",
        "report_share": 0.8,
        "degraded": ["knowledge: watch_stale", "zz_part"],
        "ignored_args": [UNMAPPED_HEADER],
    }
    assert printed.err == ""


def test_report_prints_the_state_line_and_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _report_server(monkeypatch, _page(entries=[], last_pass_at=None))
    args = _parse_report("--org", "acme")
    assert args.func(args) == 0
    assert capsys.readouterr().out.startswith("Not evaluated yet: the threshold watch")
    refusal = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "every organization"}}
    _report_server(monkeypatch, refusal, status=403)
    args = _parse_report("--every-org")
    assert args.func(args) == 1
    assert capsys.readouterr().err.startswith("/v1/admin/vector_search.report → ")


def test_the_report_text_ends_with_each_pages_notes_and_its_json_holds_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the report's text drops a note of any page it read, prints one twice
    when two pages carry it, changes its standard output for pages that carry a part it
    does not word, or drops the line it words for one of the report's own; when
    `--json`, whose standard output is the page itself, prints the notes as lines; and
    when the `--all --json` document holds a note key while no page does."""
    clean = _page(next_cursor="c1"), _page(entries=[MIRROR_ENTRY])
    _report_server(monkeypatch, *clean)
    args = _parse_report("--org", "acme", "--all", "--json")
    assert args.func(args) == 0
    assert not {"degraded", "ignored_args"} & set(json.loads(capsys.readouterr().out))
    _report_server(monkeypatch, *clean)
    args = _parse_report("--org", "acme", "--all")
    assert args.func(args) == 0
    plain = capsys.readouterr()
    assert plain.out and plain.err == ""
    # The first page's own note, a note both carry, and the last page's own.
    _report_server(
        monkeypatch,
        clean[0] | {"degraded": ["zz_first", "zz_part"]},
        clean[1] | {"degraded": ["zz_part"], "ignored_args": [UNMAPPED_HEADER]},
    )
    assert args.func(args) == 0
    assert capsys.readouterr() == (
        plain.out,
        f"degraded: zz_first\n{DEGRADED_NOTE}\nnot applied by the server: {UNMAPPED_HEADER}\n",
    )
    _report_server(monkeypatch, _page(degraded=["knowledge: watch_stale"]))
    args = _parse_report("--org", "acme")
    assert args.func(args) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[0] == (
        "Partial: the threshold watch last completed a pass at 2026-01-01T00:05:00Z."
    )
    assert printed.err == "degraded: knowledge: watch_stale\n"
    _report_server(monkeypatch, _page(degraded=["zz_part"]))
    args = _parse_report("--org", "acme", "--json")
    assert args.func(args) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == _page(degraded=["zz_part"]) and printed.err == ""


THRESHOLD: dict[str, Any] = {
    "threshold_state": "report",
    "evaluated_method": "codes_first",
    "pending_build": None,
    "graph_refused": None,
    "share": 0.844,
    "binding": "vector_rows",
    "recommended": ["hnsw"],
    "scope_vectors": 1_856_800,
    "projected_p95_ms": 211.0,
    "cpu_ms_per_search": 422.0,
    "filtered_share": None,
    "scan_cpu_share": 0.31,
    "rate_source": "ledger",
    "flags": ["method_threshold_passed"],
    "evaluated_at": "2026-01-01T00:00:00Z",
}


@pytest.mark.parametrize(
    "detail",
    [{"code": "UNKNOWN_OP", "message": "no such operation", "did_you_mean": []}, "Not Found"],
)
def test_report_against_a_server_without_the_op_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], detail: object
) -> None:
    """A server without the op answers 404 `UNKNOWN_OP`, and an older build its
    transport's 404, which names no Loom code; `--every-org` names the route it asked."""
    _report_server(monkeypatch, {"detail": detail}, status=404)
    args = _parse_report("--org", "acme")
    assert args.func(args) == 1
    assert capsys.readouterr().err.splitlines()[-1] == knowledge_source.UNSERVED_LINE.format(
        op=cli.REPORT_OP
    )
    args = _parse_report("--every-org")
    assert args.func(args) == 1
    assert capsys.readouterr().err.splitlines()[-1] == knowledge_source.UNSERVED_LINE.format(
        op=cli.EVERY_ORG_ROUTE
    )


def test_status_prints_the_threshold_line_of_a_reported_scope(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status()
    status["classes"][0]["scopes"][0]["threshold"] = THRESHOLD
    server.answers = [(200, status)]
    assert _run("status") == 0
    assert (
        "    threshold report: 84% of the codes_first row threshold; projected p95 211 ms, "
        "422 ms CPU per search (recommended hnsw)"
    ) in capsys.readouterr().out.splitlines()


def test_the_threshold_line_ends_with_why_nothing_is_recommended() -> None:
    held = THRESHOLD | {"recommended": [], "share": 0.92, "projected_p95_ms": 230.0}
    assert cli.threshold_line(_scope(threshold=held | {"cpu_ms_per_search": 460.0})) == [
        "threshold report: 92% of the codes_first row threshold; projected p95 230 ms, 460 ms "
        f"CPU per search. {cli.no_recommendation('', None, None)}"
    ]
    helping = THRESHOLD | {
        "threshold_state": "clear",
        "binding": "filtered_share",
        "filtered_share": 0.8,
        "flags": ["method_not_helping"],
        "recommended": ["codes_first"],
    }
    assert cli.threshold_line(_scope(threshold=helping)) == [
        "not helping: 80% of reads filtered, key-range or version-resolved, which the graph "
        "does not serve (recommended codes_first)"
    ]
    clear = THRESHOLD | {"threshold_state": "clear", "binding": None, "flags": []}
    assert cli.threshold_line(_scope(threshold=clear)) == []
    assert cli.threshold_line(_scope()) == []
    assert cli.threshold_line(_scope(threshold=None)) == []


def test_a_scope_waiting_on_the_graph_it_set_names_its_build_phase() -> None:
    held = THRESHOLD | {"pending_build": "held", "recommended": []}
    (line,) = cli.threshold_line(_scope(configured="hnsw", threshold=held))
    assert line.endswith(f"CPU per search. {cli.no_recommendation('', 'held', None)}")
    waiting = ENTRY | {
        "vector_class": "documents",
        "scope": "",
        "configured": "hnsw",
        "pending_build": "held",
        "recommended": [],
        "cost": None,
    }
    assert cli._report_rows(1, waiting)[2] == f"      {cli.no_recommendation('', 'held', None)}"
    mirror = cli._report_rows(1, MIRROR_ENTRY)
    assert mirror[0].startswith(" 1  documents  acme/handbook  mirrored sources  ")
    assert mirror[2] == f"      {cli.no_recommendation('mirror', None, None)}"


def test_a_scope_whose_graph_is_refused_names_the_refusal() -> None:
    sentence = cli.no_recommendation("", None, "memory_budget")
    assert "vector index memory budget" in sentence
    held = THRESHOLD | {"graph_refused": "memory_budget", "recommended": []}
    (line,) = cli.threshold_line(_scope(configured="hnsw", threshold=held))
    assert line.endswith(f"CPU per search. {sentence}")
    refused = ENTRY | {
        "vector_class": "documents",
        "scope": "",
        "configured": "hnsw",
        "graph_refused": "memory_budget",
        "recommended": [],
        "cost": None,
    }
    assert cli._report_rows(1, refused)[2] == f"      {sentence}"


def test_a_scope_whose_move_waits_for_its_recall_check_names_the_phase() -> None:
    """A move whose recall check has not passed is worded in place of a graph's refusal,
    in the status line and the report row alike: the admin's set is under way."""
    sentence = cli.no_recommendation("", "moving", "memory_budget")
    assert "recall check" in sentence and "memory budget" not in sentence
    held = THRESHOLD | {
        "graph_refused": "memory_budget",
        "pending_build": "moving",
        "recommended": [],
    }
    (line,) = cli.threshold_line(_scope(configured="ivf", threshold=held))
    assert line.endswith(f"CPU per search. {sentence}")
    moving = ENTRY | {
        "vector_class": "documents",
        "scope": "",
        "configured": "ivf",
        "serving": "hnsw",
        "graph_refused": "memory_budget",
        "pending_build": "moving",
        "recommended": [],
        "cost": None,
    }
    assert cli._report_rows(1, moving)[2] == f"      {sentence}"


def test_a_derived_scope_reads_as_the_derived_shadow_with_the_other_sentence() -> None:
    """A report row of a derived shadow names it as the status line does, and one with
    no recommendation ends with the sentence of a scope with no phase or refusal: only
    memory's `derived` takes no set, and the report words no class."""
    derived = ENTRY | {"scope": "derived", "scope_kind": "derived", "recommended": [], "cost": None}
    rows = cli._report_rows(1, derived)
    assert rows[0].startswith(" 1  memory  acme/support  derived shadow  ")
    assert rows[2] == f"      {cli.no_recommendation('', None, None)}"
    held = THRESHOLD | {"recommended": []}
    (line,) = cli.threshold_line(_scope(scope="derived", threshold=held))
    assert line.endswith(f"CPU per search. {cli.no_recommendation('', None, None)}")
