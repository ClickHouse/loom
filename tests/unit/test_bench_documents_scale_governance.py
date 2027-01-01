"""bench/documents_scale_governance.py: the shape file and its actions, the failover leg's
outcome rules, the labelled leg's shares and statement checks, and the governance leg's
preview, receipt, export, residue, pack and verifier checks. No server, no store, no
spend: every check is a pure function over recorded answers, and the parts that call out
run against fakes."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import itertools
import json
import random
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from loom import cli_erasure_export

from bench import documents_scale_arms as arms
from bench import documents_scale_class as dsc
from bench import documents_scale_governance as gov
from server.core import naming, replicas, set_ids
from server.core.label_scope import AdmitContext, entry_parts, set_admitted
from server.core.principals import COLLECTION_PREFIX
from server.core.set_ids import set_id
from server.erasure.api.erasure import ErasureExportInput
from server.erasure.app.speaker_preview import MAX_DECISIONS_LISTED
from server.erasure.domain.speaker_match import QUOTE_RUN, quote_runs, quoted_runs
from server.identity.app.grants import enforce_principal_target
from server.knowledge.api.models_vector_search import (
    ClassStatus,
    ScopeStatus,
    VectorSearchStatusOutput,
)
from server.knowledge.domain.chunk_terms import VERSION_ID_SQL
from server.memory.app import decision_cascade
from server.memory.domain import lineage, refusals, run_reads
from server.memory.domain.decision_scope import decision_key
from server.memory.store import label_sets_pg
from server.observability import otel_probes
from server.operations.arguments import CARRIED_KEYS
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import Settings
from tests._inner_run import run_inner
from tests.unit.clock_fake import ManualClock

ROOT = Path(__file__).resolve().parents[2]


def _served(op: str, body: dict[str, Any], *, whole: bool = True) -> dict[str, Any]:
    """`body`, checked against the op's input model as the server reads it: no field it
    does not take, but the keys every call may carry (`CARRIED_KEYS`) and the grant
    preview fields the legs check the server for before sending them (`PUBLIC_GRANT`),
    and, for a `whole` body, every required field present."""
    model = OPERATIONS_BY_NAME[op].input_model
    later = set(gov.PUBLIC_GRANT.get(op, ()))
    unknown = set(body) - set(model.model_fields) - later - CARRIED_KEYS
    assert not unknown, f"{op} takes no {unknown}"
    required = {n for n, f in model.model_fields.items() if f.is_required()}
    assert not whole or required <= set(body), f"{op} needs {required - set(body)}"
    return body


def _written_bodies() -> dict[tuple[int, str], ast.Dict]:
    """Every request body the legs write out as a dict literal beside its op's name, by
    (line, op): an argument naming an op followed by its body (`api.ok(op, body)`, an
    `(op, body)` of a list of writes), or the `json=` of a post to `/v1/<op>`. A name
    bound to a dict literal in the same function reads as that literal."""
    tree = ast.parse(Path(gov.__file__).read_text(encoding="utf-8"))
    out: dict[tuple[int, str], ast.Dict] = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        bound: dict[str, list[ast.Dict]] = {}
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, ast.Dict):
                for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(t, ast.Name):
                        bound.setdefault(t.id, []).append(node.value)
        for node in ast.walk(fn):
            pairs: list[tuple[ast.expr, ast.expr]] = []
            if isinstance(node, ast.Call):
                pairs += zip(node.args, node.args[1:], strict=False)
                path = node.args[0] if node.args else None
                if isinstance(path, ast.Constant) and str(path.value).startswith("/v1/"):
                    op = ast.Constant(str(path.value).removeprefix("/v1/"))
                    pairs += [(op, kw.value) for kw in node.keywords if kw.arg == "json"]
            elif isinstance(node, ast.Tuple):
                pairs += zip(node.elts, node.elts[1:], strict=False)
            for op_node, body in pairs:
                if not (isinstance(op_node, ast.Constant) and op_node.value in OPERATIONS_BY_NAME):
                    continue
                if isinstance(body, ast.Dict):
                    out[(body.lineno, op_node.value)] = body
                elif isinstance(body, ast.Name):
                    for d in bound.get(body.id, []):
                        out[(d.lineno, op_node.value)] = d
    return out


def test_every_body_the_legs_write_out_is_one_its_op_takes() -> None:
    bodies = _written_bodies()
    sent = {op for _line, op in bodies}
    assert {
        "knowledge.legal_hold.place",
        "memory.delete",
        "knowledge.delete",
        "memory.link",
        "erasure.export",
        "knowledge.ingest",
        "knowledge.add",
        "grants.create",
        "erasure.status",
        "decision.record",
    } <= sent
    for (line, op), d in bodies.items():
        keys = [k.value for k in d.keys if isinstance(k, ast.Constant)]
        spread = any(k is None for k in d.keys)
        assert all(isinstance(k, str) for k in keys), f"line {line}"
        _served(op, dict.fromkeys(keys), whole=not spread)


def test_the_bodies_the_legs_build_are_ones_their_ops_take() -> None:
    _served("namespace.register", gov.register_body("acme-notes"))
    restrict = _served("namespace.register", gov.register_body("x", classification="restricted"))
    assert restrict["owner_email"] == "" and restrict["classification"] == "restricted"
    for op in ("knowledge.search", "search.query"):
        _served(op, dsc.search_body("acme-notes", "status", audience="public"))


# --- the shape file -----------------------------------------------------------------------


def _actions(*keys: str) -> dict[str, dict[str, list[str]]]:
    return {k: {"stop": ["ops", "stop", k], "start": ["ops", "start", k]} for k in keys}


def _shape(kind: str = "three_zone", **over: Any) -> dict[str, Any]:
    """A valid shape file of `kind`, with `over` replacing its top-level keys."""
    servers = [
        {"name": "srv-a", "zone": "z1", "url": "https://a.example.com"},
        {"name": "srv-b", "zone": "z2", "url": "https://b.example.com"},
    ]
    workers = [{"name": "worker-a", "zone": "z1"}]
    if kind == "three_zone":
        replicas = [
            {
                "name": f"ch-{z}",
                "zone": z,
                "http": f"https://ch-{z}.example.com",
                "keeper": f"k-{z}",
            }
            for z in ("z1", "z2", "z3")
        ]
        keepers = [["k-z1", "z1"], ["k-z2", "z2"], ["k-z3", "z3"]]
    elif kind == "two_replica":
        replicas = [
            {"name": "ch-z1", "zone": "z1", "http": "https://ch-z1.example.com", "keeper": "k-z1"},
            {"name": "ch-z2", "zone": "z2", "http": "https://ch-z2.example.com", "keeper": "k-z2"},
        ]
        keepers = [["k-z1", "z1"], ["k-z2", "z2"], ["k-z3", "z3"]]
    else:
        replicas = [
            {"name": "ch-1", "zone": "z1", "http": "https://ch-1.example.com"},
            {"name": "ch-2", "zone": "z2", "http": "https://ch-2.example.com"},
        ]
        keepers = []
    names = [n["name"] for n in (*servers, *workers, *replicas)] + [k for k, _z in keepers]
    zones = {n["zone"] for n in (*servers, *workers, *replicas)} | {z for _k, z in keepers}
    data = {
        "name": f"acme-{kind}",
        "kind": kind,
        "authority": "clickhouse",
        "servers": servers,
        "source_workers": workers,
        "replicas": replicas,
        "keepers": keepers,
        "actions": _actions(*names, *(f"zone:{z}" for z in sorted(zones))),
    }
    return {**data, **over}


@pytest.mark.parametrize("kind", ["shared", "three_zone", "two_replica"])
def test_each_valid_shape_is_accepted(kind: str) -> None:
    shape = gov.parse_shape(_shape(kind))
    assert shape.kind == kind
    assert shape.server_outside(shape.replicas[0].zone).zone != shape.replicas[0].zone


def test_two_replicas_with_keeper_nodes_only_on_their_hosts_are_refused() -> None:
    data = _shape("two_replica")
    data["keepers"] = [["k-z1", "z1"], ["k-z2", "z2"], ["k-z2b", "z2"]]
    data["actions"].update(_actions("k-z2b"))
    with pytest.raises(gov.ShapeRefused, match="zone that holds no replica"):
        gov.parse_shape(data)


def test_three_zones_with_two_keeper_nodes_in_one_zone_are_refused() -> None:
    data = _shape("three_zone")
    data["keepers"] = [["k-z1", "z1"], ["k-z2", "z2"], ["k-z3", "z2"]]
    with pytest.raises(gov.ShapeRefused, match="one Keeper node in each"):
        gov.parse_shape(data)


def test_a_shape_whose_stops_leave_no_server_serving_is_refused() -> None:
    data = _shape("three_zone")
    data["servers"] = data["servers"][:1]
    with pytest.raises(gov.ShapeRefused, match="servers: at least two"):
        gov.parse_shape(data)
    data = _shape("three_zone")
    for server in data["servers"]:
        server["zone"] = "z1"
    with pytest.raises(gov.ShapeRefused, match="servers: at least one outside zone z1"):
        gov.parse_shape(data)


@pytest.mark.parametrize("kind", ["shared", "three_zone", "two_replica"])
def test_every_server_in_the_second_replicas_zone_is_refused_where_that_zone_stops(
    kind: str,
) -> None:
    """The receipts part stops the second replica's whole zone on three zones alone;
    elsewhere it stops that replica and the servers beside it keep serving."""
    data = _shape(kind)
    for server in data["servers"]:
        server["zone"] = "z2"
    if kind != "three_zone":
        assert gov.parse_shape(data).stopped_zones == ["z1"]
        return
    with pytest.raises(gov.ShapeRefused, match="servers: at least one outside zone z2"):
        gov.parse_shape(data)


def test_a_component_without_a_start_action_is_refused_naming_it() -> None:
    data = _shape("shared")
    del data["actions"]["worker-a"]["start"]
    with pytest.raises(gov.ShapeRefused, match=r"actions\.worker-a: no start argv"):
        gov.parse_shape(data)


def test_a_zone_without_actions_is_refused() -> None:
    data = _shape("three_zone")
    del data["actions"]["zone:z3"]
    with pytest.raises(gov.ShapeRefused, match="zone:z3"):
        gov.parse_shape(data)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(replica_count=3),
        lambda d: d["replicas"][0].update(region="z1"),
        lambda d: d["servers"][0].update(port=8080),
    ],
)
def test_an_unknown_key_is_refused(mutate: Any) -> None:
    data = _shape("three_zone")
    mutate(data)
    with pytest.raises(gov.ShapeRefused, match="unknown key"):
        gov.parse_shape(data)


def test_a_missing_key_is_refused_rather_than_defaulted() -> None:
    data = _shape("shared")
    del data["authority"]
    with pytest.raises(gov.ShapeRefused, match="missing authority"):
        gov.parse_shape(data)


def test_an_argv_given_as_one_string_is_refused_naming_it() -> None:
    data = _shape("shared")
    data["actions"]["worker-a"]["stop"] = "ops stop worker-a"
    with pytest.raises(gov.ShapeRefused, match=r"actions\.worker-a\.stop: a list of strings"):
        gov.parse_shape(data)


def test_a_missing_shape_file_withholds_the_leg(tmp_path: Path) -> None:
    with pytest.raises(gov.ShapeRefused, match="no shape file"):
        gov.read_shape(None)
    with pytest.raises(gov.ShapeRefused):
        gov.read_shape(tmp_path / "absent.json")


def test_the_shape_check_entry_point_reports_the_shape_or_the_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = tmp_path / "shape.json"
    good.write_text(json.dumps(_shape("two_replica")))
    assert gov.main([str(good)]) == 0
    assert "two_replica" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**_shape("two_replica"), "kind": "one_box"}))
    assert gov.main([str(bad)]) == 2
    assert "kind" in capsys.readouterr().err


def _leg() -> gov.Leg:
    run = type("Run", (), {"env": {}, "result": {}, "out": ""})()
    return gov.Leg("failover", run)  # type: ignore[arg-type]


def test_a_legs_error_is_kept_on_its_row_beside_its_misses() -> None:
    leg = _leg()
    with gov.recorded(leg):
        raise dsc.NotBuilt("the server lacks knowledge.vector_search_report")
    assert leg.withheld == "not built: the server lacks knowledge.vector_search_report"
    assert leg.row()["verdict"] == "withheld"
    leg = _leg()
    with gov.recorded(leg):
        leg.miss("a write was lost")
        raise dsc.NotBuilt("the server lacks grants.create.dry_run")
    assert leg.withheld == ""
    assert leg.misses == ["a write was lost", "not built: the server lacks grants.create.dry_run"]
    leg = _leg()
    with gov.recorded(leg):
        raise dsc.Withheld("vector_method_report_share changed during the run")
    assert leg.withheld == "vector_method_report_share changed during the run"
    leg = _leg()
    with gov.recorded(leg):
        leg.miss("a write was lost")
        raise KeyError("rows")
    assert leg.misses == ["a write was lost", "KeyError: 'rows'"]
    assert leg.row()["verdict"] == "fail"
    leg = _leg()
    leg.miss("a write was lost")
    with pytest.raises(dsc.SpendCapReached), gov.recorded(leg):
        raise dsc.SpendCapReached()
    # Saved as it stopped: `run_legs` withholds the row it finds and keeps its misses.
    saved = leg.run.result["legs"]["failover"]["leg"]
    assert (saved["verdict"], saved["reason"]) == ("withheld", dsc.SPEND_CAP)
    assert saved["misses"] == ["a write was lost"]


def test_a_part_withheld_keeps_the_leg_from_passing_without_hiding_a_miss() -> None:
    leg = _leg()
    leg.parts_withheld.append("zone-loss trials: the server lacks grants.create.dry_run")
    row = leg.row()
    assert row["verdict"] == "withheld"
    assert row["withheld"] == "zone-loss trials: the server lacks grants.create.dry_run"
    leg.miss("a write was lost")
    assert leg.row()["verdict"] == "fail"
    assert leg.row()["parts_withheld"] == leg.parts_withheld


def _mix(verdict: str, reasons: list[str], **entries: str) -> dict[str, Any]:
    return {
        "verdict": {"verdict": verdict, "reasons": reasons},
        "entries": {name: {"verdict": v, "reason": f"{name} {v}"} for name, v in entries.items()},
        "rows": {"rate": {"verdict": "pass", "reason": "on schedule"}},
    }


def test_a_knowledge_read_the_window_cannot_bound_leaves_the_leg_unresolved() -> None:
    leg = _leg()
    report = _mix("unresolved", [], **{"search.plain": "unresolved", "search.date": "fail"})
    gov.judge_window(leg, gov.Window("erase-0", report))
    assert leg.unresolved == ["erase-0: search.plain: search.plain unresolved"]
    assert leg.misses == ["erase-0: search.date: search.date fail"]
    assert leg.row()["verdict"] == "unresolved"
    record = leg.measured["windows"]["erase-0"]
    assert record["knowledge_unresolved"] == ["search.plain: search.plain unresolved"]


def test_a_mix_withheld_for_an_entry_not_built_says_so_and_not_that_it_missed_its_rate() -> None:
    leg = _leg()
    unbuilt = _mix("withheld", ["not built: search.permissioned"], **{"search.plain": "fail"})
    gov.judge_window(leg, gov.Window("stop-a", unbuilt))
    assert leg.unresolved == ["stop-a: the load mix was withheld (not built: search.permissioned)"]
    assert leg.misses == []
    quiet = _mix("withheld", [])
    quiet["rows"]["answers"] = {"verdict": "withheld", "reason": "no replayed answer"}
    assert gov.Window("w", quiet).invalid == (
        "w: the load mix was withheld (answers: no replayed answer)"
    )
    assert gov.Window("w", _mix("pass", [])).invalid == ""


def test_a_server_lacking_an_op_or_a_field_is_named() -> None:
    served = {"grants.create": ["org", "namespace", "dry_run"], "search.query": ["org"]}
    wants = {**gov.PUBLIC_GRANT, **gov.VECTOR_REPORT}
    assert gov.unserved(served, wants) == [
        "grants.create.preview_sha256",
        "org.public_grants",
        "org.set_public_grants",
        "knowledge.vector_search_report",
    ]
    assert gov.unserved({**served, "grants.create": ["dry_run", "preview_sha256"]}, {}) == []


def test_a_replica_reads_its_parameters_in_the_text_format() -> None:
    assert gov.replica_params({"org": "acme", "rids": ["a", "b'c"], "since": 5}) == {
        "param_org": "acme",
        "param_rids": "['a', 'b\\'c']",
        "param_since": "5",
    }


def test_actions_run_the_argv_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(gov.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)))
    shape = gov.parse_shape(_shape("shared"))
    with gov.stopped(shape, "ch-1"):
        pass
    assert [argv for argv, _kw in calls] == [("ops", "stop", "ch-1"), ("ops", "start", "ch-1")]
    for argv, kw in calls:
        assert isinstance(argv, tuple)
        assert "shell" not in kw
        assert kw == {"check": True, "timeout": 600}


def test_a_start_runs_even_when_the_block_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(gov.subprocess, "run", lambda argv, **kw: calls.append(argv))
    shape = gov.parse_shape(_shape("shared"))
    with pytest.raises(RuntimeError), gov.stopped(shape, "srv-a"):
        raise RuntimeError("probe crashed")
    assert calls[-1] == ("ops", "start", "srv-a")


def test_a_start_runs_even_when_the_stop_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def run(argv: tuple[str, ...], **_kw: Any) -> None:
        calls.append(argv)
        if argv[1] == "stop":  # exits non-zero, perhaps after stopping the component
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(gov.subprocess, "run", run)
    monkeypatch.setattr(gov, "LEAD_S", 0.0)
    monkeypatch.setattr(gov, "DOWN_S", 0.0)
    shape = gov.parse_shape(_shape("shared"))
    both = [("ops", "stop", "ch-1"), ("ops", "start", "ch-1")]
    # The stop's error goes on to the leg, which records it as a miss.
    with pytest.raises(subprocess.CalledProcessError), gov.stopped(shape, "ch-1"):
        pytest.fail("the block ran with the stop failed")
    assert calls == both
    calls.clear()
    got = gov.Stream()
    with pytest.raises(subprocess.CalledProcessError):
        asyncio.run(gov.stop_for(shape, "ch-1", got))
    assert calls == both
    assert (got.stop_at, got.start_at > 0) == (0.0, True)


def test_catch_up_needs_every_replica_at_zero_delay_and_queue() -> None:
    assert gov.caught_up([[0, 0], [0, 0]])
    assert not gov.caught_up([[0, 0], [3, 0]])
    assert not gov.caught_up([[0, 1]])


SECRET_URL = "https://bench:s3cret@ch-1.example.com:8443"


def test_a_failed_replica_read_names_the_replica_never_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replica = replace(gov.parse_shape(_shape("shared")).replicas[0], http=SECRET_URL)
    request = httpx.Request("POST", SECRET_URL)
    answers: list[Any] = [
        httpx.Response(500, text="Code: 516. Authentication failed", request=request),
        httpx.ConnectError("[Errno 111] Connection refused", request=request),
    ]

    def post(*_a: Any, **_k: Any) -> httpx.Response:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gov.httpx, "post", post)
    leg = _leg()
    with gov.recorded(leg):
        gov.replica_query(replica, "SELECT 1")
    with gov.recorded(leg):
        gov.replica_query(replica, "SELECT 1")
    assert leg.misses == [
        "replica ch-1 answered 500: Code: 516. Authentication failed",
        "replica ch-1: ConnectError: [Errno 111] Connection refused",
    ]
    assert "s3cret" not in json.dumps(leg.row())


def test_catch_up_polls_again_past_a_replica_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unread = gov.ReplicaUnread("replica ch-1 answered 503: starting")
    readings: list[Any] = [unread, [0, 0], [0, 0]]

    def query(_replica: Any, _sql: str) -> list[Any]:
        reading = readings.pop(0)
        if isinstance(reading, Exception):
            raise reading
        return [reading]

    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(gov, "replica_query", query)
    monkeypatch.setattr(gov.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    assert gov.wait_caught_up(gov.parse_shape(_shape("shared"))) == gov.CATCH_UP_POLL_S
    assert readings == []


@pytest.mark.parametrize(
    ("last", "named"),
    [
        (gov.ReplicaUnread("replica ch-1 answered 516: Authentication failed"), True),
        ([3, 40], False),
    ],
)
def test_catch_up_past_its_wait_names_why_the_last_read_failed(
    monkeypatch: pytest.MonkeyPatch, last: Any, named: bool
) -> None:
    unread = gov.ReplicaUnread("replica ch-2: ConnectError: refused")
    clock = ManualClock(t=1_000.0)

    def query(_replica: Any, _sql: str) -> list[Any]:
        # Every read fails until the wait is over; the last one is `last`.
        reading = last if clock.t - 1_000.0 > gov.CATCH_UP_S else unread
        if isinstance(reading, Exception):
            raise reading
        return [reading]

    monkeypatch.setattr(gov, "replica_query", query)
    monkeypatch.setattr(gov.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    with pytest.raises(gov.Halt) as halted:
        gov.wait_caught_up(gov.parse_shape(_shape("shared")))
    wait = f"the replicas did not catch up within {gov.CATCH_UP_S:.0f} s"
    tail = "; the last read: replica ch-1 answered 516: Authentication failed"
    assert str(halted.value) == wait + (tail if named else "")


# --- the failover leg ---------------------------------------------------------------------


def test_only_the_two_consistent_zone_loss_outcomes_pass() -> None:
    passing = {
        combo
        for combo in itertools.product([True, False], repeat=4)
        if gov.zone_loss_outcome(*combo) == ""
    }
    # Listed with its row and journal record (the public search may then find it), or none.
    assert passing == {(True, True, True, True), (True, True, True, False), (False,) * 4}
    assert "half-present" in gov.zone_loss_outcome(True, False, True, False)
    assert "half-present" in gov.zone_loss_outcome(False, False, False, True)
    # With no journal store no change writes a record: the other three judge the grant.
    unjournaled = {
        (listed, row, hit)
        for listed, row, hit in itertools.product([True, False], repeat=3)
        if gov.zone_loss_outcome(listed, row, None, hit) == ""
    }
    assert unjournaled == {(True, True, True), (True, True, False), (False, False, False)}


def test_with_no_journal_store_the_trial_reads_no_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    def query(_replica: Any, sql: str, *_a: Any, **_k: Any) -> list[list[Any]]:
        read.append(sql)
        return [[1]]

    monkeypatch.setattr(gov, "replica_query", query)
    shape = gov.parse_shape(_shape("two_replica"))
    run = type("Run", (), {"env": {}})()
    args = (run, shape, shape.replicas[1], "col-x", "rid", "zone-loss-0")
    assert gov.grant_state(*args, False) == (True, None)  # type: ignore[arg-type]
    assert not any("governance_outbox" in sql for sql in read)
    assert gov.grant_state(*args, True) == (True, True)  # type: ignore[arg-type]
    assert "governance_outbox" in read[-1]


@pytest.mark.parametrize(("stdout", "configured"), [("{}\n", True), ("null\n", False)])
def test_the_journal_store_is_probed_once_through_an_empty_landing_read(
    monkeypatch: pytest.MonkeyPatch, stdout: str, configured: bool
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(gov.subprocess, "run", run)
    assert gov.journal_configured(type("Run", (), {"env": {}})()) is configured  # type: ignore[arg-type]
    # No record id, no wait: the read answers at once whether a store is configured.
    assert len(calls) == 1 and calls[0][-1] == "0.0"


class _Outbox:
    """The governance outbox in either store: each row (record id, org, kind, change id,
    body) answers the statement's filter, as the stores apply it."""

    def __init__(self, rows: list[tuple[str, str, str, str, str]]) -> None:
        self.rows = rows
        self.sent: list[str] = []

    def _match(self, org: str, rids: list[str], kind: str, jti: str) -> list[tuple[str, str]]:
        return [
            (r, c)
            for r, o, k, c, body in self.rows
            if (o == org and c in rids) or (o == "" and k == kind and jti in body)
        ]

    def query(self, sql: str, *, parameters: dict[str, Any], **_kw: Any) -> Any:
        self.sent.append(sql)
        p = parameters
        rows = self._match(p["org"], p["rids"], p["kind"], p["jti"])
        return type("Result", (), {"result_rows": rows})()

    async def fetch(self, sql: str, *args: Any) -> list[tuple[str, str]]:
        self.sent.append(sql)
        _t0, org, rids, kind, jti = args
        return self._match(org, rids, kind, jti)


