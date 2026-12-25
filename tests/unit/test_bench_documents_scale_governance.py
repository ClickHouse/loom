"""bench/documents_scale_governance.py: the shape file and its actions, the failover leg's
outcome rules, the labelled leg's shares and statement checks, and the governance leg's
preview, receipt, export, residue, pack and verifier checks. No server, no store, no
spend: every check is a pure function over recorded answers, and the parts that call out
run against fakes."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import itertools
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import documents_scale_class as dsc
from bench import documents_scale_governance as gov
from server.core import replicas, set_ids
from server.core.label_scope import AdmitContext, entry_parts, set_admitted
from server.core.set_ids import set_id
from server.erasure.app.speaker_preview import MAX_DECISIONS_LISTED
from server.erasure.domain.speaker_match import QUOTE_RUN, quote_runs, quoted_runs
from server.knowledge.api.models_vector_search import (
    ClassStatus,
    ScopeStatus,
    VectorSearchStatusOutput,
)
from server.memory.app import decision_cascade
from server.memory.app.decisions import decision_key
from server.memory.domain import lineage, run_reads
from server.memory.store import label_sets_pg
from server.observability import otel_probes
from server.operations.arguments import CARRIED_KEYS
from server.operations.registry import OPERATIONS_BY_NAME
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
        _served(op, gov.search_body("acme-notes", "status", audience="public"))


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
        leg.miss("a write was lost")
        raise KeyError("rows")
    assert leg.misses == ["a write was lost", "KeyError: 'rows'"]
    assert leg.row()["verdict"] == "fail"
    with pytest.raises(dsc.SpendCapReached), gov.recorded(_leg()):
        raise dsc.SpendCapReached()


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


def test_the_confirm_carries_the_dry_runs_hash_as_preview_sha256() -> None:
    dry = {"org": "acme", "namespace": "c", "subject": "public", "role": "viewer", "dry_run": True}
    body = gov.confirm_body(dry, {"granted": False, "preview": {"preview_sha256": "ab12"}})
    assert body["preview_sha256"] == "ab12"
    assert "dry_run" not in body
    assert gov.grant_miss({"granted": True}) == ""
    assert gov.grant_miss({"granted": False}) == "public grant not applied"
    assert gov.grant_miss({}) == "public grant not applied"


class _FakeApi:
    """An `Api` answering grants.create with a dry run's answer every time, each body
    checked against its op's input model."""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def ok(self, op: str, body: dict[str, Any], rid: str = "") -> dict[str, Any]:
        self.sent.append((op, _served(op, body)))
        if op == "grants.create":
            return {"granted": False, "preview": {"preview_sha256": "ab12"}}
        return {}

    def post(self, op: str, body: dict[str, Any], rid: str = "") -> Any:
        self.sent.append((op, _served(op, body)))
        return type("R", (), {"status_code": 200})()

    def close(self) -> None:
        pass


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
    trial = gov.zone_trial(leg, shape, 0)
    assert trial["miss"] == "public grant not applied"
    assert acted == []
    confirm = [b for op, b in api.sent if op == "grants.create"][-1]
    assert confirm["preview_sha256"] == "ab12" and "dry_run" not in confirm
    created = [b for op, b in api.sent if op == "collection.create"]
    assert created and created[0]["namespace"].startswith("col-")


