"""bench/documents_scale_governance.py: the shape file and its actions, the failover leg's
outcome rules, the labelled leg's shares and statement checks, and the governance leg's
preview, receipt, export, residue, pack and verifier checks. No server, no store, no
spend: every check is a pure function over recorded answers, and the parts that call out
run against fakes."""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bench import documents_scale_class as dsc
from bench import documents_scale_governance as gov
from server.core.label_scope import AdmitContext, entry_parts, set_admitted
from server.core.set_ids import set_id
from server.erasure.app.speaker_preview import MAX_DECISIONS_LISTED
from server.erasure.domain.speaker_match import QUOTE_RUN
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.clock_fake import ManualClock

ROOT = Path(__file__).resolve().parents[2]


def _served(op: str, body: dict[str, Any]) -> dict[str, Any]:
    """`body`, checked against the op's input model as the server reads it: every required
    field present and no field it does not take, but the grant preview fields the legs
    check the server for before sending them (`PUBLIC_GRANT`)."""
    model = OPERATIONS_BY_NAME[op].input_model
    later = set(gov.PUBLIC_GRANT.get(op, ()))
    assert not set(body) - set(model.model_fields) - later, f"{op} takes no {set(body)}"
    required = {n for n, f in model.model_fields.items() if f.is_required()}
    assert required <= set(body), f"{op} needs {required - set(body)}"
    return body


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


def test_sync_must_resume_from_its_watermark() -> None:
    before = {"last_synced_at": "t1", "last_full_at": "f1"}
    assert gov.sync_miss(before, {"last_synced_at": "t2", "last_full_at": "f1"}) == ""
    assert "full pass" in gov.sync_miss(before, {"last_synced_at": "t2", "last_full_at": "f2"})
    assert "did not resume" in gov.sync_miss(before, before)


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
    g = gov.Gov(leg, None, {}, Path("."))  # type: ignore[arg-type]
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