RIDS = {"legal hold": "rid-hold", "memory deletion": "rid-delete"}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_the_restrictive_records_are_read_by_request_id_and_the_revocation_by_its_key(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    outbox = _Outbox(
        [
            ("r1", "scale-org", "legal_holds", "rid-hold", "{}"),
            ("r2", "scale-org", "memory.delete", "rid-delete", "{}"),
            # Filed on the deployment under no org, under a change id of its own.
            ("r3", "", "revoked_tokens", "a1b2", '{"rows":[{"key":{"jti":"jti-1"}}]}'),
            # Another token's revocation, and a change of the mix in the bench org.
            ("r4", "", "revoked_tokens", "c3d4", '{"rows":[{"key":{"jti":"jti-2"}}]}'),
            ("r5", "scale-org", "namespace_grants", "rid-mix", "{}"),
        ]
    )
    monkeypatch.setattr(gov.ds, "ORG", "scale-org")
    monkeypatch.setattr(gov, "_pg_run", lambda _env, fn: asyncio.run(fn(outbox)))
    run = type("Run", (), {"env": {}, "ch": outbox})()
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    rows = gov.journal_rows(run, authority, t0, RIDS, "jti-1")  # type: ignore[arg-type]
    assert sorted(rows) == [("r1", "legal hold"), ("r2", "memory deletion"), ("r3", "revocation")]
    assert gov.unjournalled(change for _r, change in rows) == []
    assert "org = ''" in outbox.sent[-1] and "governance_outbox" in outbox.sent[-1]


def test_a_restrictive_change_that_wrote_no_journal_record_misses_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert gov.unjournalled(["legal hold", "legal hold"]) == [
        "the revocation wrote no governance journal record",
        "the memory deletion wrote no governance journal record",
    ]
    landed: list[list[str]] = []

    def land(_run: Any, ids: list[str], _deadline: float) -> dict[str, float | None]:
        landed.append(ids)
        return {i: 1_010.0 for i in ids}

    monkeypatch.setattr(gov, "journal_rows", lambda *_a: [("r1", "legal hold")])
    monkeypatch.setattr(gov, "journal_landed", land)
    run = type("Run", (), {"result": {}, "out": ""})()
    leg = gov.Leg("failover", run)
    shape = gov.parse_shape(_shape("two_replica"))
    replied = dict.fromkeys(gov.RESTRICTIVE, 1_000.0)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    assert gov.journal_records(leg, shape, "s", t0, replied, RIDS, "jti-1") == {"r1": 10.0}
    assert leg.misses == [
        "s: the revocation wrote no governance journal record",
        "s: the memory deletion wrote no governance journal record",
    ]
    assert landed == [["r1"]]


class _Revoked:
    """`loom.revoked_tokens` in Postgres, keyed by (kind, key), as `pg_revocation` stores
    a revocation."""

    def __init__(self, stored: set[tuple[str, str]]) -> None:
        self.stored = stored
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.sent.append((sql, args))
        return int(tuple(args) in self.stored)


@pytest.mark.parametrize("stored", [True, False])
def test_under_postgres_the_revocation_is_read_where_it_is_stored(
    monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    from server.auth import pg_revocation

    pg = _Revoked({pg_revocation.split("jti-1")} if stored else set())
    monkeypatch.setattr(gov, "_pg_run", lambda _env, fn: asyncio.run(fn(pg)))

    def replica(*_a: Any, **_k: Any) -> list[list[Any]]:
        raise AssertionError("under Postgres no replica holds the revocation")

    monkeypatch.setattr(gov, "replica_query", replica)
    shape = replace(gov.parse_shape(_shape("two_replica")), authority="postgres")
    run = type("Run", (), {"env": {}})()
    assert gov.revocation_held(run, shape, shape.replicas[1], "jti-1", "s") is stored
    ((sql, args),) = pg.sent
    assert "FROM loom.revoked_tokens WHERE kind = $1 AND key = $2" in sql
    assert args == pg_revocation.split("jti-1")


def test_under_clickhouse_the_revocation_is_read_on_the_returned_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[tuple[str, str, dict[str, Any]]] = []

    def replica(r: Any, sql: str, params: dict[str, Any], **kw: Any) -> list[list[Any]]:
        read.append((r.name, sql, kw["settings"]))
        return [[1]]

    monkeypatch.setattr(gov, "replica_query", replica)
    shape = gov.parse_shape(_shape("two_replica"))
    run = type("Run", (), {"env": {}})()
    assert gov.revocation_held(run, shape, shape.replicas[1], "jti-1", "s") is True
    ((name, sql, settings),) = read
    assert name == shape.replicas[1].name and "revoked_tokens FINAL" in sql
    assert settings["select_sequential_consistency"] == 1


def test_the_confirm_carries_the_dry_runs_hash_as_preview_sha256() -> None:
    dry = {"org": "acme", "namespace": "c", "subject": "public", "role": "viewer", "dry_run": True}
    body = gov.confirm_body(dry, {"granted": False, "preview": {"preview_sha256": "ab12"}})
    assert body["preview_sha256"] == "ab12"
    assert "dry_run" not in body
    assert gov.grant_miss({"granted": True}) == ""
    assert gov.grant_miss({"granted": False}) == "public grant not applied"
    assert gov.grant_miss({}) == "public grant not applied"


class _FakeApi:
    """An `Api` answering grants.create with a dry run's answer every time, and the org's
    public grants switch as `switch_on`, each body checked against its op's input model."""

    def __init__(self, *_a: Any, switch_on: bool = False, **_k: Any) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.switch_on = switch_on

    def ok(self, op: str, body: dict[str, Any], rid: str = "") -> dict[str, Any]:
        self.sent.append((op, _served(op, body)))
        if op == "grants.create":
            return {"granted": False, "preview": {"preview_sha256": "ab12"}}
        if op == "org.public_grants":
            return {"enabled": self.switch_on}
        return {}

    def post(self, op: str, body: dict[str, Any], rid: str = "") -> Any:
        self.sent.append((op, _served(op, body)))
        return type("R", (), {"status_code": 200})()

    def close(self) -> None:
        pass


@pytest.mark.parametrize("on", [False, True])
def test_a_public_grant_turns_the_org_s_switch_on_only_when_it_is_off(on: bool) -> None:
    api = _FakeApi(switch_on=on)
    gov.grant_public(api, "col-a", "rid-1")  # type: ignore[arg-type]
    sent = [op for op, _ in api.sent]
    assert sent[0] == "org.public_grants"
    turned = [body for op, body in api.sent if op == "org.set_public_grants"]
    assert turned == ([] if on else [{"org": gov.ds.ORG, "enabled": True, "reason": "benchmark"}])
    assert sent[-2:] == ["grants.create", "grants.create"]


def test_a_grant_not_applied_fails_the_trial_before_the_zone_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acted: list[Any] = []
    api = _FakeApi()
    monkeypatch.setattr(gov, "admin_api", lambda run, url="": api)
    monkeypatch.setattr(gov, "Api", _FakeApi)
    monkeypatch.setattr(gov, "mint_token", lambda *a, **k: "tok")
    monkeypatch.setattr(gov, "revoke", lambda *a: type("R", (), {"status_code": 200})())
    monkeypatch.setattr(gov, "act", lambda *a: acted.append(a))
    shape = gov.parse_shape(_shape("three_zone"))
    run = type("Run", (), {"base_url": "https://loom.example.com"})()
    leg = gov.Leg("failover", run)  # type: ignore[arg-type]
    trial = gov.zone_trial(leg, shape, 0, True)
    assert trial["miss"] == "public grant not applied"
    assert acted == []
    confirm = [b for op, b in api.sent if op == "grants.create"][-1]
    assert confirm["preview_sha256"] == "ab12" and "dry_run" not in confirm
    created = [b for op, b in api.sent if op == "collection.create"]
    assert created and created[0]["namespace"].startswith("col-")


def test_a_token_refused_before_its_revocation_ends_the_trial_unproven(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acted: list[Any] = []
    revoked: list[Any] = []

    class Refused(_FakeApi):
        def post(self, op: str, body: dict[str, Any], rid: str = "") -> Any:
            self.sent.append((op, _served(op, body)))
            return type("R", (), {"status_code": 401})()

    monkeypatch.setattr(gov, "admin_api", lambda run, url="": _FakeApi())
    monkeypatch.setattr(gov, "Api", Refused)
    monkeypatch.setattr(gov, "mint_token", lambda *a, **k: "tok")
    monkeypatch.setattr(gov, "revoke", lambda *a: revoked.append(a))
    monkeypatch.setattr(gov, "act", lambda *a: acted.append(a))
    run = type("Run", (), {"base_url": "https://loom.example.com"})()
    leg = gov.Leg("failover", run)  # type: ignore[arg-type]
    trial = gov.zone_trial(leg, gov.parse_shape(_shape("three_zone")), 0, True)
    assert trial["miss"] == "the token answered 401 before its revocation"
    assert revoked == [] and acted == []
    assert gov.token_read_miss(200) == ""


def test_tokens_are_minted_under_the_runs_settings_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def check_output(argv: list[str], **kw: Any) -> str:
        seen.update(kw, argv=argv)
        return "a notice\ntok.en.sig\n"

    monkeypatch.setattr(gov.subprocess, "check_output", check_output)
    run = type("Run", (), {"env": {"LOOM_CH_HOST": "ch.example.com"}})()
    assert gov.mint_token(run, "bench-x", ["a", "b"], "writer") == "tok.en.sig"  # type: ignore[arg-type]
    assert seen["env"]["LOOM_CH_HOST"] == "ch.example.com"
    assert seen["env"]["LOOM_ENV_FILE"] == ""
    assert seen["argv"][seen["argv"].index("--namespaces") + 1] == "a,b"


def test_a_search_answers_hits_are_read_from_each_section() -> None:
    answer = {
        "memory": {"results": [{"memory_id": "m1"}]},
        "knowledge": {"results": [{"source_uri": "d1"}]},
        "tracker": None,
    }
    assert gov.section_hits(answer) == [{"memory_id": "m1"}, {"source_uri": "d1"}]
    assert gov.section_hits({"results": [{"source_uri": "d1"}]}) == []


class _MixRun:
    """A class run whose load mix only runs its part, its spend read from `spent`."""

    charge = dsc.ClassRun.charge
    beside_mix = dsc.ClassRun.beside_mix

    def __init__(self, spent: list[float]) -> None:
        self.spend = dsc.Spend(10.0, 0.0, 0.0)
        self.ch, self.spent = None, iter(spent)
        self.load, self.mirrored = object(), ""
        self.result: dict[str, Any] = {}
        self.out = ""

    def keep(self, *_a: Any) -> None:
        pass


def test_each_mix_window_is_planned_on_the_cap_the_leg_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caps: list[float] = []

    async def run_mix(_load: Any, plan: Any, _mirrored: Any, extra: Any) -> Any:
        caps.append(plan.spend_cap_usd)
        return {}, await extra()

    async def part() -> None:
        return None

    run = _MixRun([1.0, 3.0, 3.0, 6.0, 10.0])
    monkeypatch.setattr(gov.dsl, "run_mix", run_mix)
    monkeypatch.setattr(gov.dsl, "spent_since", lambda _ch, _t: next(run.spent))
    gov.mix_window(run, "w1", 60.0, part)  # type: ignore[arg-type]
    gov.mix_window(run, "w2", 60.0, part)  # type: ignore[arg-type]
    # The second window has what the first and the work between them left.
    assert caps == [9.0, 7.0]
    with pytest.raises(dsc.SpendCapReached):
        gov.mix_window(run, "w3", 60.0, part)  # type: ignore[arg-type]
    assert len(caps) == 2


def _window_report(p95_ms: float, verdict: str = "pass") -> dict[str, Any]:
    """A load mix window on schedule whose plain search answered at `p95_ms`, judged
    `verdict`."""
    plain = {"name": "search.plain", "verdict": verdict, "reason": "ok", "calls": 40, "ok": 40}
    return {
        "rows": {"rate": dsc.row("pass", "on schedule")},
        "entries": {"search.plain": {**plain, "p95_ms": p95_ms, "p99_ms": 2 * p95_ms}},
    }


def test_a_window_beside_a_part_joins_the_mix_the_targets_read_and_a_stops_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reports = iter([_window_report(900.0), _window_report(9000.0, "fail")])

    async def run_mix(_load: Any, _plan: Any, _mirrored: Any, extra: Any) -> Any:
        return next(reports), await extra()

    async def part() -> None:
        return None

    run = _MixRun([0.0] * 4)
    monkeypatch.setattr(gov.dsl, "run_mix", run_mix)
    monkeypatch.setattr(gov.dsl, "spent_since", lambda _ch, _t: next(run.spent))
    gov.mix_window(run, "w1", 60.0, part)  # type: ignore[arg-type]
    seen = {"search.plain": {"windows": {"pass": 1}, "p95_ms": 900.0, "p99_ms": 1800.0}}
    assert run.result["mix"] == seen
    # A stop's reads may miss while the component is down: its window stays out.
    gov.mix_window(run, "stop", 60.0, part, targets=False)  # type: ignore[arg-type]
    assert run.result["mix"] == seen


class _Halt(Exception):
    """Stops a part at its first mix window."""


def test_a_stops_window_stays_out_of_the_targets_mix_and_a_labelled_phases_joins_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fed: list[tuple[str, bool]] = []

    def window(_run: Any, step: str, *_a: Any, targets: bool = True) -> Any:
        fed.append((step, targets))
        raise _Halt

    monkeypatch.setattr(gov, "mix_window", window)
    monkeypatch.setattr(gov, "writer_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(gov, "admin_api", lambda _run: _FakeApi())
    monkeypatch.setattr(gov, "Api", _FakeApi)
    monkeypatch.setattr(gov, "begin_run", lambda *_a: "run-1")
    monkeypatch.setattr(gov, "label_readers", lambda _run: {})
    run = type("Run", (), {"base_url": "https://loom.example.com", "result": {}, "out": ""})()
    shape = gov.parse_shape(_shape("three_zone"))
    with pytest.raises(_Halt):
        gov.stops(gov.Leg("failover", run), shape)  # type: ignore[arg-type]
    with pytest.raises(_Halt):
        gov.labelled_phase(gov.Leg("labelled", run), {}, "10%", [], {})  # type: ignore[arg-type]
    # Reads beside a stop may miss while the component is down; the labelled readers'
    # must keep the targets.
    stop = "stop-" + re.sub(r"[^a-z0-9]+", "-", shape.servers[0].name.lower())
    assert fed == [(stop, False), ("labelled-10%", True)]


def test_the_governance_legs_erasure_windows_join_the_mix_the_targets_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run_mix(_load: Any, _plan: Any, _mirrored: Any, extra: Any) -> Any:
        return _window_report(700.0), await extra()

    class Done:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"status": "completed"}

    run = _MixRun([0.0] * 2)
    monkeypatch.setattr(gov.dsl, "run_mix", run_mix)
    monkeypatch.setattr(gov.dsl, "spent_since", lambda _ch, _t: next(run.spent))
    api = type("Api", (), {"post": lambda *_a, **_k: Done()})()
    leg = gov.Leg("governance", run)  # type: ignore[arg-type]
    g = gov.Gov(leg, api, {}, tmp_path, "clickhouse")  # type: ignore[arg-type]
    last, _seconds = gov.wait_erasure(g, "e1", "erase-person")
    assert last == {"status": "completed"}
    assert run.result["mix"]["search.plain"]["windows"] == {"pass": 1}
    assert run.result["mix"]["search.plain"]["p95_ms"] == 700.0


def test_a_server_without_grant_previews_withholds_the_zone_loss_trials_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def lacking(_api: Any, wants: Any) -> None:
        raise dsc.NotBuilt(f"the server lacks {', '.join(wants)}")

    monkeypatch.setattr(gov, "admin_api", lambda run, url="": _FakeApi())
    monkeypatch.setattr(gov, "need_ops", lacking)
    monkeypatch.setattr(gov, "zone_trial", lambda *a: pytest.fail("no trial runs"))
    leg = _leg()
    gov.zone_loss(leg, gov.parse_shape(_shape("two_replica")), True)
    lacks = "not built: the server lacks grants.create, org.public_grants, org.set_public_grants"
    assert leg.parts_withheld == [f"zone-loss trials: {lacks}"]
    assert leg.measured["zone_loss"] == {"withheld": lacks}
    assert leg.misses == [] and leg.row()["verdict"] == "withheld"
    shared = _leg()
    gov.zone_loss(shared, gov.parse_shape(_shape("shared")), True)
    assert shared.parts_withheld == []


def test_a_shape_file_naming_another_memory_authority_withholds_the_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(gov, "storage_authority", lambda url: asked.append(url) or "postgres")
    monkeypatch.setattr(gov, "wait_caught_up", lambda _shape: pytest.fail("no part runs"))
    leg = _leg()
    gov.failover_parts(leg, gov.parse_shape(_shape("shared")))
    assert asked == ["https://a.example.com"]
    assert (
        leg.withheld == "the shape file names the clickhouse memory authority; srv-a runs postgres"
    )
    assert leg.row()["verdict"] == "withheld"
    parts = ["stops", "zone_loss", "required_receipts", "restrictive_changes"]
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(gov, "wait_caught_up", lambda _shape: 0.0)
    for name in parts:
        monkeypatch.setattr(gov, name, lambda _leg, _shape, *a, n=name: ran.append((n, *a)))
    # A shared shape judges no journal record, so the store is never probed.
    monkeypatch.setattr(gov, "journal_configured", lambda _run: pytest.fail("not probed"))
    same = _leg()
    gov.failover_parts(same, gov.parse_shape(_shape("shared", authority="postgres")))
    assert same.withheld == ""
    assert ran == [
        ("stops",),
        ("zone_loss", False),
        ("required_receipts",),
        ("restrictive_changes", False),
    ]
    # An asynchronous shape's parts are told once whether the deployment has a store.
    probed: list[Any] = []
    monkeypatch.setattr(gov, "journal_configured", lambda run: probed.append(run) or False)
    ran.clear()
    two = _leg()
    gov.failover_parts(two, gov.parse_shape(_shape("two_replica", authority="postgres")))
    assert probed == [two.run]
    assert [r for r in ran if len(r) > 1] == [("zone_loss", False), ("restrictive_changes", False)]


def test_a_trial_misses_a_revoked_token_that_still_reads_or_a_public_search_that_fails() -> None:
    assert gov.trial_misses(401, 200, "") == []
    assert gov.trial_misses(401, 403, "") == []
    assert gov.trial_misses(403, 200, "") == ["the revoked token answered 403"]
    assert gov.trial_misses(200, 500, "half") == [
        "the revoked token answered 200",
        "the public search answered 500",
        "half",
    ]


def test_the_probes_read_inside_the_run_by_header_and_write_as_a_writer() -> None:
    read, write = gov.probe_calls(3, "stop", "status", "run-1", reader="prober", writer="sync")
    assert read.path == "/v1/search.query" and write.path == "/v1/memory.set"
    assert read.headers[gov.RUN_HEADER] == "run-1"
    assert read.headers["Authorization"] == "Bearer prober"
    assert gov.RUN_HEADER not in write.headers
    assert write.headers["Authorization"] == "Bearer sync"
    _served("search.query", read.body)
    _served("memory.set", write.body)
    assert "run_id" not in read.body


def test_a_claim_is_read_from_the_token() -> None:
    token = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJib3QtYSIsImp0aSI6Imp0aS0xIn0.sig"
    assert gov.claim(token, "sub") == "bot-a"
    assert gov.claim(token, "jti") == "jti-1"
    assert gov.claim(token, "exp") == ""


def test_the_paired_reads_go_inside_the_run_as_a_writer_and_outside_as_the_bot() -> None:
    inside = gov.paired_call(0, "p", "status", "run-1", inside="writer", outside="bot")
    outside = gov.paired_call(1, "p", "status", "run-1", inside="writer", outside="bot")
    assert inside.headers[gov.RUN_HEADER] == "run-1"
    assert inside.headers["Authorization"] == "Bearer writer"
    assert gov.RUN_HEADER not in outside.headers
    assert outside.headers["Authorization"] == "Bearer bot"
    for c in (inside, outside):
        _served("search.query", c.body)


def test_the_calls_beside_a_revoke_name_their_namespace_and_token() -> None:
    kinds = {}
    for i in range(5):
        kind, target, c = gov.revoke_call(
            i,
            0,
            "rev",
            "status",
            ["t1"],
            holder="holder",
            admin="admin",
            public_ns="col-public",
            writer="sync",
        )
        kinds[kind] = (target, c)
        _served(c.path.removeprefix("/v1/"), c.body)
    assert kinds["holder"][1].headers["Authorization"] == "Bearer holder"
    target, public = kinds["public"]
    assert target == public.body["namespace"] == "col-public"
    assert public.body["audience"] == "public"
    assert public.headers["Authorization"] == "Bearer admin"
    assert kinds["write"][1].headers["Authorization"] == "Bearer sync"


def test_required_receipts_answer_as_each_shape_must() -> None:
    # A search answers its hits in sections, as `search.query` and `loom_search` do.
    hit = {"memory": {"results": []}, "knowledge": {"results": [{"source_uri": "a"}]}}
    refused = {"error": {"code": "read_receipts_unavailable"}}
    assert gov.receipts_miss("three_zone", 200, hit) == ""
    assert gov.receipts_miss("shared", 200, {"citations": [1]}) == ""
    assert gov.receipts_miss("three_zone", 503, refused) != ""
    assert gov.receipts_miss("shared", 200, {"knowledge": {"results": []}}) != ""
    assert gov.receipts_miss("two_replica", 503, refused) == ""
    assert gov.receipts_miss("two_replica", 200, hit) != ""
    assert gov.receipts_miss("two_replica", 503, {**refused, **hit}) != ""


def test_a_restrictive_change_refused_for_too_few_replicas_is_a_miss() -> None:
    ok = type("R", (), {"status_code": 200, "text": "{}"})()
    refused = type("R", (), {"status_code": 500, "text": "Code: 285. TOO_FEW_LIVE_REPLICAS"})()
    assert gov.change_misses({"revocation": ok}) == []
    assert gov.change_misses({"legal hold": refused}) == [
        "legal hold answered 500 for too few replicas"
    ]


def test_each_journal_record_lands_within_its_bound_from_its_change() -> None:
    replied = {"r1": 100.0, "r2": 100.0}
    assert gov.land_misses(replied, {"r1": 150.0, "r2": 160.0}) == []
    misses = gov.land_misses(replied, {"r1": 170.0, "r2": None})
    assert any("r1 landed 70 s" in m for m in misses)
    assert any("r2 did not land" in m for m in misses)


def _probes(stop: float, slow_until: float) -> list[gov.Probe]:
    out = []
    for i in range(0, 900):
        at = stop - 60 + i * 0.5
        ms = 4000.0 if stop <= at < slow_until else 100.0
        out.append(gov.Probe(at, ms, 200, None, f"class-failover-x-{i}"))
    return out


def test_recovery_is_the_first_window_back_within_the_targets() -> None:
    probes = _probes(1000.0, 1100.0)
    assert gov.recovery_s(probes, 1000.0) == 100.0
    assert gov.recovery_miss(probes, 1000.0) == ""
    late = _probes(1000.0, 1000.0 + gov.RECOVERY_S + 60)
    assert gov.recovery_miss(late, 1000.0) != ""


def test_a_stop_that_loses_a_write_or_a_receipt_misses() -> None:
    probes = _probes(1000.0, 1010.0)
    probes[5] = replace(probes[5], status=503, retry=503)
    stream = gov.Stream(probes=probes, acknowledged=["m1", "m2"], stop_at=1000.0)
    receipts = {probes[0].rid: 0} | {p.rid: 1 for p in probes[1:]}
    misses = gov.kill_misses(stream, {"m1": True, "m2": False}, receipts, run_reads=0)
    assert "1 reads failed beyond their retry" in misses
    assert "1 acknowledged writes were lost" in misses
    assert "the run's reads were not recorded" in misses
    assert "1 served bot reads have no read receipt" in misses


class _RunReads:
    """`loom.run_reads` of one run in either store, counted by the kind a statement binds:
    `run.begin` writes the run's `begin` row under the run's key."""

    def __init__(self) -> None:
        self.kinds = [run_reads.BEGIN]

    def query(self, sql: str, *, parameters: dict[str, Any], **_kw: Any) -> Any:
        assert "kind = {kind:String}" in sql
        return type("Result", (), {"result_rows": [(self.kinds.count(parameters["kind"]),)]})()

    async def fetchval(self, sql: str, *args: Any) -> int:
        assert "kind = $3" in sql
        return self.kinds.count(args[2])


def test_a_run_holding_only_its_begin_row_recorded_no_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _RunReads()
    monkeypatch.setattr(gov, "_pg_run", lambda _env, fn: asyncio.run(fn(store)))
    run = type("Run", (), {"env": {}, "ch": store})()
    for authority in ("clickhouse", "postgres"):
        assert gov.run_read_rows(run, authority, "run-1") == 0  # type: ignore[arg-type]
    stream = gov.Stream(probes=_probes(1000.0, 1010.0), stop_at=1000.0)
    assert gov.kill_misses(stream, {}, {}, run_reads=0) == ["the run's reads were not recorded"]
    store.kinds += [run_reads.READ, run_reads.READ]
    for authority in ("clickhouse", "postgres"):
        assert gov.run_read_rows(run, authority, "run-1") == 2  # type: ignore[arg-type]
    assert gov.kill_misses(stream, {}, {}, run_reads=2) == []


def test_a_served_read_with_no_receipt_row_is_unrecorded() -> None:
    assert gov.unrecorded(dict.fromkeys(["r1", "r2"], 0) | {"r1": 2}) == ["r2"]


def test_only_the_sources_a_worker_syncs_have_a_watermark() -> None:
    listed = {
        "sources": [
            {
                "name": "wiki",
                "worker_subject": "worker-a",
                "sync": {"last_synced_at": "t1", "last_full_at": "f1"},
            },
            {"name": "inline", "worker_subject": "", "sync": {"last_synced_at": "t1"}},
            {"name": "fresh", "worker_subject": "worker-a", "sync": {}},
        ]
    }
    assert gov.worker_sources("a", listed) == {
        "a/wiki": {"last_synced_at": "t1", "last_full_at": "f1"}
    }


# Seconds since the epoch of the times below: the worker came back at RESTART.
RESTART = 1_767_225_600.0  # 2026-01-01T00:00:00Z
EARLIER, LATER = "2025-12-31T23:59:30Z", "2026-01-01T00:05:00+00:00"


def test_sync_must_resume_from_its_watermark_after_the_restart() -> None:
    before = {"last_synced_at": EARLIER, "last_full_at": "2025-12-01T00:00:00Z"}
    resumed = {**before, "last_synced_at": LATER}
    assert gov.sync_miss(before, resumed, RESTART) == ""
    full = {"last_synced_at": LATER, "last_full_at": LATER}
    assert "full pass" in gov.sync_miss(before, full, RESTART)
    assert "full pass" in gov.sync_miss(before, {**resumed, "last_full_at": ""}, RESTART)
    # A full listing completed before the stop is not one since the restart.
    assert gov.sync_miss(before, {**resumed, "last_full_at": EARLIER}, RESTART) == ""
    assert "did not resume" in gov.sync_miss(before, before, RESTART)
    # A pass that ended between the first read and the stop is no resumption.
    ended_before = {**before, "last_synced_at": "2025-12-31T23:59:59"}
    assert "did not resume" in gov.sync_miss(before, ended_before, RESTART)
    assert "did not resume" in gov.sync_miss(before, {**before, "last_synced_at": "soon"}, RESTART)


def test_a_source_is_judged_once_it_synced_after_the_restart_or_its_interval_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {"a/wiki": {"last_synced_at": EARLIER, "last_full_at": ""}}
    moved = {"a/wiki": {"last_synced_at": "2025-12-31T23:59:50Z", "last_full_at": ""}}
    synced = {"a/wiki": {"last_synced_at": LATER, "last_full_at": ""}}
    assert gov.iso_epoch(LATER) == RESTART + 300 == gov.iso_epoch("2026-01-01T00:05:00")
    assert gov.iso_epoch("") == gov.iso_epoch(None) == 0.0
    assert not gov.synced_again(before, before, RESTART)
    assert not gov.synced_again(before, moved, RESTART)
    assert not gov.synced_again(before, {}, RESTART)
    assert gov.synced_again(before, synced, RESTART)
    assert gov.synced_again({}, {}, RESTART)
    clock = ManualClock(t=RESTART)
    states = iter([before, moved, synced])
    monkeypatch.setattr(gov.time, "time", clock.time)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    monkeypatch.setattr(gov, "source_states", lambda _api: next(states))
    after = gov.wait_synced(None, before, RESTART, until=RESTART + 1_000)  # type: ignore[arg-type]
    assert after == synced
    assert clock.sleeps == [gov.SYNC_POLL_S] * 2
    monkeypatch.setattr(gov, "source_states", lambda _api: moved)
    until = clock.t + 100
    assert gov.wait_synced(None, before, RESTART, until=until) == moved  # type: ignore[arg-type]
    assert until <= clock.t < until + gov.SYNC_POLL_S


# --- the labelled leg ---------------------------------------------------------------------


def test_the_label_sets_are_sixteen_distinct_pairs_with_the_servers_ids() -> None:
    entries = [f"lab-in-{i}#0" for i in range(gov.LABEL_INPUTS)]
    sets = gov.label_sets(entries)
    assert len(sets) == gov.LABEL_SETS == len({sid for sid, _k in sets})
    assert all(sid == set_id(keys) and len(keys) == 2 for sid, keys in sets)


def test_the_label_sets_keep_their_entries_as_a_reader_is_admitted_to_them() -> None:
    entries = [f"lab-in-{i}#7" for i in range(gov.LABEL_INPUTS)]
    sets = gov.label_sets(entries)
    rows = gov.label_set_rows(["a"], sets)
    assert len(rows) == len(sets)
    stored = rows[0][3]
    assert stored == list(sets[0][1])
    assert all(entry_parts(e) == (e.removesuffix("#7"), 7) for e in stored)
    assert set_admitted(stored, AdmitContext(allowed=frozenset(entries)))
    bare = frozenset(entry_parts(e)[0] for e in entries)
    assert not set_admitted(stored, AdmitContext(allowed=bare))


class _Pg:
    """A Postgres connection that records its statements and answers `value`."""

    def __init__(self, value: Any = 0) -> None:
        self.value = value
        self.sent: list[tuple[str, Any]] = []
        self.transactions = 0

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        return self.value

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.sent.append((sql, args))
        return [1]

    def transaction(self) -> contextlib.nullcontext[None]:
        self.transactions += 1
        return contextlib.nullcontext()


class _Ch:
    """A ClickHouse client that records its inserts and queries and answers `rows`."""

    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.rows = rows or [(1,)]
        self.inserted: list[tuple[str, list[Any], dict[str, Any]]] = []
        self.queried: list[tuple[str, dict[str, Any]]] = []

    def insert(self, table: str, rows: list[Any], **kw: Any) -> None:
        self.inserted.append((table, rows, kw))

    def query(self, sql: str, **kw: Any) -> Any:
        self.queried.append((sql, kw))
        return type("Result", (), {"result_rows": self.rows})()


class _Chunks(_Ch):
    """A ClickHouse client over chunk counts by namespace that answers with the namespaces
    `naming.not_reserved_sql` keeps, as ClickHouse's `match` reads its pattern."""

    def __init__(self, held: dict[str, int]) -> None:
        super().__init__()
        self.held = held

    def query(self, sql: str, **kw: Any) -> Any:
        self.queried.append((sql, kw))
        assert naming.not_reserved_sql() in sql
        pattern = naming.RESERVED_NAME_PATTERN
        kept = {ns: n for ns, n in self.held.items() if not re.search(pattern, ns)}
        rows = [(len(kept),)] if "uniqExact" in sql else list(kept.items())
        return type("Result", (), {"result_rows": rows})()


def test_no_reserved_name_is_a_labelled_target_or_counts_as_a_class_namespace() -> None:
    mirror = naming.new_mirror_name()  # as the load mix's mirror is named
    held = {"a": 10, "b": 4, mirror: 30, "a~derived": 3, naming.ORG_LAYER_NAME: 1}
    size = type("Size", (), {"namespaces": 3})()
    run = type("Run", (), {"env": {}, "ch": _Chunks(held), "size": size, "result": {}, "out": ""})()
    assert gov.targets_of(run) == {"a": 10, "b": 4}  # type: ignore[arg-type]
    plan = {"rates": {"audit": 1.0, "receipts": 1.0}}
    g = gov.Gov(gov.Leg("governance", run), None, plan, Path("."), "clickhouse")  # type: ignore[arg-type]
    assert gov.gov_withheld(g) == "the bench org holds 2 namespaces, under the class's 3"


def _on_pg(monkeypatch: pytest.MonkeyPatch, pg: _Pg) -> None:
    monkeypatch.setattr(gov, "_pg_run", lambda _env, fn: asyncio.run(fn(pg)))


def test_the_label_sets_go_where_the_memory_authority_reads_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sets = [(2**63 + 5, ("lab-in-0#0", "lab-in-1#0")), (7, ("lab-in-0#0", "lab-in-2#0"))]
    pg, ch = _Pg(True), _Ch()
    _on_pg(monkeypatch, pg)
    run = type("Run", (), {"env": {}, "ch": ch})()
    gov.write_label_sets(run, "postgres", ["a"], sets)  # type: ignore[arg-type]
    assert ch.inserted == [] and pg.transactions == 1
    assert {sql for sql, _args in pg.sent} == {label_sets_pg._SET}
    rows = [args for _sql, args in pg.sent]
    assert [r[2] for r in rows] == [-(2**63) + 5, 7]
    assert set_ids.u64(rows[0][2]) == 2**63 + 5
    entries = ["lab-in-0#0", "lab-in-1#0"]
    # A set that carries no item set: item set id 0 and item count 0.
    assert rows[0] == (gov.ds.ORG, "a~derived", -(2**63) + 5, entries, "bench", 0, 0)
    assert gov.has_label_sets(run, "postgres")  # type: ignore[arg-type]
    assert "to_regclass('loom.label_sets')" in pg.sent[-1][0]
    gov.write_label_sets(run, "clickhouse", ["a"], sets)  # type: ignore[arg-type]
    table, written, kw = ch.inserted[0]
    assert table == "label_sets" and kw["database"] == gov.DATABASE
    assert [r[2] for r in written] == [2**63 + 5, 7]
    assert gov.has_label_sets(run, "clickhouse")  # type: ignore[arg-type]
    assert "system.tables" in ch.queried[-1][0]


def test_shadow_memories_are_counted_where_live_memory_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg, ch = _Pg(12), _Ch([(34,)])
    _on_pg(monkeypatch, pg)
    run = type("Run", (), {"env": {}, "ch": ch, "result": {}, "out": ""})()
    leg = gov.Leg("governance", run)  # type: ignore[arg-type]
    shadows = ["a~derived", "b~derived"]
    assert gov.shadow_memories(gov.Gov(leg, None, {}, Path("."), "postgres"), shadows) == 12  # type: ignore[arg-type]
    assert "FROM loom.memory_current" in pg.sent[0][0]
    assert "namespace = ANY($2::text[])" in pg.sent[0][0]
    assert pg.sent[0][1] == (gov.ds.ORG, shadows)
    assert gov.shadow_memories(gov.Gov(leg, None, {}, Path("."), "clickhouse"), shadows) == 34  # type: ignore[arg-type]
    sql, kw = ch.queried[0]
    assert "FROM loom.memory FINAL" in sql and "namespace IN {shadows:Array(String)}" in sql
    assert kw["parameters"]["shadows"] == shadows


def test_the_storage_authority_is_read_from_health(monkeypatch: pytest.MonkeyPatch) -> None:
    said: dict[str, Any] = {"storage_authority": "postgres"}
    answer = type("R", (), {"json": lambda self: said})()
    monkeypatch.setattr(gov.httpx, "get", lambda url, **kw: answer)
    assert gov.storage_authority("https://loom.example.com") == "postgres"
    said["storage_authority"] = None
    with pytest.raises(gov.Halt, match="no memory authority"):
        gov.storage_authority("https://loom.example.com")


def _status(**over: Any) -> dict[str, Any]:
    """A `knowledge.vector_search_status` answer whose documents whole-namespace scope
    serves `hnsw` ready on its own override, with `over` changed."""
    scope = ScopeStatus(
        scope="", configured="hnsw", serving="hnsw", phase="ready", source="override"
    )
    documents = ClassStatus(
        vector_class="documents",
        default="codes_first",
        embedding_model="acme-embed",
        embedding_dim=8,
        scopes=[scope.model_copy(update=over)],
    )
    return VectorSearchStatusOutput(classes=[documents]).model_dump(mode="json")


def test_each_revoke_target_gets_back_the_method_it_had() -> None:
    assert gov.method_to_restore(dsc.scope_status(_status())) == "hnsw"
    followed = _status(source="default", configured="codes_first")
    assert gov.method_to_restore(dsc.scope_status(followed)) == "default"
    assert gov.method_to_restore({}) == "default"
    answers = {"a": _status(), "b": followed}

    class Api(_FakeApi):
        def ok(self, op: str, body: dict[str, Any], rid: str = "") -> dict[str, Any]:
            self.sent.append((op, _served(op, body)))
            return answers[body["namespace"]]

    api = Api()
    with pytest.raises(RuntimeError), gov.methods_kept(api, ["a", "b"]):  # type: ignore[arg-type]
        raise RuntimeError("the revoke part failed")
    put_back = [(b["namespace"], b["method"]) for op, b in api.sent if op.endswith("_set")]
    assert put_back == [("a", "hnsw"), ("b", "default")]


def test_shadow_rows_make_the_share_of_target_and_shadow() -> None:
    assert gov.shadow_rows(9_000, 0.1) == 1_000
    assert gov.shadow_rows(9_000, 0.5) == 9_000


def test_the_shadow_copy_inserts_copy_rows_chunks_and_documents_and_changes_no_row() -> None:
    statements = [*gov.SHADOW_BATCH_SQL, gov.SHADOW_DOCUMENTS_SQL]
    assert [sql.split(" (", 1)[0].split(" SELECT", 1)[0] for sql in statements] == [
        "INSERT INTO loom.chunk_ivf",
        "INSERT INTO loom.chunks",
        "INSERT INTO loom.documents",
    ]
    for sql in statements:
        assert "{shadow:String}" in sql and "{removed:Array(String)}" in sql
        assert "ALTER" not in sql and "DELETE" not in sql
    # A target's chunk holds no vector of its own: the copied chunk and its copy row take
    # the vector of the target's copy row, a whole one of the chunk's width.
    for sql in gov.SHADOW_BATCH_SQL:
        assert "FROM loom.chunk_ivf AS c INNER JOIN" in sql
        assert "length(c.embedding) = k.embedding_dim" in sql
    assert "c.embedding AS embedding" in gov.SHADOW_CHUNKS_SQL
    assert "k.* REPLACE ({shadow:String} AS namespace" in gov.SHADOW_CHUNKS_SQL
    # A copy row is in its label set, in the fresh tier, as a write stores a shadow's.
    columns = gov.SHADOW_COPY_ROWS_SQL.split("(", 1)[1].split(")", 1)[0].split(", ")
    picked = gov.SHADOW_COPY_ROWS_SQL.split(" SELECT ", 1)[1].split(" FROM loom.chunk_ivf")[0]
    values = re.split(r", (?![^\[(]*[\])])", picked)
    assert len(values) == len(columns) and "cid" not in columns and "band" not in columns
    by = dict(zip(columns, values, strict=True))
    assert by["set_id"] == by["label_set_id"] == gov._label_sql("k.source_uri")
    assert by["embedding"] == "c.embedding"
    # Every statement takes one set per target address, so a document's chunks, their
    # copy rows and its row share it whichever batch copies them.
    assert gov._label_sql("d.source_uri") in gov.SHADOW_DOCUMENTS_SQL
    assert gov._label_sql("k.source_uri") + " AS label_set_id" in gov.SHADOW_CHUNKS_SQL
    # The documents copy takes the target's live row of each copied address with none.
    assert "FROM loom.documents FINAL" in gov.SHADOW_DOCUMENTS_SQL
    assert "generateUUIDv4() AS doc_id" in gov.SHADOW_DOCUMENTS_SQL
    assert "NOT IN (SELECT source_uri FROM loom.documents" in gov.SHADOW_DOCUMENTS_SQL


def _pairs(inside: list[float], outside: list[float]) -> arms.Paired:
    ok = httpx.Response(200)
    return arms.Paired.of(
        [
            (i, arms.Sent(a, ok), arms.Sent(b, ok))
            for i, (a, b) in enumerate(zip(inside, outside, strict=True))
        ]
    )


def test_the_run_read_cost_misses_past_its_added_p95() -> None:
    cheap = _pairs([100.0 + i % 10 for i in range(500)], [95.0] * 500)
    # The labelled leg's figures on these samples: p95 inside 109, outside 95.
    assert (cheap.p95_a_ms, cheap.p95_b_ms, cheap.delta_ms) == (109.0, 95.0, 14.0)
    assert arms.run_read_miss(cheap) == ""
    dear = _pairs([150.0] * 500, [100.0] * 500)
    assert "adds 50.0 ms" in arms.run_read_miss(dear)
    assert arms.run_read_miss(arms.Paired.of([])) == "the paired reads answered nothing"


async def test_the_paired_reads_run_through_the_shared_paired_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict[str, str]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((json.loads(request.content)["query"], dict(request.headers)))
        return httpx.Response(200, json={})

    async def paired(send_a: Any, send_b: Any, *, pairs: int, rate: float) -> arms.Paired:
        assert (pairs, rate) == (gov.PAIRED_CALLS, 1.0)
        await send_a(3)
        await send_b(3)
        return arms.Paired.of([])

    real = httpx.AsyncClient
    monkeypatch.setattr(
        gov.httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(handle))
    )
    monkeypatch.setattr(gov, "paired_delta", paired)
    load = dsc.dsl.LoadRun(
        dsc.ds.Run("http://x", {}, None, dsc.ds.SIZES["fifth"], 1.0, random.Random(0), {}),
        {"bot": {"Authorization": "Bearer bot"}},
        [],
    )
    monkeypatch.setattr(gov, "need_load", lambda _run: load)
    run = SimpleNamespace(base_url="http://x")
    await gov.paired_reads(run, "run-1", "p", "writer")  # type: ignore[arg-type]
    (q_in, inside), (q_out, outside) = sent
    # A pair sends one query inside the run as the writer and outside it as the bot.
    assert q_in == q_out
    assert inside[gov.RUN_HEADER.lower()] == "run-1"
    assert inside["authorization"] == "Bearer writer"
    assert gov.RUN_HEADER.lower() not in outside and outside["authorization"] == "Bearer bot"


def test_the_status_must_list_the_derived_scope_with_its_rows() -> None:
    # An admin's status counts the shadow's rows, and reads no parts or loaded bytes of it.
    shadow = {"scope": "derived", "configured": "codes_first", "serving": "codes_first"}
    derived = _status(**shadow, rows=1_000)
    scope = derived["classes"][0]["scopes"][0]
    assert scope["parts"] is None and scope["memory_bytes"] is None
    assert gov.derived_scope(derived) == scope
    assert gov.derived_scope(_status(**shadow)) is None  # a viewer's, its rows unread
    assert gov.derived_scope(_status(rows=9_000)) is None
    entries = [{"namespace": "a", "scope": "derived"}, {"namespace": "b", "scope": ""}]
    assert gov.report_lists(entries, ["a", "b"]) == ["b"]


def test_a_shadow_is_due_in_the_report_by_the_threshold_of_the_scan_it_serves() -> None:
    thresholds = {"codes": 2_000_000.0, "exact": 200_000.0}
    coded = {"rows": 220_000, "serving": "codes_first"}
    assert gov.report_due(coded, thresholds, 0.11)
    assert not gov.report_due({**coded, "rows": 219_999}, thresholds, 0.11)
    assert gov.report_due({"rows": 22_000, "serving": "exact"}, thresholds, 0.11)


def test_the_lowest_shares_are_ones_the_settings_take_at_every_step() -> None:
    clear, report = gov.lowest_shares()
    for name, value in ((gov.CLEAR_SHARE_SETTING, clear), (gov.REPORT_SHARE_SETTING, report)):
        low, high = dsc.bounds_of(name)
        assert low <= value <= high
    start = Settings(_env_file=None)  # type: ignore[call-arg]
    was = (start.vector_method_clear_share, start.vector_method_report_share)
    # Set clear then report, and put back report then clear: each step validates.
    for c, r in ((clear, was[1]), (clear, report), (clear, was[1]), was):
        Settings(  # type: ignore[call-arg]
            _env_file=None, vector_method_clear_share=c, vector_method_report_share=r
        )
    with pytest.raises(ValueError):
        Settings(_env_file=None, vector_method_report_share=0.01)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        Settings(_env_file=None, vector_method_report_share=report)  # type: ignore[call-arg]


def test_the_report_is_read_after_a_watch_pass_that_began_with_the_change() -> None:
    assert not gov.judged_again(["t0", "t0", "t1"])
    assert gov.judged_again(["t0", "t1", "t1", "t2"])
    # No pass before the change: the first to end may have begun before it.
    assert not gov.judged_again([None, "t1"])
    assert gov.judged_again([None, "t1", "t2"])


class _ReportApi:
    """The vector report, its `last_pass_at` read in turn from `passes`, listing
    `listed` derived scopes."""

    def __init__(self, passes: list[str | None], listed: list[str]) -> None:
        self.passes, self.listed, self.read = iter(passes), listed, 0

    def ok(self, op: str, body: dict[str, Any], rid: str = "") -> dict[str, Any]:
        assert op == "knowledge.vector_search_report" and _served(op, body, whole=False)
        self.read += 1
        entries = [{"namespace": ns, "scope": "derived"} for ns in self.listed]
        return {"entries": entries, "last_pass_at": next(self.passes, "t9")}


class _SettingsRun:
    """A class run whose settings ops answer 200 and are kept in `sent`."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.settings = {
            gov.CLEAR_SHARE_SETTING: {"value": 0.5, "source": "default"},
            gov.REPORT_SHARE_SETTING: {"value": 0.8, "source": "default"},
            "vector_method_threshold_documents": {"value": 2_000_000, "source": "default"},
            "vector_method_threshold_exact_documents": {"value": 200_000, "source": "default"},
            "runtime_overrides_refresh_seconds": {"value": 0, "source": "default"},
        }
        self.unrestored: dict[str, Any] = {}
        self.result: dict[str, Any] = {}
        self.out = ""

    def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {}})
        self.sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    def http(self) -> httpx.Client:
        return httpx.Client(base_url="http://bench", transport=httpx.MockTransport(self.route))

    def setting(self, name: str) -> Any:
        return self.settings[name]["value"]

    def keep(self, *_a: Any) -> None:
        pass


def test_the_report_lists_every_due_shadow_once_the_shares_are_lowered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(gov.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    run = _SettingsRun()
    leg = gov.Leg("labelled", run)  # type: ignore[arg-type]
    scopes = {
        "a": {"rows": 300_000, "serving": "codes_first"},
        "b": {"rows": 1_000, "serving": "codes_first"},
        "c": {"rows": 30_000, "serving": "exact"},
    }
    api = _ReportApi(["t0", "t0", "t1", "t2"], ["a"])
    got = gov.report_check(leg, "labelled-10", api, scopes)  # type: ignore[arg-type]
    clear, report = gov.lowest_shares()
    assert got == {"report_share": report, "report_due": 2, "report_unlisted": 1}
    assert leg.misses == ["labelled-10: the vector report lists no derived scope for 1 targets"]
    # The clear share goes down first and back last; the report waited for the watch.
    assert [(b["name"], b.get("value", "cleared")) for b in run.sent] == [
        (gov.CLEAR_SHARE_SETTING, clear),
        (gov.REPORT_SHARE_SETTING, report),
        (gov.REPORT_SHARE_SETTING, "cleared"),
        (gov.CLEAR_SHARE_SETTING, "cleared"),
    ]
    assert clock.sleeps.count(gov.STATUS_POLL_S) == 3


def test_a_watch_that_judges_nothing_again_misses_and_puts_the_shares_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(gov.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    run = _SettingsRun()
    leg = gov.Leg("labelled", run)  # type: ignore[arg-type]
    api = _ReportApi(["t0"] * 100, [])
    scopes = {"a": {"rows": 300_000, "serving": "codes_first"}}
    got = gov.report_check(leg, "labelled-10", api, scopes)  # type: ignore[arg-type]
    assert got["report_unlisted"] is None
    assert leg.misses[0].startswith("labelled-10: the threshold watch judged no scope again")
    assert len(run.sent) == 4


def test_a_sample_no_shadow_of_which_is_due_proves_nothing() -> None:
    run = _SettingsRun()
    leg = gov.Leg("labelled", run)  # type: ignore[arg-type]
    scopes = {"b": {"rows": 1_000, "serving": "codes_first"}}
    got = gov.report_check(leg, "labelled-10", _ReportApi([], []), scopes)  # type: ignore[arg-type]
    assert got["report_due"] == 0 and run.sent == [] and leg.misses == []
    assert leg.parts_withheld == [
        f"labelled-10: no sampled shadow reaches the report share {gov.lowest_shares()[1]}"
    ]


def test_the_condition_count_keeps_to_the_given_request_ids() -> None:
    rows = [
        ("class-labelled-r-holder-1:0:ab", "SELECT … WHERE hasAny(reach_removed, [])"),
        ("class-labelled-r-holder-10:0:cd", "SELECT … WHERE hasAny(reach_removed, [])"),
        ("class-labelled-r-holder-1:1:ef", "SELECT … WHERE label_set_id IN (1)"),
        ("other-holder-1:0:gh", "SELECT … reach_removed"),
    ]
    assert gov.condition_count(rows, ["class-labelled-r-holder-1"]) == 1
    assert gov.condition_count(rows, ["class-labelled-r-holder-2"]) == 0
    for cluster in ("loom", ""):
        sql = gov.holder_statements_sql(cluster)
        assert "startsWith(query_id, concat(r, ':'))" in sql
        assert "reach_removed" in sql and "label_set_id" in sql
    assert "clusterAllReplicas({c:String}, system.query_log)" in gov.holder_statements_sql("loom")
    assert "FROM system.query_log" in gov.holder_statements_sql("")


def test_the_query_log_cluster_is_found_with_the_servers_own_statement() -> None:
    ch = _Ch([(True, 3)])
    run = type("Run", (), {"env": {"LOOM_CH_CLUSTER": "acme"}, "ch": ch})()
    assert gov.log_cluster(run) == gov.DATABASE  # type: ignore[arg-type]
    sql, kw = ch.queried[0]
    assert sql == replicas.CLUSTER_SQL
    assert kw["parameters"] == {"db": gov.DATABASE, "c": "acme"}
    ch.rows = [(False, 3)]
    assert gov.log_cluster(run) == "acme"  # type: ignore[arg-type]
    ch.rows = [(False, 1)]
    assert gov.log_cluster(run) == ""  # type: ignore[arg-type]


def test_filtered_statements_must_follow_the_holders_searches() -> None:
    holder = {"class-labelled-r-holder-0": "a", "class-labelled-r-holder-1": "b"}
    rows = [
        ("class-labelled-r-holder-0:0:x", "… label_set_id IN …"),
        ("class-labelled-r-holder-1:0:y", "… no predicate …"),
    ]
    counted = gov.filtered_counts(rows, holder)
    assert counted == {"a": 1}
    assert gov.filtered_misses({"a": 1, "b": 1}, counted) == [
        "b: 0 filtered statements for 1 searches"
    ]


def test_a_revoke_that_moves_a_row_or_fails_a_write_misses() -> None:
    stream = gov.RevokeStream(writes=10, writes_failed=1, public_ms=[100.0] * 10)
    misses = gov.revoke_misses(stream, 2, (5, 1), (5, 2))
    assert "2 of the holder's statements carry a removal condition" in misses
    assert "the shadows' rows changed under the revoke" in misses
    assert "1 of 10 writes failed" in misses
    assert gov.revoke_misses(gov.RevokeStream(public_ms=[100.0]), 0, (5, 1), (5, 1)) == []


REMOVAL = "col-lab-rev#2:everyone"


def test_the_sample_writes_must_carry_the_revoked_inputs_entry_in_every_shadow() -> None:
    rows = [("t1~derived", 7, [REMOVAL], 1), ("t2~derived", 7, [REMOVAL], 1)]
    assert gov.sample_label(rows, ["t1", "t2"], REMOVAL) == (7, [REMOVAL])
    with pytest.raises(gov.Halt, match="no sample write reached the shadow of 1 targets"):
        gov.sample_label(rows[:1], ["t1", "t2"], REMOVAL)
    with pytest.raises(gov.Halt, match="under 2 labels"):
        gov.sample_label([*rows[:1], ("t2~derived", 8, [REMOVAL], 1)], ["t1", "t2"], REMOVAL)
    # Read before the grant to everyone held: the input stays an entry, with no removal.
    with pytest.raises(gov.Halt, match=f"carry no {REMOVAL} entry"):
        gov.sample_label([("t1~derived", 9, [], 1)], ["t1"], REMOVAL)


class _SampleApi(_FakeApi):
    """A bot whose searches serve one hit of `served` namespaces."""

    served: frozenset[str] = frozenset({gov.LAB_REVOKE, gov.LAB_KEPT})

    def ok(self, op: str, body: dict[str, Any], rid: str = "") -> dict[str, Any]:
        self.sent.append((op, _served(op, body)))
        if op != "knowledge.search" or body["namespace"] not in self.served:
            return {}
        return {"results": [{"source_uri": gov.LAB_READ_URI, "chunk_idx": 0, "distance": 0.1}]}


class _LabelCh(_Ch):
    """A ClickHouse client that answers the incarnation read apart from the label read."""

    def query(self, sql: str, **kw: Any) -> Any:
        if "namespace_incarnations" in sql:
            self.queried.append((sql, kw))
            return type("Result", (), {"result_rows": [(gov.LAB_REVOKE, 2)]})()
        return super().query(sql, **kw)


def test_the_sample_writer_reads_both_inputs_then_writes_to_each_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apis: list[_FakeApi] = []
    monkeypatch.setattr(gov, "Api", lambda *_a: apis.append(_SampleApi()) or apis[-1])
    ch = _LabelCh([("t1~derived", 7, [REMOVAL], 1), ("t2~derived", 7, [REMOVAL], 1)])
    run = type("Run", (), {"base_url": "https://loom.example.com", "ch": ch})()
    got = gov.sample_writes(run, "tok", ["t1", "t2"], "labelled-revoke-hnsw")  # type: ignore[arg-type]
    assert got == (7, [REMOVAL])
    sent = apis[0].sent
    reads = [b for op, b in sent if op == "knowledge.search"]
    assert [b["namespace"] for b in reads] == [gov.LAB_REVOKE, gov.LAB_KEPT]
    assert {b["namespace_scope"] for b in reads} == {"this"}  # what it reads is one namespace
    assert [b["namespace"] for op, b in sent if op == "knowledge.bulk_add"] == ["t1", "t2"]
    _sql, kw = ch.queried[0]
    assert kw["parameters"]["shadows"] == ["t1~derived", "t2~derived"]


def test_a_sample_read_that_serves_nothing_labels_no_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Unread(_SampleApi):
        served = frozenset({gov.LAB_KEPT})

    monkeypatch.setattr(gov, "Api", Unread)
    run = type("Run", (), {"base_url": "https://loom.example.com", "ch": _LabelCh()})()
    with pytest.raises(gov.Halt, match=f"the read of {gov.LAB_REVOKE} served nothing"):
        gov.sample_writes(run, "tok", ["t1"], "labelled-revoke-hnsw")  # type: ignore[arg-type]


def test_the_sample_writes_must_leave_an_outsiders_reach_with_the_revoke() -> None:
    assert gov.reach_misses(True, False) == []
    assert gov.reach_misses(False, False) == [
        "a reader without the revoked input was not served the sample writes"
    ]
    assert gov.reach_misses(True, True) == [
        "the sample writes still reach a reader without the revoked input"
    ]


class _CopyCh(_Ch):
    """A ClickHouse client that keeps the rows each shadow copy inserted, by shadow and
    source-uri prefix, and answers the held copy from them; other queries answer `rows`.
    Each chunk batch is kept in `commands`, each statement in `statements`. The next copy
    into a shadow of `skip` inserts nothing, as a build that deduplicates a block it
    already has would."""

    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        super().__init__(rows)
        self.copies: dict[tuple[str, str], int] = {}
        self.commands: list[dict[str, Any]] = []
        self.statements: list[str] = []
        self.skip: set[str] = set()

    def command(
        self, sql: str, *, parameters: dict[str, Any], settings: dict[str, Any], **_kw: Any
    ) -> None:
        assert sql in (*gov.SHADOW_BATCH_SQL, gov.SHADOW_DOCUMENTS_SQL)
        assert settings["insert_deduplicate"] == 0
        self.statements.append(sql)
        if sql != gov.SHADOW_CHUNKS_SQL:
            return
        self.commands.append(parameters)
        if parameters["shadow"] in self.skip:
            self.skip.discard(parameters["shadow"])
            return
        key = (parameters["shadow"], parameters["prefix"])
        self.copies[key] = self.copies.get(key, 0) + parameters["rows"]

    def query(self, sql: str, **kw: Any) -> Any:
        if "startsWith(source_uri, {prefix:String})" not in sql:
            return super().query(sql, **kw)
        self.queried.append((sql, kw))
        prefix, shadows = kw["parameters"]["prefix"], kw["parameters"]["shadows"]
        rows = [(sh, n) for (sh, p), n in self.copies.items() if p == prefix and sh in shadows]
        return type("Result", (), {"result_rows": rows})()


def test_a_shadow_copy_is_topped_up_from_where_it_ends_and_never_past_its_target() -> None:
    ch = _CopyCh()
    run = type("Run", (), {"ch": ch})()
    targets, want = {"t1": 100, "t2": 4}, {"t1": 10, "t2": 10}
    held = gov.seed_shadows(run, targets, want, [7], step="s", prefix="p/")  # type: ignore[arg-type]
    assert held == {"t1": 10, "t2": 4}
    assert [(c["shadow"], c["rows"], c["offset"]) for c in ch.commands] == [
        ("t1~derived", 10, 0),
        ("t2~derived", 4, 0),
    ]
    # The same want again finds the copy whole and sends no insert.
    assert gov.seed_shadows(run, targets, want, [7], step="s", prefix="p/") == held  # type: ignore[arg-type]
    assert len(ch.commands) == 2
    gov.seed_shadows(run, targets, {"t1": 15}, [7], step="s", prefix="p/")  # type: ignore[arg-type]
    assert [(c["shadow"], c["rows"], c["offset"]) for c in ch.commands[2:]] == [
        ("t1~derived", 5, 10)
    ]
    # Rows under another prefix are another copy.
    assert gov.seed_shadows(run, {"t1": 100}, {"t1": 3}, [7], step="s", prefix="q/") == {"t1": 3}  # type: ignore[arg-type]
    assert ch.commands[-1]["offset"] == 0
    # Each target's copy rows go before its chunks, and its documents after its last batch.
    batch, documents = list(gov.SHADOW_BATCH_SQL), [gov.SHADOW_DOCUMENTS_SQL]
    assert ch.statements == (batch + documents) * 4


def test_a_large_shadow_copy_goes_a_batch_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gov, "INSERT_BATCH", 4)
    ch = _CopyCh()
    held = gov.seed_shadows(type("Run", (), {"ch": ch})(), {"t1": 20}, {"t1": 10}, [7], step="s")
    assert held == {"t1": 10}
    assert [(c["rows"], c["offset"]) for c in ch.commands] == [(4, 0), (4, 4), (2, 8)]
    assert ch.statements.count(gov.SHADOW_DOCUMENTS_SQL) == 1
    assert ch.statements[-1] == gov.SHADOW_DOCUMENTS_SQL


def test_a_shadow_holding_other_than_a_phase_copies_withholds_the_phase_naming_its_share() -> None:
    ch = _CopyCh()
    ch.copies[("t1~derived", gov.LAB_PREFIX)] = 900  # a 50% copy an earlier run left
    run = type("Run", (), {"ch": ch})()
    targets = {"t1": 900, "t2": 900}
    want = {ns: gov.shadow_rows(rows, 0.1) for ns, rows in targets.items()}
    held = gov.seed_shadows(run, targets, want, [7], step="labelled-10")  # type: ignore[arg-type]
    # The copy past its want is neither topped up nor cut: only t2 is written.
    assert held == {"t1": 900, "t2": 100}
    assert [(c["shadow"], c["rows"]) for c in ch.commands] == [("t2~derived", 100)]
    assert gov.share_of(held, targets) == 0.357
    assert gov.share_withheld(held, want, targets, 0.1) == (
        "shadows holding other than the rows a 10% share copies: 1, making a 0.357 share"
    )
    # A copy that inserted nothing is read back short, not taken as written.
    short = _CopyCh()
    short.skip.add("t2~derived")
    held = gov.seed_shadows(type("Run", (), {"ch": short})(), targets, want, [7], step="s")  # type: ignore[arg-type]
    assert held == {"t1": 100}
    assert gov.share_withheld(held, want, targets, 0.1) == (
        "shadows holding other than the rows a 10% share copies: 1, making a 0.053 share"
    )
    # At its own want a shadow withholds nothing, however rounding moves the share.
    assert gov.share_withheld({"t1": 100, "t2": 100}, want, targets, 0.1) == ""
    assert gov.share_withheld({}, {"t1": 0}, {"t1": 4}, 0.1) == ""


class _ClearCh(_Ch):
    """A ClickHouse client whose shadows hold `copied` rows of the leg's copies in each
    table it names beside the server's rows in the versions `kept`, recording each
    statement it is sent in order."""

    def __init__(self, copied: dict[str, int], kept: list[int]) -> None:
        super().__init__()
        self.copied, self.kept = copied, kept
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def query(self, sql: str, *, parameters: dict[str, Any], settings: dict[str, Any]) -> Any:
        self.sent.append((sql, parameters, settings))
        if "groupUniqArray" in sql:
            return type("Result", (), {"result_rows": [(self.kept,)]})()
        table = sql.split("FROM loom.", 1)[1].split(" ", 1)[0]
        return type("Result", (), {"result_rows": [(self.copied.get(table, 0),)]})()

    def command(self, sql: str, *, parameters: dict[str, Any], settings: dict[str, Any]) -> None:
        self.sent.append((sql, parameters, settings))


@pytest.mark.parametrize("kept", [[3, 1], []])
def test_an_earlier_runs_copies_are_deleted_then_every_other_posting_of_the_shadows_at_once(
    kept: list[int],
) -> None:
    ch = _ClearCh({"chunks": 10, "chunk_ivf": 10, "documents": 2}, kept)
    run = type("Run", (), {"ch": ch})()
    assert gov.clear_copies(run, ["t1", "t2"]) == 10  # type: ignore[arg-type]
    counts, deletes, (read, _p, _r), postings = ch.sent[:3], ch.sent[3:6], ch.sent[6], ch.sent[7]
    assert [sql for sql, _p, _s in counts] == [
        f"SELECT count() FROM loom.{t} WHERE {gov.COPIED_SQL}" for t in gov.COPY_TABLES
    ]
    params = counts[0][1]
    assert params["shadows"] == ["t1~derived", "t2~derived"]
    assert (params["phases"], params["revokes"]) == (gov.LAB_PREFIX, gov.LAB_REVOKE_PREFIX)
    # The copies go first, the chunks before their copy rows and documents; then the
    # versions left in the shadows, the server's own writes, are read, and one delete
    # takes every posting of the shadows but theirs.
    assert gov.COPY_TABLES == ("chunks", "chunk_ivf", "documents")
    assert [sql for sql, _p, _s in deletes] == [
        f"DELETE FROM loom.{t} WHERE {gov.COPIED_SQL}" for t in gov.COPY_TABLES
    ]
    assert read == (
        f"SELECT groupUniqArray({VERSION_ID_SQL}) FROM loom.chunks "
        "WHERE org = {org:String} AND namespace IN {shadows:Array(String)}"
    )
    assert postings[0].startswith("DELETE FROM loom.chunk_terms WHERE")
    assert "version_id NOT IN {kept:Array(UInt64)}" in postings[0]
    assert postings[1]["kept"] == sorted(kept)
    for sql, p, _settings in ch.sent:
        assert "{shadows:Array(String)}" in sql and p["shadows"] == params["shadows"]
    for _sql, _p, settings in (*deletes, postings):
        assert settings["lightweight_deletes_sync"] == 2
    # Only the leg's own copies match: the server's rows in a shadow sit under no prefix.
    assert "startsWith(source_uri, {phases:String})" in gov.COPIED_SQL
    assert "startsWith(source_uri, {revokes:String})" in gov.COPIED_SQL


def test_no_copy_of_an_earlier_run_sends_no_delete() -> None:
    nothing = _ClearCh({}, [])
    assert gov.clear_copies(type("Run", (), {"ch": nothing})(), ["t1"]) == 0  # type: ignore[arg-type]
    assert [sql.split(" ")[0] for sql, _p, _s in nothing.sent] == ["SELECT"] * 3


def test_copy_rows_an_interrupted_copy_left_without_chunks_are_deleted_alone() -> None:
    stray = _ClearCh({"chunk_ivf": 4}, [])
    assert gov.clear_copies(type("Run", (), {"ch": stray})(), ["t1"]) == 0
    assert [sql for sql, _p, _s in stray.sent[3:]] == [
        f"DELETE FROM loom.chunk_ivf WHERE {gov.COPIED_SQL}"
    ]


@pytest.mark.parametrize("short", [False, True])
def test_the_phases_run_on_the_copies_this_run_makes_and_withhold_on_one_read_back_short(
    monkeypatch: pytest.MonkeyPatch, short: bool
) -> None:
    targets = {"t1": 900, "t2": 900}
    ch = _CopyCh()
    ch.copies[("t1~derived", gov.LAB_PREFIX)] = 900  # the 50% copy of an earlier run
    if short:
        ch.skip.add("t2~derived")  # the 10% copy into t2 inserts nothing
    phases: list[tuple[str, dict[str, int]]] = []

    def clear(_run: Any, names: Any) -> int:
        assert set(names) == set(targets)
        ch.copies.clear()
        return 900

    monkeypatch.setattr(gov, "need_load", lambda _run: None)
    monkeypatch.setattr(gov, "admin_api", lambda _run: _FakeApi())
    monkeypatch.setattr(gov, "need_ops", lambda *_a: None)
    monkeypatch.setattr(gov, "storage_authority", lambda _url: "clickhouse")
    monkeypatch.setattr(gov, "targets_of", lambda _run: targets)
    monkeypatch.setattr(gov, "labelled_withheld", lambda *_a: "")
    monkeypatch.setattr(gov, "ensure_inputs", lambda *_a: [f"lab-in-{i}#0" for i in range(8)])
    monkeypatch.setattr(gov, "write_label_sets", lambda *_a: None)
    monkeypatch.setattr(gov, "clear_copies", clear)
    monkeypatch.setattr(
        gov, "labelled_phase", lambda _leg, _t, share, _s, held: phases.append((share, held))
    )
    monkeypatch.setattr(gov, "methods_kept", lambda *_a: contextlib.nullcontext())
    monkeypatch.setattr(gov, "revoke_part", lambda *_a: None)
    run = type("Run", (), {"ch": ch, "base_url": "", "result": {}, "out": ""})()
    leg = gov.Leg("labelled", run)  # type: ignore[arg-type]
    gov.labelled_steps(leg, run)  # type: ignore[arg-type]
    full = {"t1": 900, "t2": 900}
    if not short:
        # The earlier copy is gone, so the 10% phase reads at its own share.
        assert phases == [("10", {"t1": 100, "t2": 100}), ("50", full)]
        assert leg.parts_withheld == []
        return
    # Judged on the rows read back, the short copy withholds the 10% phase; the 50%
    # phase tops t2 up from where it ends.
    assert phases == [("50", full)]
    assert leg.parts_withheld == [
        "labelled-10: shadows holding other than the rows a 10% share copies: 1, "
        "making a 0.053 share"
    ]
    assert leg.measured["phases"]["10"]["share"] == 0.053
    assert leg.row()["verdict"] == "withheld"


def test_a_revoke_copy_is_kept_under_the_label_and_removal_it_carries() -> None:
    prefix = gov.copy_prefix(7, [REMOVAL])
    assert prefix.startswith(gov.LAB_REVOKE_PREFIX)
    assert gov.copy_prefix(7, [REMOVAL]) == prefix
    # An input erased since its copy was made gives a new removal entry, and a new copy.
    assert gov.copy_prefix(7, ["col-lab-rev#3:everyone"]) != prefix
    assert gov.copy_prefix(8, [REMOVAL]) != prefix


@pytest.mark.parametrize("short", [False, True])
def test_the_revoke_holder_reads_the_sample_label_and_both_revokes_share_one_copy(
    monkeypatch: pytest.MonkeyPatch, short: bool
) -> None:
    minted: dict[str, list[str]] = {}
    served = iter([True, False] * 2)  # each part: before the revoke, then after it

    def mint(_run: Any, subject: str, namespaces: list[str], *_a: Any, **_k: Any) -> str:
        minted[subject] = list(namespaces)
        return subject

    fed: list[bool] = []

    def mix(
        _run: Any, step: str, *_a: Any, targets: bool = True
    ) -> tuple[gov.Window, gov.RevokeStream]:
        fed.append(targets)
        got = gov.RevokeStream(holder={"rid": "t1"}, writes=1)
        got.sent["t1"] = 1
        return gov.Window(step, {}), got

    api = _FakeApi()
    monkeypatch.setattr(gov, "admin_api", lambda _run: api)
    monkeypatch.setattr(gov.dsc, "set_methods", lambda *_a: {})
    monkeypatch.setattr(gov, "new_collection", lambda *_a: ("col-public", "term"))
    monkeypatch.setattr(gov, "grant_public", lambda *_a: {"granted": True})
    monkeypatch.setattr(gov, "mint_token", mint)
    monkeypatch.setattr(gov, "sample_writes", lambda *_a: (7, [REMOVAL]))
    monkeypatch.setattr(gov, "sample_served", lambda *_a: next(served))
    monkeypatch.setattr(gov, "chunk_snapshot", lambda *_a: (5, 1))
    monkeypatch.setattr(gov, "label_readers", lambda _run: {})
    monkeypatch.setattr(gov, "mix_window", mix)
    monkeypatch.setattr(gov, "log_cluster", lambda _run: "")
    monkeypatch.setattr(gov, "flush_logs", lambda *_a, **_k: None)
    size = type("Size", (), {"largest": 50})()
    ch = _CopyCh([("rid:1", "SELECT 1 WHERE label_set_id IN {ls_l0:Array(UInt64)}")])
    if short:
        ch.skip.add("t1~derived")  # the first part's copy inserts nothing
    run = type("Run", (), {"ch": ch, "size": size, "result": {}, "out": ""})()
    leg = gov.Leg("labelled", run)  # type: ignore[arg-type]
    for method in ("hnsw", "codes_first"):
        gov.revoke_part(leg, {"t1": 100}, ["t1"], method)
    assert leg.misses == []
    # Each revoke's mix window joins the mix the knowledge and link targets read.
    assert fed == [True, True]
    for method in ("hnsw", "codes_first"):
        # The holder holds every entry of the sample label beside the revoked input, so
        # it reads the shadows under the label predicate; the outsider lacks that input.
        assert {gov.LAB_KEPT, gov.LAB_REVOKE} <= set(minted[f"bench-holder-{method}"])
        outsider = minted[f"bench-outsider-{method}"]
        assert gov.LAB_KEPT in outsider and gov.LAB_REVOKE not in outsider
    # Every grant the parts write and revoke is one the server takes (everyone holds grants
    # on collections alone), and the holder reads the revoked input by a grant of its own:
    # a token's claim opens no collection.
    grants = [(op, b) for op, b in api.sent if op in ("grants.create", "grants.revoke")]
    for _op, body in grants:
        enforce_principal_target(body["namespace"], body["subject"])
    assert [(op, b["subject"]) for op, b in grants if b["namespace"] == gov.LAB_REVOKE] == [
        ("grants.create", "everyone"),
        ("grants.revoke", "everyone"),
        ("grants.create", "bench-holder-hnsw"),
        ("grants.create", "everyone"),
        ("grants.revoke", "everyone"),
        ("grants.create", "bench-holder-codes_first"),
    ]
    # Each part reports the copy it read back: a short one withholds its part, which
    # still runs, and the next part tops it up.
    held = {"hnsw": {} if short else {"t1": 5}, "codes_first": {"t1": 5}}
    assert {m: leg.measured["revoke"][m]["rows_per_target"] for m in held} == held
    assert leg.parts_withheld == (
        ["labelled-revoke-hnsw: shadows holding other than the rows it copies: 1"] if short else []
    )
    # The first part copies the rows under the sample label and removal; the second part,
    # whose sample writes carry the same, finds that copy whole and inserts nothing.
    assert len(ch.commands) == 1 + short
    copy = ch.commands[-1]
    assert copy["prefix"] == gov.copy_prefix(7, [REMOVAL])
    assert (copy["shadow"], copy["rows"], copy["sets"], copy["removed"]) == (
        "t1~derived",
        5,
        [7],
        [REMOVAL],
    )


def test_the_revoked_input_is_a_collection_everyone_may_hold_a_grant_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakeApi()
    monkeypatch.setattr(gov, "incarnations", lambda _run, names: dict.fromkeys(names, 3))
    entries = gov.ensure_inputs(object(), api)  # type: ignore[arg-type]
    assert entries == [f"lab-in-{i}#3" for i in range(gov.LABEL_INPUTS)]
    registered = [b["namespace"] for op, b in api.sent if op == "namespace.register"]
    assert gov.LAB_REVOKE not in registered and len(registered) == gov.LABEL_INPUTS
    assert [b["namespace"] for op, b in api.sent if op == "collection.create"] == [gov.LAB_REVOKE]
    assert gov.LAB_REVOKE.startswith(COLLECTION_PREFIX)
    enforce_principal_target(gov.LAB_REVOKE, "everyone")
    added = [b["namespace"] for op, b in api.sent if op == "knowledge.add"]
    assert added == [gov.LAB_REVOKE, gov.LAB_KEPT]


def test_the_outsiders_search_counts_only_this_steps_sample_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit = {"chunk_idx": 0, "distance": 0.0}
    answers = iter(
        [
            {"results": [{**hit, "source_uri": "labelled-rev/labelled-revoke-ivf/0"}]},
            {"results": [{**hit, "source_uri": "labelled-rev/other-step/0"}]},
        ]
    )

    class Reader(_FakeApi):
        def ok(self, op: str, body: dict[str, Any], rid: str = "") -> dict[str, Any]:
            assert body["query"] == gov.SAMPLE_TEXT.format(0)
            return next(answers)

    monkeypatch.setattr(gov, "Api", Reader)
    run = type("Run", (), {"base_url": "https://loom.example.com"})()
    step = "labelled-revoke-ivf"
    assert gov.sample_served(run, "tok", "t1", step, "before")  # type: ignore[arg-type]
    assert not gov.sample_served(run, "tok", "t1", step, "after")  # type: ignore[arg-type]


# --- the governance leg -------------------------------------------------------------------


def test_the_receipts_clone_gives_each_row_its_own_request_and_receipt_id() -> None:
    sql = gov.receipts_clone_sql("read_receipts")
    assert sql.startswith("INSERT INTO loom.read_receipts SELECT t.* REPLACE (")
    assert (
        "concat('class-seed-', {seed:String}, '-', toString(rowNumberInAllBlocks())) "
        "AS request_id" in sql
    )
    assert "generateUUIDv4() AS receipt_id" in sql
    # Each template's copies are spread over the span.
    assert "intDiv(n.number * {span_s:UInt64}, {per_template:UInt64})" in sql
    assert "{total:" not in sql
    assert "user_id" not in sql
    assert "{user:String} AS user_id" in gov.receipts_clone_sql("read_receipts", user=True)
    private = gov.receipts_clone_sql("read_receipts_private", namespace=True)
    assert "FROM loom.read_receipts_private WHERE" in private
    assert "{ns:String} AS namespace" in private


def test_the_largest_collections_receipts_are_seeded_over_their_retention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent: list[dict[str, Any]] = []
    ch = type("Ch", (), {"command": lambda _self, _sql, **kw: sent.append(kw["parameters"])})()
    run = type(
        "Run",
        (),
        {
            "ch": ch,
            "size": type("Size", (), {"largest": 100})(),
            "result": {},
            "out": "",
            "scope": lambda _self, _cls, rows: f"docs-{rows}",
            "setting": lambda _self, name: {gov.RECEIPTS_RETENTION_SETTING: 200}[name],
        },
    )()
    g = gov.Gov(gov.Leg("governance", run), None, {}, tmp_path, "clickhouse")  # type: ignore[arg-type]
    exited = subprocess.CompletedProcess([], 1, stdout="", stderr="")
    monkeypatch.setattr(gov.Gov, "cli", lambda _self, *_a, **_k: exited)
    monkeypatch.setattr(gov, "erase_and_check", lambda *_a: {})
    gov.largest_collection(g, 0.5)
    span = 200 * 86_400 - 3_600
    [params] = sent
    assert (params["span_s"], params["per_template"]) == (span, int(0.5 * span) // 1000)
    assert params["ns"] == "docs-100"


def _misses(sections: dict[str, list[dict[str, Any]]], expected: dict[str, int]) -> list[str]:
    return gov.export_misses(gov.tallies(sections), expected)


@pytest.mark.parametrize("section", ["items", "derived_rows", "knowledge"])
def test_an_export_returning_a_row_twice_or_short_misses(section: str) -> None:
    rows = [{"receipt_id": "r1"}, {"receipt_id": "r2"}]
    assert _misses({"read_receipts": rows}, {"read_receipts": 2}) == []
    twice = _misses({"read_receipts": [*rows, {"receipt_id": "r1"}]}, {})
    assert twice == ["read_receipts: 1 rows returned twice"]
    events = [{"request_id": "q1", "ts": 1}, {"request_id": "q1", "ts": 2}]
    assert _misses({"agent_events": events}, {}) == ["agent_events: 1 rows returned twice"]
    same = [{"key": "a"}, {"key": "a"}]
    assert _misses({section: same}, {}) == [f"{section}: 1 rows returned twice"]
    assert _misses({section: [{"key": "a"}]}, {section: 2}) == [f"{section}: 1 rows of 2"]
    assert _misses({}, {section: 1}) == [f"{section}: 0 rows of 1"]


def test_a_section_past_a_block_spills_its_hashes_and_counts_repeats_across_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gov, "TALLY_BLOCK", 3)
    ids = [f"r{i}" for i in range(10)] + ["r1", "r7", "r1"]
    tally = gov.tallies({"read_receipts": [{"receipt_id": r} for r in ids]})["read_receipts"]
    # Only the last part block is held; the rest is in the section's file, 8 bytes a row.
    assert tally._spill is not None and len(tally._block) == 1
    assert tally._spill.seek(0, 2) == 12 * 8
    assert (tally.rows, tally.twice, tally.twice) == (13, 3, 3)
    tally.add("read_receipts", {"receipt_id": "r9"})
    assert tally.twice == 4


def test_the_namespace_export_file_is_read_with_its_counts(tmp_path: Path) -> None:
    path = tmp_path / "export.json"
    path.write_text(
        json.dumps(
            {
                "org": "acme",
                "matched_ids": ["m1"],
                "counts": {"memory": 2, "read_receipts": 1},
                "memory": [{"memory_id": "m1"}, {"memory_id": "m2"}],
                "read_receipts": [{"receipt_id": "r1"}],
                "threads": [],
            }
        )
    )
    sections, counts = gov.read_export_file(path)
    assert counts == {"memory": 2, "read_receipts": 1}
    assert sorted(sections) == ["memory", "read_receipts", "threads"]
    assert gov.export_misses(sections, {**counts, "read_receipts": 2}) == [
        "read_receipts: 1 rows of 2"
    ]


def test_the_export_file_streams_across_blocks_as_the_cli_writes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipts = [{"receipt_id": f"r{i}", "ts": "2026-01-01 00:00:00", "n": 12345} for i in range(50)]
    knowledge = [{"source_uri": f"d{i}", "chunk_idx": 0, "content": "x" * i} for i in range(30)]
    first = {
        "org": "acme",
        "read_receipts": {"rows": receipts[:20]},
        "knowledge": {"rows": knowledge},
    }

    class Pages:
        async def section(self, name: str) -> Any:
            if name == "read_receipts":
                # The last page serves one row of the page before again.
                yield {"read_receipts": {"rows": [*receipts[20:], receipts[19]]}}

    path = tmp_path / "largest.json"
    with path.open("w", encoding="utf-8") as f:
        walk = cli_erasure_export._Walk()
        asyncio.run(cli_erasure_export.write_pages(Pages(), first, f, walk))  # type: ignore[arg-type]
    # Blocks shorter than a row: every value is cut at a block's end at least once.
    monkeypatch.setattr(gov, "EXPORT_BLOCK", 7)
    sections, counts = gov.read_export_file(path)
    assert counts == {"read_receipts": 51, "knowledge": 30}
    assert {k: (t.rows, t.twice) for k, t in sections.items()} == {
        "read_receipts": (51, 1),
        "knowledge": (30, 0),
    }
    assert gov.export_misses(sections, {"read_receipts": 50, "knowledge": 30}) == [
        "read_receipts: 1 rows returned twice"
    ]


def test_a_number_cut_at_a_block_end_is_read_whole_at_every_block_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = '{"n": 12.5, "e": -3e+10, "rows": [7, 0.25], "s": "x"}'
    for size in range(1, len(text) + 1):
        monkeypatch.setattr(gov, "EXPORT_BLOCK", size)
        s = gov.JsonStream(io.StringIO(text))
        s.take("{")
        got: dict[str, Any] = {}
        while s.peek() != "}":
            name = s.value()
            s.take(":")
            if s.peek() == "[":
                s.take("[")
                got[name] = []
                while s.peek() != "]":
                    got[name].append(s.value())
                    if s.peek() == ",":
                        s.take(",")
                s.take("]")
            else:
                got[name] = s.value()
            if s.peek() == ",":
                s.take(",")
        assert got == {"n": 12.5, "e": -3e10, "rows": [7, 0.25], "s": "x"}, size
    # A value followed by anything but a delimiter is refused, not taken short.
    monkeypatch.setattr(gov, "EXPORT_BLOCK", 3)
    with pytest.raises(ValueError, match="follows a value"):
        gov.JsonStream(io.StringIO("12x")).value()


def _preview(searched: list[str], unchecked: list[str] | None = None, **extra: Any) -> dict:
    return {
        "namespaces": [{"namespace": ns, "documents": [], "derived_rows": []} for ns in searched],
        "unchecked_namespaces": unchecked or [],
        **extra,
    }


def test_every_namespace_is_searched_exactly_once_over_the_previews() -> None:
    org = ["a", "b", "c"]
    good = [_preview(["a", "b"], ["c"]), _preview(["c"])]
    assert gov.coverage_misses(good, org) == []
    twice = gov.coverage_misses([_preview(["a", "b"], ["c"]), _preview(["b", "c"])], org)
    assert "b searched 2 times" in twice
    never = gov.coverage_misses([_preview(["a"], ["b"]), _preview(["b"])], org)
    assert any("never searched" in m for m in never)
    left = gov.coverage_misses([_preview(["a", "b", "c"], ["d"])], org)
    assert "the last preview still leaves namespaces unchecked" in left


def _previewing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, listed: list[str], discussions: set[str]
) -> gov.Gov:
    """The previews run over a listing that names `listed`, `discussions` holding
    discussions, and one preview that searches `a` and `b`."""
    run = type(
        "Run",
        (),
        {"env": {}, "result": {}, "out": "", "cls": "10m", "setting": lambda self, n: 10_000},
    )()
    leg = gov.Leg("governance", run)  # type: ignore[arg-type]
    g = gov.Gov(leg, None, {}, tmp_path, "clickhouse")  # type: ignore[arg-type]

    def cli(self: gov.Gov, *args: str, **_kw: Any) -> subprocess.CompletedProcess[str]:
        saved = tmp_path / args[args.index("--save") + 1]
        saved.write_text(json.dumps({"answer": _preview(["a", "b"])}), encoding="utf-8")
        return subprocess.CompletedProcess(list(args), 0, "", "")

    monkeypatch.setattr(gov.Gov, "cli", cli)
    monkeypatch.setattr(gov, "org_namespaces", lambda _g: listed)
    monkeypatch.setattr(gov, "discussion_namespaces", lambda _g: discussions)
    gov.previews(g)
    return g


def test_preview_coverage_is_judged_over_the_namespaces_the_requester_lists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A restricted namespace hidden from the requester, this run's or an earlier one's,
    # holds discussions that no org-wide preview searches.
    hidden = {"a", "b", "gov-restricted-0a1b2c-0"}
    assert _previewing(monkeypatch, tmp_path, ["a", "b", "c"], hidden).leg.misses == []
    listed = _previewing(monkeypatch, tmp_path, ["a", "b", "c"], {"a", "b", "c"})
    assert listed.leg.misses == ["previews: 1 namespaces never searched (first c)"]


def test_a_page_past_the_shipped_caps_misses() -> None:
    docs = [{"source_uri": f"d{i}"} for i in range(gov.DOCS_LISTED_CAP + 1)]
    derived = [{"kind": "memory"}] * (MAX_DECISIONS_LISTED + 1)
    over = {"namespaces": [{"namespace": "a", "documents": docs, "derived_rows": derived}]}
    misses = gov.cap_misses([over])
    assert len(misses) == 2
    deleted = [{"source_uri": f"x{i}", "deleted": True} for i in range(10)]
    at_cap = {"namespaces": [{"namespace": "a", "documents": docs[:-1] + deleted}]}
    assert gov.cap_misses([at_cap]) == []
    assert gov.DERIVED_LISTED_CAP == MAX_DECISIONS_LISTED


def test_every_preview_carries_every_added_row() -> None:
    added = [f"{gov.ADDED_NS}/m{i}" for i in range(3)]
    rows = [{"namespace": gov.ADDED_NS, "key": f"m{i}"} for i in range(3)]
    full = _preview(["a"], added_rows=rows, added_rows_total=3, added_next=None)
    assert gov.added_misses([full, full], added) == []
    dropped = _preview(["b"], added_rows=rows[:2], added_rows_total=2, added_next=None)
    assert gov.added_misses([full, dropped], added) == ["preview 1 drops 1 added rows"]
    paged = _preview(["b"], added_rows=rows[:1], added_rows_total=2, added_next={"op": "x"})
    assert gov.added_misses([paged], added) == ["preview 0 carries 2 of 3 added rows"]
    counted = {
        "namespaces": [{"namespace": gov.ADDED_NS, "derived_more": 5}],
        "added_rows": rows,
        "added_rows_total": 3,
    }
    assert gov.added_misses([counted], added) == ["preview 0 counts added rows in derived_more"]


def test_the_previews_stop_when_one_leaves_the_same_namespaces_or_time_runs_out() -> None:
    assert gov.preview_stall(None, ["a", "b"], 10.0, 3_600) == ""
    assert gov.preview_stall(["a", "b", "c"], ["b", "c"], 10.0, 3_600) == ""
    assert "the same 2 namespaces" in gov.preview_stall(["c", "b"], ["b", "c"], 10.0, 3_600)
    assert "past the 3,600 s bound" in gov.preview_stall(["a"], ["b"], 3_601.0, 3_600)


def test_the_person_export_is_judged_against_its_preview() -> None:
    answer = {
        "namespaces": [
            {
                "namespace": "a",
                "documents": [{"selected_names": ["Robin"]}, {"selected_names": []}],
                "derived_rows": [{"namespace": "a", "key": "k1"}, {"namespace": "a", "key": "k2"}],
                "decisions_quoting": [{"id": 1}],
            }
        ],
        "added_rows_total": 4,
    }
    assert gov.preview_counts(answer, {"a/k2"}) == {
        "items": 1,
        "derived_rows": 1,
        "decisions": 1,
        "added_rows": 4,
    }


def test_the_preview_time_and_the_namespace_limit_fail_the_leg() -> None:
    assert gov.preview_time_miss(3_000, 3_600) == ""
    assert "past the 3,600 s bound" in gov.preview_time_miss(3_601, 3_600)
    assert gov.namespace_limit_miss(10_000, 100_000) == ""
    assert "passes the org-wide preview limit" in gov.namespace_limit_miss(100_001, 100_000)


def _plan(cls: str = "10m", verdict: str = "pass", preview_s: float = 1_200.0) -> dict:
    measured = {"preview_s": preview_s, "rates": {"audit": 4.0, "receipts": 9.0}}
    return {
        "class": cls,
        "legs": {"governance": {"leg": {"verdict": verdict, "measured": measured}}},
    }


def test_an_earlier_passing_run_of_the_class_lowers_the_preview_bound() -> None:
    assert gov.preview_bound(_plan(), "10m") == (1_200.0, "an earlier passing run of this class")
    deadline = (float(gov.PREVIEW_DEADLINE_S), "the preview deadline")
    assert gov.preview_bound(_plan(verdict="fail"), "10m") == deadline
    assert gov.preview_bound(_plan(cls="100m"), "10m") == deadline
    assert gov.preview_bound(_plan(preview_s=5_000), "10m") == deadline
    assert gov.preview_bound({}, "10m") == deadline


def test_the_planned_rates_come_from_the_earlier_report() -> None:
    assert gov.planned_rates(_plan()) == {"audit": 4.0, "receipts": 9.0}
    assert gov.planned_rates({"rates": {"audit": 1, "receipts": 2}}) == {
        "audit": 1.0,
        "receipts": 2.0,
    }
    assert gov.planned_rates({}) == {}


def test_a_removed_message_held_by_a_retained_revision_reads_erased() -> None:
    message = "later on item 7 i will send the revised figures with cy0 attached before friday"
    retained = "notes: i will send the revised figures with cy0 attached before friday, done"
    assert len(refusals.tokens(retained)) > QUOTE_RUN
    assert gov.removed_status(message, [retained]) == "erased"
    short = "i will send the revised figures"  # fewer words than QUOTE_RUN in a row
    assert gov.removed_status(message, [short, "nothing of it"]) == "already_removed"
    assert gov.removed_status(message, []) == "already_removed"
    # Words are told apart as the erasure tells them: a comma inside the run breaks it.
    said = "i will send the revised figures with cy0 attached"
    assert gov.holds_run(said, f"Note: {said.upper()}")
    assert not gov.holds_run(said, "i will send the revised figures, with cy0 attached")


class _Stored:
    """The document rows and chunks of the removed messages' threads, every version, by
    table; `heads` the addresses whose head no longer holds the canary."""

    def __init__(self, rows: dict[str, list[tuple[str, str]]], heads: set[str]) -> None:
        self.rows, self.heads = rows, heads
        self.sent: list[str] = []

    def query(self, sql: str, *, parameters: dict[str, Any], **_kw: Any) -> Any:
        self.sent.append(sql)
        if "FINAL" in sql:
            rows: list[tuple[Any, ...]] = [(u,) for u in sorted(self.heads)]
        else:
            table = sql.split("FROM loom.", 1)[1].split(" ", 1)[0]
            rows = [r for r in self.rows.get(table, []) if r[0] in parameters["uris"]]
        return type("Result", (), {"result_rows": rows})()


def test_each_removed_message_is_expected_by_what_every_stored_version_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = gov.PERSON_MAIN_NS
    msgs = {u: gov.person_turn(k, "cyX", "b") for k, u in enumerate(["t-0", "t-1", "t-2"])}
    stored = _Stored(
        {
            # t-0: an older document row holds it; t-1: only an older chunk, once a merge
            # folded its document rows; t-2: nothing below its head.
            "documents": [("t-0", msgs["t-0"]), ("t-2", "thanks, filed")],
            "chunks": [("t-1", "Robin: " + msgs["t-1"]), ("t-2", "thanks, filed")],
        },
        heads={"t-0", "t-1", "t-2"},
    )
    run = type("Run", (), {"ch": stored, "result": {}, "out": ""})()
    g = gov.Gov(gov.Leg("governance", run), None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    g.canary = "cyX"
    g.removed = [(ns, u, m) for u, m in msgs.items()]
    sent: list[list[tuple[str, str, dict[str, Any]]]] = []
    monkeypatch.setattr(gov, "reingest", lambda _g, files, _step: sent.append(list(files)))
    monkeypatch.setattr(gov, "wait_rising", lambda read, *_a, **_k: read())
    assert gov.remove_messages(g) == {
        f"{ns}/t-0": "erased",
        f"{ns}/t-1": "erased",
        f"{ns}/t-2": "already_removed",
    }
    # Each thread is stored again with the newer reply alone.
    assert [(u, [t["speaker_email"] for t in d["turns"]]) for _n, u, d in sent[0]] == [
        (u, [gov.OTHER_EMAIL]) for u in msgs
    ]
    assert {sql.split("FROM loom.", 1)[1].split(" ", 1)[0] for sql in stored.sent} == {
        "documents",
        "chunks",
    }
    # A thread whose head still holds the person misses, and no status is expected of it.
    stored.heads = {"t-0"}
    assert gov.remove_messages(g) == {f"{ns}/t-0": "erased"}
    assert g.leg.misses == ["remove-messages: 2 threads still hold the person's message"]


def test_a_stale_or_too_large_confirmation_misses() -> None:
    stale = {"error": {"code": "PRECONDITION_FAILED", "details": {"reason": "preview_stale"}}}
    assert gov.confirm_misses(412, stale) == ["refused 412 preview_stale"]
    assert gov.confirm_misses(200, {"erasure_id": "e1"}) == []
    assert gov.confirm_misses(200, {}, failure="SpeakerScopeTooLarge: 9 blocks") == [
        "ended SpeakerScopeTooLarge"
    ]


def _receipt(**over: Any) -> dict[str, Any]:
    base = {
        "already_removed": 40,
        "copies_purged": 60,
        "derived_erased": {"memory": 100, "document": 50},
        "derived_scrubbed": {"memory": 50},
        "added_erased": {"memory": 3},
        "added_rows": [],
    }
    return {**base, **over}


def test_the_receipt_counts_each_derived_and_added_row() -> None:
    expect = {
        "already_removed": 40,
        "erased_removed": 60,
        "derived_floor": 150,
        "cleared": 50,
        "added": 3,
    }
    assert gov.receipt_misses(_receipt(), **expect) == []
    erased_not_scrubbed = _receipt(derived_scrubbed={"memory": 49})
    assert gov.receipt_misses(erased_not_scrubbed, **expect) == [
        "derived_scrubbed 49, under the 50 cleared rows"
    ]
    assert gov.receipt_misses(_receipt(added_erased={}), **expect) == ["added rows erased 0 of 3"]
    refused = _receipt(added_rows=[{"outcome": "refused"}])
    assert gov.receipt_misses(refused, **expect) == ["1 added rows refused"]
    short = _receipt(derived_erased={"memory": 10})
    assert gov.receipt_misses(short, **expect) == ["derived_erased 10, under 150"]
    wrong = _receipt(already_removed=41)
    assert gov.receipt_misses(wrong, **expect) == ["already_removed 41, expected 40"]
    # A removed message a stored version holds is erased with its document's versions.
    kept = _receipt(copies_purged=59, documents_rewritten=10_000)
    assert gov.receipt_misses(kept, **expect) == [
        "copies_purged 59, under the 60 removed messages a stored version holds"
    ]


def test_the_receipts_must_count_the_rows_outside_the_requesters_view() -> None:
    total = {"derived_outside_scope": 200, "decisions_outside_scope": 100}
    assert gov.outside_misses(total, 200, 100) == []
    short = {"derived_outside_scope": 150, "decisions_outside_scope": 60}
    assert gov.outside_misses(short, 200, 100) == [
        "derived_outside_scope 150, under the 200 derived rows outside the view",
        "decisions_outside_scope 60, under the 100 decisions outside the view",
    ]
    assert gov.outside_misses({"derived_outside_scope": None}, 0, 0) == []


def _closing(
    monkeypatch: pytest.MonkeyPatch, why: str, edged: int = 100
) -> tuple[gov.Gov, dict[str, Any]]:
    """A governance state whose `restrict` answers `why`, closed with 200 derived rows and
    100 decisions recorded, `edged` of them with an edge; its seed summary."""
    monkeypatch.setattr(gov, "restrict", lambda _g: why)
    run = type("Run", (), {"env": {}, "result": {}, "out": ""})()
    leg = gov.Leg("governance", run)  # type: ignore[arg-type]
    g = gov.Gov(leg, None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    return g, gov.close_outside(g, 200, 100, edged)


def test_the_rows_outside_the_view_are_expected_once_closed_and_withheld_when_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed, summary = _closing(monkeypatch, "")
    assert (closed.outside, closed.outside_decisions) == (200, 100)
    assert closed.leg.parts_withheld == []
    assert summary == {
        "namespaces": gov.RESTRICTED_NAMESPACES,
        "derived": 200,
        "decisions": 100,
        "decision_edges": 100,
        "closed": True,
    }
    unedged, summary = _closing(monkeypatch, "", edged=0)
    assert (unedged.outside, unedged.outside_decisions) == (200, 0)
    assert unedged.leg.parts_withheld == [
        "decisions outside the requester's view: 100 recorded, none with an edge to its meeting"
    ]
    assert unedged.leg.row()["verdict"] == "withheld"
    refused, summary = _closing(monkeypatch, "grants.create on gov-restricted-a-0 answered 403: no")
    assert (refused.outside, refused.outside_decisions) == (0, 0)
    assert refused.leg.parts_withheld == [
        "rows outside the requester's view: grants.create on gov-restricted-a-0 answered 403: no",
    ]
    assert refused.leg.misses == []
    # The seeded rows are reported as seeded, beside a close that did not happen.
    assert (summary["derived"], summary["closed"]) == (200, False)


def test_the_decisions_outside_the_view_quote_the_person_from_a_meeting_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    async def write_all(_run: Any, token: str, calls: Any, step: str) -> list[Any]:
        assert (token, step) == ("tok", "outside-decisions")
        sent.extend(calls)
        # The first is refused, the rest stored.
        return [None, *({"memory_key": "k"} for _ in calls[1:])]

    monkeypatch.setattr(gov, "write_all", write_all)
    monkeypatch.setattr(gov, "token_of", lambda _headers: "tok")
    run = type("Run", (), {"admin": {}, "result": {}, "out": ""})()
    g = gov.Gov(gov.Leg("governance", run), None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    flat = [("gov-person-main", f"meetings/item-{i}", i) for i in range(10)]
    g.shared = {f"gov-person-main/meetings/item-{i}" for i in range(6)}
    assert gov.seed_outside_decisions(g, flat) == gov.RESTRICTED_ROWS - 1
    assert len(sent) == gov.RESTRICTED_ROWS
    assert {op for op, _b in sent} == {"decision.record"}
    keys = set()
    for _op, body in sent:
        _served("decision.record", body)
        assert body["namespace"] in g.restricted
        assert body["agent"] == lineage.EXTRACTOR_AGENT
        keys.add(decision_key(body["category"], body["scenario"]))
        cited = lineage.parse_citation(body["source_resource_id"])
        assert cited is not None
        ns, uris = cited
        idx = int(uris[0].rsplit("-", 1)[1])
        # A meeting the leg leaves as it is, which the requester reads.
        assert ns == "gov-person-main" and idx >= 6
        turn = gov.person_turn(idx, g.canary, "a")
        assert quoted_runs([body["outcome"]], quote_runs([turn]))
        assert g.canary not in json.dumps(body)
    assert len(keys) == gov.RESTRICTED_ROWS  # one decision each, none recorded over another


def test_the_decision_counts_split_on_the_decisions_own_namespace() -> None:
    ch = _Ch([(7,)])
    run = type("Run", (), {"env": {}, "ch": ch, "result": {}, "out": ""})()
    g = gov.Gov(gov.Leg("governance", run), None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    assert gov.decision_rows(g, ["meetings/item-0"]) == 7
    assert gov.outside_edges(g) == 7
    (mined, mined_kw), (outside, outside_kw) = ch.queried
    # The extractor's count leaves out the decisions recorded in the restricted
    # namespaces, and the edge count reads those alone, each by the decision's namespace.
    assert mined_kw["parameters"] == {
        "org": gov.ds.ORG,
        "items": ["meetings/item-0"],
        "outside": g.restricted,
    }
    assert "AND NOT has({outside:Array(String)}, namespace)" in mined
    assert outside_kw["parameters"] == {"org": gov.ds.ORG, "outside": g.restricted}
    assert "AND has({outside:Array(String)}, namespace)" in outside
    assert "NOT has" not in outside
    assert "doc_namespace" not in mined + outside


def test_the_edge_wait_outlasts_a_discovery_interval_of_the_cascade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(gov.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    # The backfill's next discovery read comes in the first pass at or after a discovery
    # interval, which writes the edges too: far past a stall counted from the first read.
    landed = 1_000.0 + decision_cascade.DISCOVERY_EVERY.total_seconds() + 60.0

    def edges() -> int:
        return 100 if clock.t >= landed else 0

    stall_from = 1_000.0 + gov.EDGES_DUE_S
    assert gov.wait_rising(edges, 100, gov.DECISIONS_STALL_S, stall_from=stall_from) == 100
    assert landed <= clock.t < landed + 60.0
    # None comes: the stall is counted from the bound, so it ends past both.
    clock.t = 1_000.0
    assert gov.wait_rising(lambda: 0, 100, gov.DECISIONS_STALL_S, stall_from=stall_from) == 0
    assert clock.t > stall_from + gov.DECISIONS_STALL_S


def _seed_person(
    monkeypatch: pytest.MonkeyPatch, mined: Callable[[float], int]
) -> tuple[dict[str, Any], list[str], list[tuple[float, int, int, int]]]:
    """`gov.seed_person` at a small scale on a manual clock, the extractor's count being
    `mined(s)` `s` seconds after the decisions outside the view are recorded, and their
    edges written in the pass that makes the backfill's next discovery read. Its answer,
    the steps in order, and each close as (seconds since the recording, derived,
    decisions, edged)."""
    small = {
        "PERSON_ITEMS_ONE_NS": 4,
        "PERSON_NAMESPACES": 1,
        "PERSON_ITEMS_EACH_NS": 2,
        "PERSON_DERIVED_ROWS": 4,
        "DERIVED_ONE_KIND_ONE_NS": 2,
        "ADDED_ROWS_ONE_NS": 1,
        "EDITED_DESCRIPTIONS": 1,
    }
    for name, value in small.items():
        monkeypatch.setattr(gov, name, value)
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(gov.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(gov.time, "sleep", clock.sleep)
    steps: list[str] = []
    recorded: list[float] = []
    closed: list[tuple[float, int, int, int]] = []

    async def ingest(_run: Any, _files: Any, step: str) -> int:
        steps.append(step)
        return 0

    async def write_all(_run: Any, _token: str, calls: Any, step: str) -> list[Any]:
        steps.append(step)
        return [{"memory_id": "m"} for _ in calls]

    def record(_g: Any, _flat: Any) -> int:
        steps.append("outside-decisions")
        recorded.append(clock.t)
        return 100

    def edges(_g: Any) -> int:
        discovered = recorded[0] + decision_cascade.DISCOVERY_EVERY.total_seconds()
        return 100 if clock.t >= discovered + 60.0 else 0

    def close(_g: Any, derived: int, decisions: int, edged: int) -> dict[str, Any]:
        closed.append((clock.t - recorded[0], derived, decisions, edged))
        return {}

    monkeypatch.setattr(gov, "register", lambda *_a, **_k: None)
    monkeypatch.setattr(gov, "ingest_transcripts", ingest)
    monkeypatch.setattr(gov, "write_all", write_all)
    monkeypatch.setattr(gov, "mint_token", lambda *_a, **_k: "tok")
    monkeypatch.setattr(gov, "token_of", lambda _headers: "tok")
    monkeypatch.setattr(gov, "seed_shadow_rows", lambda *_a: 0)
    monkeypatch.setattr(gov, "seed_outside", lambda *_a: 200)
    monkeypatch.setattr(gov, "seed_outside_decisions", record)
    monkeypatch.setattr(gov, "decision_rows", lambda *_a: mined(clock.t - recorded[0]))
    monkeypatch.setattr(gov, "outside_edges", edges)
    monkeypatch.setattr(gov, "close_outside", close)
    attrs = {"base_url": "https://loom.example.com", "admin": {}, "ch": _Ch([(10**6,)])}
    run = type("Run", (), {**attrs, "env": {}, "result": {}, "out": ""})()
    g = gov.Gov(gov.Leg("governance", run), None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    return gov.seed_person(g), steps, closed


def test_seed_person_closes_the_namespaces_with_the_counts_read_after_the_edges_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Short for two hours, longer than a stall, then caught up inside the edges' wait.
    seeded, steps, closed = _seed_person(
        monkeypatch, lambda s: gov.PERSON_DERIVED_ROWS - (1 if s < 7_200.0 else 0)
    )
    # Recorded once the meetings are stored, before the rest of the seeding.
    assert steps[:3] == ["person-items", "outside-decisions", "derived-memories"]
    assert seeded["decisions"] == gov.PERSON_DERIVED_ROWS
    [(waited, derived, decisions, edged)] = closed
    assert (derived, decisions, edged) == (200, 100, 100)
    assert waited >= decision_cascade.DISCOVERY_EVERY.total_seconds()


def test_a_short_extractor_count_leaves_the_namespaces_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded, _steps, closed = _seed_person(monkeypatch, lambda _s: gov.PERSON_DERIVED_ROWS - 1)
    # The leg is withheld on this count, so nothing is restricted.
    assert seeded["decisions"] == gov.PERSON_DERIVED_ROWS - 1
    assert closed == []
    assert "outside" not in seeded


def test_the_restricted_namespaces_are_closed_by_a_person_granted_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minted: list[tuple[Any, ...]] = []
    people: list[_FakeApi] = []

    def person_api(_url: str, token: str) -> _FakeApi:
        people.append(_FakeApi())
        return people[-1]

    monkeypatch.setattr(gov, "Api", person_api)
    monkeypatch.setattr(gov, "mint_token", lambda *a, **k: minted.append((*a, k)) or "tok")
    run = type("Run", (), {"base_url": "https://loom.example.com", "result": {}, "out": ""})()
    leg = gov.Leg("governance", run)  # type: ignore[arg-type]
    g = gov.Gov(leg, _FakeApi(), {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    assert len(g.restricted) == gov.RESTRICTED_NAMESPACES
    assert gov.restrict(g) == ""
    grants = [b for op, b in g.api.sent if op == "grants.create"]
    assert [b["namespace"] for b in grants] == g.restricted
    assert {(b["subject"], b["role"]) for b in grants} == {(gov.RESTRICTOR, "admin")}
    assert minted == [(run, gov.RESTRICTOR, g.restricted, "admin", {"person": True})]
    closed = [b for op, b in people[0].sent if op == "namespace.register"]
    assert [b["namespace"] for b in closed] == g.restricted
    assert {b["classification"] for b in closed} == {"restricted"}
    assert g.canary_outside not in (g.canary, g.canary2, g.canary_user)


def test_a_scrubbed_row_with_a_version_holding_the_words_misses() -> None:
    clean = {"gov-derived-1/derived/memory-1": [{"value": "a planning note"}]}
    assert gov.history_misses(clean, "cyABC") == []
    held = {"gov-derived-1/derived/memory-1": [{"value": "a note"}, {"value": "tag cyabc"}]}
    assert gov.history_misses(held, "cyABC") == [
        "gov-derived-1/derived/memory-1: a version still holds the person's words"
    ]


def test_the_residue_scan_skips_only_the_documents_the_erasure_recorded_held() -> None:
    hits = {("ns", "held-doc"): 3, ("ns", "later-hold"): 2}
    assert gov.split_residue(hits, {("ns", "held-doc")}) == (2, 1)
    assert gov.split_residue(hits, set()) == (5, 0)


class _PgScan:
    """A Postgres answering the residue scan: text columns per table, the rows each table
    holds the canary in, a table whose read fails."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, str]] = []

    async def fetch(self, sql: str) -> list[tuple[str, str]]:
        assert sql == gov.PG_TEXT_COLUMNS_SQL
        return [("memory_current", "row"), ("memory_journal", "payload"), ("tasks", "brief")]

    async def fetchval(self, sql: str, tok: str) -> int:
        self.reads.append((sql, tok))
        if '"tasks"' in sql:
            raise RuntimeError("permission denied")
        return 2 if '"memory_current"' in sql else 0


def test_under_postgres_the_residue_scan_reads_every_postgres_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = _PgScan()
    monkeypatch.setattr(gov, "_pg_run", lambda _env, fn: asyncio.run(fn(pg)))
    hits, gaps = gov.pg_canary_hits({}, "CYabc")
    assert hits == {"pg:loom.memory_current": 2}
    # A table the scan could not read is a gap, which fails the run as a hit does.
    assert gaps == ["pg:loom.tasks (scan failed)"]
    assert pg.reads[0] == (
        'SELECT count(*) FROM loom."memory_current" WHERE strpos(lower("row"::text), $1) > 0',
        "cyabc",
    )

    class _Report:
        unexpected = [type("Hit", (), {"table": "audit_log", "rows": 1})()]
        census_gaps: list[str] = []

    monkeypatch.setattr(
        gov, "ch_kwargs", lambda _env: {"host": "h", "port": 8123, "username": "u", "password": "p"}
    )
    monkeypatch.setattr("bench.erasure_compliance.scan", lambda *_a: _Report())
    monkeypatch.setattr(gov, "doc_canary_hits", lambda _g, _c: {("ns", "doc"): 3})
    monkeypatch.setattr(gov, "held_documents", lambda _g, _ids: set())
    monkeypatch.setattr(gov, "pg_canary_hits", lambda _env, _c: ({"pg:loom.memory_current": 2}, []))
    run = type("Run", (), {"env": {}})()
    for authority, residue, tables in (
        ("postgres", 6, ["audit_log", "pg:loom.memory_current"]),
        ("clickhouse", 4, ["audit_log"]),
    ):
        g = gov.Gov(gov.Leg("governance", run), None, {}, Path("."), authority)  # type: ignore[arg-type]
        scanned = gov.canary_residue(g, "cyabc", ["e1"])
        assert (scanned["residue"], scanned["tables"]) == (residue, tables)


def test_the_second_erasure_must_be_refused_naming_only_edited_documents() -> None:
    edited = {("gov-second", "changes/request-0"), ("gov-second", "changes/request-1")}
    body = {
        "error": {
            "reason": "preview_stale",
            "documents": [{"namespace": "gov-second", "source_uri": "changes/request-0"}],
        }
    }
    assert gov.stale_refusal_misses(412, body, edited) == []
    body["error"]["documents"].append({"namespace": "gov-second", "source_uri": "other"})
    assert gov.stale_refusal_misses(412, body, edited) == [
        "names 1 documents outside the edited ones"
    ]
    assert gov.stale_refusal_misses(200, {}, edited) != []


def test_the_identifier_search_must_answer_everywhere_in_time_and_find_every_added_row() -> None:
    added = ["gov-added/m1", "gov-added/m2"]
    assert gov.identifier_misses(0, 100.0, set(added), added) == []
    assert gov.identifier_misses(1, 100.0, set(added), added)[0].startswith("the search loop")
    late = gov.identifier_misses(0, gov.SEARCH_DEADLINE_S + 1, set(added), added)
    assert "past" in late[0]
    assert gov.identifier_misses(0, 1.0, {"gov-added/m1"}, added) == [
        "the hits lack 1 of the added memories"
    ]


def test_the_identifier_search_file_is_read_as_loom_call_prints_it(tmp_path: Path) -> None:
    grep = {"lines": [{"namespace": "a", "source_uri": "d1", "line": "robin.vale@example.com"}]}
    listed = {"entries": [{"memory_id": "m1"}, {"memory_id": "m2"}], "truncated": False}
    again = {"entries": [{"memory_id": "m2"}], "truncated": False}
    rows = tmp_path / "rows.json"
    # A leading byte order mark is dropped, as the dashboard's read drops it.
    rows.write_text(
        "\ufeff" + "".join(json.dumps(a, indent=2) + "\n" for a in (grep, listed, again))
    )
    assert gov.identifier_hits(rows) == (3, {"m1", "m2"})
    assert gov.identifier_hits(tmp_path / "missing.json") == (0, set())
    rows.write_text("not json")
    assert gov.identifier_hits(rows) == (0, set())


def test_the_second_erasure_is_followed_by_the_id_the_cli_printed() -> None:
    printed = "Erasure er-123 started.\nFollow it with: loom erasure status er-123\n"
    assert gov.started_erasure(printed) == "er-123"
    assert gov.started_erasure("refused: preview_stale\n") == ""


def test_an_erasure_must_end_complete_in_time_with_no_copy_left() -> None:
    done = {"status": "completed", "copies_reached": [{"store": "loom.memory", "residue": 0}]}
    assert gov.erasure_misses(done, 100.0) == []
    left = {**done, "copies_reached": [{"store": "loom.chunks", "residue": 2}]}
    assert gov.erasure_misses(left, 100.0) == ["copies left: loom.chunks 2"]
    assert "past" in gov.erasure_misses(done, gov.ERASURE_DEADLINE_S + 1)[0]
    assert gov.erasure_misses({"status": "failed"}, 1.0)[0].startswith("ended failed")


class _Ledger:
    """The erasure ledger's latest `detail`, as `ledger_copies` reads it."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        self.asked: list[dict[str, Any]] = []

    def query(self, sql: str, *, parameters: dict[str, Any], **_kw: Any) -> Any:
        assert "loom.erasure_requests" in sql
        self.asked.append(parameters)
        return type("Result", (), {"result_rows": [(self.detail,)]})()


def test_a_withheld_receipts_copies_are_judged_as_the_ledger_row_keeps_them() -> None:
    withheld = {
        "erasure_id": "e-1",
        "status": "completed",
        "counts_withheld": True,
        "copies_reached": [{"store": "loom.chunks", "residue": None, "rows": None}],
    }
    left = json.dumps({"copies_reached": [{"store": "loom.chunks", "residue": 2, "rows": 5}]})
    ledger = _Ledger(left)
    run = type("Run", (), {"ch": ledger, "result": {}, "out": ""})()
    g = gov.Gov(gov.Leg("governance", run), None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    read = gov.ledger_copies(g, withheld)
    assert gov.erasure_misses(read, 1.0) == ["copies left: loom.chunks 2"]
    assert ledger.asked == [{"id": "e-1"}]
    ledger.detail = "{}"
    assert gov.erasure_misses(gov.ledger_copies(g, withheld), 1.0) == [
        "copies uncounted: the receipt withholds them and the ledger row is unread"
    ]
    # A receipt that keeps its counts is judged as it reads.
    kept = {**withheld, "counts_withheld": False}
    assert gov.ledger_copies(g, kept) == kept and len(ledger.asked) == 2


def test_the_verdict_ladder_puts_withheld_before_unresolved_before_fail() -> None:
    assert gov.leg_verdict("no shape file", ["mix"], ["miss"]) == "withheld"
    assert gov.leg_verdict("", ["mix"], ["miss"]) == "unresolved"
    assert gov.leg_verdict("", [], ["miss"]) == "fail"
    assert gov.leg_verdict("", [], []) == "pass"


def test_the_verify_chain_time_is_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    run = type("Run", (), {"env": {}, "result": {}, "out": ""})()
    leg = gov.Leg("governance", run)  # type: ignore[arg-type]
    g = gov.Gov(leg, None, {}, Path("."), "clickhouse")  # type: ignore[arg-type]
    clock = ManualClock(t=1_000.0)
    exits = iter([0, 1])

    def verify(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[str]:
        clock.advance(90_000.0)
        return subprocess.CompletedProcess([], next(exits), "", "")

    monkeypatch.setattr(gov.subprocess, "run", verify)
    assert gov.verify_chain(g, clock) == {"exit": 0, "advisory_s": 90_000.0}
    assert leg.misses == []
    assert leg.row()["verdict"] == "pass"
    gov.verify_chain(g, clock)
    assert leg.misses == ["verify-chain exit 1"]


def test_the_rate_check_leaves_the_leg_unresolved_past_its_slack() -> None:
    planned = {"audit": 10.0, "receipts": 20.0}
    assert gov.rate_unresolved({"audit": 11.0, "receipts": 22.0}, planned) == ""
    over = gov.rate_unresolved({"audit": 11.2, "receipts": 5.0}, planned)
    assert over.startswith("seeded below the measured rate") and "audit" in over


def test_the_verifier_must_keep_up() -> None:
    def s(at: float, **kw: Any) -> gov.VerifierSample:
        base = {"behind": False, "last_duration_s": 10.0, "lag_windows": 1, "open_since": 0}
        return gov.VerifierSample(at=at, **{**base, **kw})

    assert gov.verifier_misses([s(0), s(60)], 2, 300) == []
    assert gov.verifier_misses([], 7, 300) == ["the verifier was never read (7 samples failed)"]
    assert gov.verifier_misses([s(0, behind=True)], 0, 300) == ["the verifier fell behind"]
    assert gov.verifier_misses([s(0, lag_windows=2)], 0, 300) == ["2 windows unsealed"]
    assert gov.verifier_misses([s(0, last_duration_s=400.0)], 0, 300) == [
        "a pass took 400 s, over its 300 s interval"
    ]
    opened = [s(t, open_since=1) for t in range(20_000, 22_000, 60)]
    assert gov.verifier_misses(opened, 0, 300) == [
        "a verification stayed open past the alert's bound"
    ]
    brief = [s(t, open_since=1) for t in range(20_000, 21_000, 60)]
    assert gov.verifier_misses(brief, 0, 300) == []


def test_a_namespace_the_server_will_not_register_halts_the_part() -> None:
    class Api(_FakeApi):
        def __init__(self, status: int) -> None:
            super().__init__()
            self.status = status

        def post(self, op: str, body: dict[str, Any], rid: str = "") -> Any:
            self.sent.append((op, _served(op, body)))
            return type("R", (), {"status_code": self.status, "text": "refused"})()

    gov.register(Api(200), "acme-notes")  # type: ignore[arg-type]
    gov.register(Api(409), "acme-notes")  # type: ignore[arg-type]
    with pytest.raises(gov.Halt, match="namespace.register acme-notes answered 422"):
        gov.register(Api(422), "acme-notes")  # type: ignore[arg-type]
    assert gov.idle_missing(["i-0", "i-1"], ["a", "i-1"]) == ["i-0"]
    assert gov.idle_missing(["i-0"], ["i-0"]) == []


def test_the_pack_stays_under_the_cap_and_idle_namespaces_change_no_digest() -> None:
    files = [{"name": "audit.jsonl", "bytes": 10, "sha256": "a"}]
    assert gov.changed_files(files, files) == []
    assert gov.pack_misses(files, [], 100) == []
    assert gov.pack_misses(files, [], 5) == ["the pack is 10 bytes, over the 5 cap"]
    changed = [{"name": "audit.jsonl", "bytes": 10, "sha256": "b"}]
    assert gov.changed_files(files, changed) == ["audit.jsonl"]
    assert gov.changed_files(files, [*files, {"name": "x.jsonl", "sha256": "c"}]) == ["x.jsonl"]
    assert gov.pack_misses(files, ["audit.jsonl"], 100) == ["idle namespaces changed audit.jsonl"]


def test_the_person_items_carry_the_canary_and_shared_ones_another_author() -> None:
    doc = gov.transcript(3, "Item 3", (gov.PERSON_NAME, gov.PERSON_EMAIL), "cyX", shared=True)
    speakers = [t["speaker_email"] for t in doc["turns"]]
    assert speakers == [gov.PERSON_EMAIL, gov.OTHER_EMAIL, gov.PERSON_EMAIL]
    assert all("cyX" in t["text"] for t in doc["turns"] if t["speaker_email"] == gov.PERSON_EMAIL)
    # A removed message's thread: the person's message, then a newer reply that stays.
    sent = gov.thread(7, "cyX")
    assert [t["speaker_email"] for t in sent["turns"]] == [gov.PERSON_EMAIL, gov.OTHER_EMAIL]
    assert sent["turns"][0]["text"] == gov.person_turn(7, "cyX", "b")
    removed = gov.thread(7, "cyX", person=False)
    assert [t["speaker_email"] for t in removed["turns"]] == [gov.OTHER_EMAIL]
    assert gov.PERSON_EMAIL not in json.dumps(removed) and "cyX" not in json.dumps(removed)
    quote = gov.derived_text(1, 3, "cyX", "quotes")
    assert gov.holds_run(gov.person_turn(3, "cyX", "a"), quote)
    assert not gov.holds_run(gov.person_turn(3, "cyX", "a"), gov.derived_text(1, 3, "cyX", "names"))


def test_the_constants_follow_the_server() -> None:
    assert gov.QUOTE_RUN == QUOTE_RUN
    assert gov.VERIFIER_SQL == (
        f"SELECT {otel_probes.AUDIT_CHECKPOINT_LAG_SQL}, {otel_probes.AUDIT_VERIFY_OPEN_SINCE_SQL}"
    )
    assert gov.RECOVERY_S == 300 and gov.JOURNAL_LAND_S == 60 and gov.TRIALS == 3
    # The user export sends no section limit, so it pages at the server's default, which
    # the CLI's default follows too.
    assert gov.SECTION_LIMIT == ErasureExportInput.model_fields["section_limit"].default
    assert gov.SECTION_LIMIT == cli_erasure_export.SECTION_LIMIT
    assert gov.SEARCH_RESULTS == OPERATIONS_BY_NAME["search.query"].reply_shape.paths  # type: ignore[union-attr]


def test_the_pack_is_judged_only_under_the_catalogs_export_cap() -> None:
    default = Settings.model_fields[gov.EXPORT_CAP_SETTING].default
    assert gov.export_cap_refusal(default) == ""
    assert gov.export_cap_refusal(default + 1) == (
        f"{gov.EXPORT_CAP_SETTING} is {default + 1}, not its default"
    )


# --- the class run ------------------------------------------------------------------------


def test_the_three_legs_run_only_when_named_and_the_governance_leg_last() -> None:
    assert dsc.ordered_legs(None, "100m") == list(dsc.LEGS)
    assert dsc.ordered_legs(["governance", "codes-grid", "failover"], "10m") == [
        "codes-grid",
        "failover",
        "governance",
    ]
    assert set(dsc.EXTRA_LEGS) <= dsc.MIXED
    assert set(dsc.EXTRA_LEGS) <= set(dsc.RUNNERS)
    # `--leg all` runs every leg of the class in order, as a run that admits its class must.
    assert dsc.ordered_legs([dsc.EVERY_LEG], "100m") == list(dsc.ALL_LEGS)
    assert dsc.ordered_legs(["backfill", dsc.EVERY_LEG], "100m") == list(dsc.ALL_LEGS)
    args = dsc.parser().parse_args(
        ["--capacity-class", "10m", "--corpus", "random", "--dim", "8"]
        + ["--spend-cap-usd", "1", "--tokens", "t.json", "--leg", "all"]
    )
    # The scan comparison runs at 100m only.
    assert dsc.ordered_legs(args.leg, "10m") == list(dsc.class_legs("10m"))
    assert "ivf-vs-scan" not in dsc.ordered_legs(None, "10m")


def test_the_offline_checks_read_the_shape_file_and_the_earlier_report(tmp_path: Path) -> None:
    shape = tmp_path / "shape.json"
    shape.write_text(json.dumps(_shape("two_replica")))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(_plan()))
    checks = gov.offline_checks(["failover", "labelled", "governance"], shape, plan, "10m")
    assert [c.refusal for c in checks] == [""] * len(checks)
    text = "\n".join(f"{c.leg}: {c.what}" for c in checks)
    assert "failover: shape acme-two_replica: two_replica" in text
    assert "grants.create (dry_run, preview_sha256)" in text
    assert "labelled: the server must serve knowledge.vector_search_report" in text
    assert "audit 4.00/s, receipts 9.00/s" in text
    assert "preview bound 1200 s (an earlier passing run of this class)" in text
    plan.write_text("[1]")
    refused = gov.offline_checks(["failover", "governance"], None, plan, "10m")
    assert [(c.leg, c.refusal) for c in refused if c.refusal] == [
        ("failover", "no shape file"),
        ("governance", f"{plan}: not a JSON object"),
    ]
    absent = gov.offline_checks(["governance"], None, None, "10m")
    assert [c.refusal for c in absent if c.refusal] == ["no --plan-rates report"]
    plan.write_text(json.dumps({"class": "10m"}))
    rateless = gov.offline_checks(["governance"], None, plan, "10m")
    assert [c.refusal for c in rateless if c.refusal] == [
        "the --plan-rates report holds no audit and receipt rates"
    ]


def _failover(authority: str, verdict: str = "pass") -> dict[str, Any]:
    """A class report's failover leg: one row on a deployment of `authority`."""
    shape = {"name": "acme", "kind": "two_replica", "authority": authority}
    return {"leg": {**dsc.row(verdict, "measured"), "measured": {"shape": shape}}}  # type: ignore[arg-type]


# The admission block of an admission run short only of the other authority.
OTHER_ADMISSION: dict[str, Any] = {
    "class_legs_pass": True,
    "targets": [{"key": "knowledge_p95_ms", "met": True}],
    "run_verdict": "pass",
    "restore_drill": {
        "verdict": "passed",
        "loom_version": "1.4.0",
        "ended_at": "2026-06-02T04:41:00+00:00",
    },
}


def _other_report(authority: str, verdict: str = "pass", **fields: Any) -> dict[str, Any]:
    """The report of an admission run of class 10m on build 1.4.0 against a deployment of
    `authority`, with its failover row's `verdict` and `fields` replaced."""
    return {
        "class": "10m",
        "shape": dsc.REFERENCE_SHAPE,
        "admits": True,
        "server": {"build": "abc", "version": "1.4.0"},
        "legs": {"failover": _failover(authority, verdict)},
        "admission": OTHER_ADMISSION,
    } | fields


def test_a_class_is_admitted_only_once_a_failover_row_passed_on_each_authority() -> None:
    ours = {"failover": _failover("clickhouse")}
    other = _other_report("postgres")

    def proved(legs: Any, cls: str, report: Any, source: str) -> Any:
        return dsc.proved_authorities(legs, cls, report, source, "1.4.0")

    assert proved(ours, "10m", other, "pg.json") == dsc.Authorities(
        {"postgres": "pg.json", "clickhouse": "this run"}
    )
    assert proved(ours, "10m", other, "pg.json").needs == []
    # Another class's report or a failed row proves nothing, and says why once, after the
    # authority this run lacks.
    assert proved(ours, "100m", other, "pg.json").needs == [
        "postgres",
        "pg.json is a run of class 10m not 100m",
    ]
    failed = _other_report("postgres", "fail")
    assert proved(ours, "10m", failed, "pg.json") == dsc.Authorities(
        {"clickhouse": "this run"}, "pg.json is a run with no passing failover row"
    )
    # The same authority again proves nothing new, and says so.
    same = _other_report("clickhouse")
    assert proved(ours, "10m", same, "ch.json").needs == [
        "postgres",
        "ch.json proves clickhouse as this run does",
    ]
    # This run's own failover failed: its authority is not blamed on the other report.
    lost = {"failover": _failover("clickhouse", "fail")}
    run_failed = {**OTHER_ADMISSION, "run_verdict": "fail"}
    refused = proved(lost, "10m", _other_report("postgres", admission=run_failed), "pg.json")
    assert refused.needs == ["clickhouse", "postgres", "pg.json is a run with run verdict fail"]
    # A valid report proves its authority while this run's row proves none.
    assert proved(lost, "10m", other, "pg.json").needs == ["clickhouse"]
    unproved = proved(lost, "10m", {}, "")
    assert unproved == dsc.Authorities({}) and unproved.needs == list(dsc.AUTHORITIES)
    # This run's drill is not the other deployment's.
    drill = OTHER_ADMISSION["restore_drill"]
    assert dsc.proved_authorities(ours, "10m", other, "pg.json", "1.4.0", drill).needs == [
        "postgres",
        "pg.json is a run with the restore drill this run read",
    ]


def _class_args(tmp_path: Path, *extra: str) -> list[str]:
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps(dict.fromkeys(gov.dsl.TOKEN_KEYS, "tok")))
    return [
        "--capacity-class",
        "10m",
        "--corpus",
        "random",
        "--dim",
        "8",
        "--spend-cap-usd",
        "1",
        "--tokens",
        str(tokens),
        "--env",
        str(tmp_path / "absent.env"),
        "--dry-run",
        *extra,
    ]


def test_the_dry_run_prints_the_legs_and_their_preconditions_sending_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_request(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a dry run sends no request")

    monkeypatch.setattr(gov.httpx.Client, "send", no_request)
    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    shape = tmp_path / "shape.json"
    shape.write_text(json.dumps(_shape("three_zone")))
    ready = _class_args(
        tmp_path,
        "--base-url",
        "https://loom.example.com",
        "--leg",
        "failover",
        "--leg",
        "labelled",
        "--shape-file",
        str(shape),
    )
    assert dsc.main(ready) == 0
    out = capsys.readouterr().out
    assert "class 10m: failover, labelled" in out
    assert "failover: shape acme-three_zone" in out
    assert "dry run: no request sent" in out
    assert dsc.main(_class_args(tmp_path, "--leg", "failover")) == 3
    err = capsys.readouterr().err
    assert "not ready: no server" in err
    assert "not ready: failover: no shape file" in err
    unplanned = _class_args(
        tmp_path, "--base-url", "https://loom.example.com", "--leg", "governance"
    )
    assert dsc.main(unplanned) == 3
    assert "not ready: governance: no --plan-rates report" in capsys.readouterr().err
    other = tmp_path / "other.json"
    other.write_text(json.dumps(_other_report("postgres")))
    named = _class_args(
        tmp_path, "--base-url", "https://loom.example.com", "--other-authority-report", str(other)
    )
    assert dsc.main(named) == 0
    # With no drill read, the run compares the report's build with the server's.
    assert (
        f"other authority report: {other} is a run with a passing postgres failover row "
        "against build 1.4.0, which the server must serve"
    ) in capsys.readouterr().out
    no_drill = {**OTHER_ADMISSION, "restore_drill": None}
    other.write_text(json.dumps(_other_report("postgres", admission=no_drill)))
    assert dsc.main(named) == 0
    assert f"other authority report: {other} is a run with no passed restore drill" in (
        capsys.readouterr().out
    )
    other.write_text("[1]")
    assert dsc.main(named) == 3
    assert f"not ready: {other}: not a JSON object" in capsys.readouterr().err


def test_the_class_run_help_names_the_legs_and_their_flags() -> None:
    done = run_inner(
        [sys.executable, "bench/documents_scale_class.py", "--help"],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    for word in ("--shape-file", "--plan-rates", "--dry-run", "failover", "labelled", "governance"):
        assert word in done.stdout
    args = dsc.parser().parse_args(
        [
            "--capacity-class",
            "10m",
            "--corpus",
            "random",
            "--dim",
            "8",
            "--spend-cap-usd",
            "1",
            "--tokens",
            "t.json",
            "--leg",
            "failover",
            "--shape-file",
            "shape.json",
        ]
    )
    assert args.shape_file == Path("shape.json") and args.plan_rates is None