def test_a_server_without_grant_previews_withholds_the_zone_loss_trials_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def lacking(_api: Any, wants: Any) -> None:
        raise dsc.NotBuilt(f"the server lacks {', '.join(wants)}")

    monkeypatch.setattr(gov, "admin_api", lambda run, url="": _FakeApi())
    monkeypatch.setattr(gov, "need_ops", lacking)
    monkeypatch.setattr(gov, "zone_trial", lambda *a: pytest.fail("no trial runs"))
    leg = _leg()
    gov.zone_loss(leg, gov.parse_shape(_shape("two_replica")))
    assert leg.parts_withheld == ["zone-loss trials: the server lacks grants.create"]
    assert leg.measured["zone_loss"] == {"withheld": "the server lacks grants.create"}
    assert leg.misses == [] and leg.row()["verdict"] == "withheld"
    shared = _leg()
    gov.zone_loss(shared, gov.parse_shape(_shape("shared")))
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
    ran: list[str] = []
    monkeypatch.setattr(gov, "wait_caught_up", lambda _shape: 0.0)
    for name in parts:
        monkeypatch.setattr(gov, name, lambda _leg, _shape, n=name: ran.append(n))
    same = _leg()
    gov.failover_parts(same, gov.parse_shape(_shape("shared", authority="postgres")))
    assert same.withheld == "" and ran == parts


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
    hit = {"results": [{"source_uri": "a"}]}
    refused = {"error": {"code": "read_receipts_unavailable"}}
    assert gov.receipts_miss("three_zone", 200, hit) == ""
    assert gov.receipts_miss("shared", 200, {"citations": [1]}) == ""
    assert gov.receipts_miss("three_zone", 503, refused) != ""
    assert gov.receipts_miss("shared", 200, {}) != ""
    assert gov.receipts_miss("two_replica", 503, refused) == ""
    assert gov.receipts_miss("two_replica", 200, hit) != ""
    leaked = {**refused, "results": [{"source_uri": "a"}]}
    assert gov.receipts_miss("two_replica", 503, leaked) != ""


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
    assert rows[0] == (gov.ds.ORG, "a~derived", -(2**63) + 5, ["lab-in-0#0", "lab-in-1#0"], "bench")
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
    assert gov.shadow_memories(gov.Gov(leg, None, {}, Path("."), "postgres")) == 12  # type: ignore[arg-type]
    assert "FROM loom.memory_current" in pg.sent[0][0]
    assert pg.sent[0][1] == (gov.ds.ORG, gov.SHADOW_RE)
    assert gov.shadow_memories(gov.Gov(leg, None, {}, Path("."), "clickhouse")) == 34  # type: ignore[arg-type]
    assert "FROM loom.memory FINAL" in ch.queried[0][0]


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
    assert gov.method_to_restore(dsc.whole_scope(_status())) == "hnsw"
    followed = _status(source="default", configured="codes_first")
    assert gov.method_to_restore(dsc.whole_scope(followed)) == "default"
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


def test_the_shadow_copy_changes_no_existing_row_and_cycles_the_label_sets() -> None:
    sql = gov.shadow_copy_sql()
    assert sql.startswith("INSERT INTO loom.chunks SELECT * REPLACE (")
    assert "{shadow:String} AS namespace" in sql
    assert "% length({sets:Array(UInt64)})] AS label_set_id" in sql
    assert "{removed:Array(String)} AS reach_removed" in sql
    assert "ALTER" not in sql and "DELETE" not in sql


def test_the_run_read_cost_misses_past_its_added_p95() -> None:
    cheap = gov.Paired(inside=[100.0 + i % 10 for i in range(500)], outside=[95.0] * 500)
    assert gov.paired_miss(cheap) == ""
    dear = gov.Paired(inside=[150.0] * 500, outside=[100.0] * 500)
    assert "adds 50.0 ms" in gov.paired_miss(dear)
    assert gov.paired_miss(gov.Paired()) != ""


def test_the_status_and_the_report_must_list_the_derived_scope() -> None:
    listed = {"classes": [{"scopes": [{"scope": "derived", "parts": 3, "memory_bytes": 10}]}]}
    assert gov.derived_scope_listed(listed)
    assert not gov.derived_scope_listed({"classes": [{"scopes": [{"scope": "", "parts": 3}]}]})
    entries = [{"namespace": "a", "scope": "derived"}, {"namespace": "b", "scope": ""}]
    assert gov.report_lists(entries, ["a", "b"]) == ["b"]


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


# --- the governance leg -------------------------------------------------------------------


def test_the_receipts_clone_gives_each_row_its_own_request_and_receipt_id() -> None:
    sql = gov.receipts_clone_sql("read_receipts")
    assert sql.startswith("INSERT INTO loom.read_receipts SELECT t.* REPLACE (")
    assert (
        "concat('class-seed-', {seed:String}, '-', toString(rowNumberInAllBlocks())) "
        "AS request_id" in sql
    )
    assert "generateUUIDv4() AS receipt_id" in sql
    assert "user_id" not in sql
    assert "{user:String} AS user_id" in gov.receipts_clone_sql("read_receipts", user=True)
    private = gov.receipts_clone_sql("read_receipts_private", namespace=True)
    assert "FROM loom.read_receipts_private WHERE" in private
    assert "{ns:String} AS namespace" in private


@pytest.mark.parametrize("section", ["items", "derived_rows", "knowledge"])
def test_an_export_returning_a_row_twice_or_short_misses(section: str) -> None:
    rows = [{"receipt_id": "r1"}, {"receipt_id": "r2"}]
    assert gov.export_misses({"read_receipts": rows}, {"read_receipts": 2}) == []
    twice = gov.export_misses({"read_receipts": [*rows, {"receipt_id": "r1"}]}, {})
    assert twice == ["read_receipts: 1 rows returned twice"]
    events = [{"request_id": "q1", "ts": 1}, {"request_id": "q1", "ts": 2}]
    assert gov.export_misses({"agent_events": events}, {}) == [
        "agent_events: 1 rows returned twice"
    ]
    same = [{"key": "a"}, {"key": "a"}]
    assert gov.export_misses({section: same}, {}) == [f"{section}: 1 rows returned twice"]
    assert gov.export_misses({section: [{"key": "a"}]}, {section: 2}) == [f"{section}: 1 rows of 2"]


def test_the_namespace_export_file_is_read_with_its_counts(tmp_path: Path) -> None:
    path = tmp_path / "export.json"
    path.write_text(
        json.dumps(
            {
                "org": "acme",
                "counts": {"memory": 2, "read_receipts": 1},
                "memory": [{"memory_id": "m1"}, {"memory_id": "m2"}],
                "read_receipts": [{"receipt_id": "r1"}],
            }
        )
    )
    sections, counts = gov.read_export_file(path)
    assert counts == {"memory": 2, "read_receipts": 1}
    assert gov.export_misses(sections, {**counts, "read_receipts": 2}) == [
        "read_receipts: 1 rows of 2"
    ]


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
    assert len(gov.words_of(retained)) > QUOTE_RUN
    assert gov.removed_status(message, [retained]) == "erased"
    short = "i will send the revised figures"  # fewer words than QUOTE_RUN in a row
    assert gov.removed_status(message, [short, "nothing of it"]) == "already_removed"
    assert gov.removed_status(message, []) == "already_removed"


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
        "documents_rewritten": 60,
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
    assert minted == [(gov.RESTRICTOR, g.restricted, "admin", {"person": True})]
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


def test_the_identifier_search_file_is_read_as_loom_call_prints_it() -> None:
    grep = {"lines": [{"namespace": "a", "source_uri": "d1", "line": "robin.vale@example.com"}]}
    listed = {"entries": [{"memory_id": "m1"}, {"memory_id": "m2"}], "truncated": False}
    again = {"entries": [{"memory_id": "m2"}], "truncated": False}
    text = "".join(json.dumps(a, indent=2) + "\n" for a in (grep, listed, again))
    assert gov.identifier_hits(text) == (3, {"m1", "m2"})
    assert gov.identifier_hits("") == (0, set())
    assert gov.identifier_hits("not json") == (0, set())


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
    assert gov.pack_misses(files, files, 100) == []
    assert gov.pack_misses(files, files, 5) == ["the pack is 10 bytes, over the 5 cap"]
    changed = [{"name": "audit.jsonl", "bytes": 10, "sha256": "b"}]
    assert gov.pack_misses(files, changed, 100) == ["idle namespaces changed audit.jsonl"]


def test_the_person_items_carry_the_canary_and_shared_ones_another_author() -> None:
    doc = gov.transcript(3, "Item 3", (gov.PERSON_NAME, gov.PERSON_EMAIL), "cyX", shared=True)
    speakers = [t["speaker_email"] for t in doc["turns"]]
    assert speakers == [gov.PERSON_EMAIL, gov.OTHER_EMAIL, gov.PERSON_EMAIL]
    assert all("cyX" in t["text"] for t in doc["turns"] if t["speaker_email"] == gov.PERSON_EMAIL)
    dropped = gov.transcript(
        3, "Item 3", (gov.PERSON_NAME, gov.PERSON_EMAIL), "cyX", shared=True, drop_b=True
    )
    assert len(dropped["turns"]) == 2
    quote = gov.derived_text(1, 3, "cyX", "quotes")
    assert gov.holds_run(gov.person_turn(3, "cyX", "a"), quote)
    assert not gov.holds_run(gov.person_turn(3, "cyX", "a"), gov.derived_text(1, 3, "cyX", "names"))


def test_the_constants_follow_the_server() -> None:
    assert gov.QUOTE_RUN == QUOTE_RUN
    assert gov.VERIFIER_SQL == (
        f"SELECT {otel_probes.AUDIT_CHECKPOINT_LAG_SQL}, {otel_probes.AUDIT_VERIFY_OPEN_SINCE_SQL}"
    )
    assert gov.RECOVERY_S == 300 and gov.JOURNAL_LAND_S == 60 and gov.TRIALS == 3
    assert gov.SECTION_LIMIT == 10_000


# --- the class run ------------------------------------------------------------------------


def test_the_three_legs_run_only_when_named_and_the_governance_leg_last() -> None:
    assert dsc.ordered_legs(None) == list(dsc.LEGS)
    assert dsc.ordered_legs(["governance", "codes-grid", "failover"]) == [
        "codes-grid",
        "failover",
        "governance",
    ]
    assert set(dsc.EXTRA_LEGS) <= dsc.MIXED
    assert set(dsc.EXTRA_LEGS) <= set(dsc.RUNNERS)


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


def test_the_class_run_help_names_the_legs_and_their_flags() -> None:
    done = subprocess.run(
        [sys.executable, "bench/documents_scale_class.py", "--help"],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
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
