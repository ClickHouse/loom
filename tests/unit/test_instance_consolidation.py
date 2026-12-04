"""`loom instance`: the bundle refuses what its export did not write, and the plan never
lands a source name or subject on someone else's."""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any

import pytest

from server.cli.instance_bundle import Bundle, BundleError, BundleWriter
from server.cli.instance_export import select_namespaces
from server.cli.instance_plan import MapError, TargetOrg, parse_map, plan

SOURCE = "dep-1"


def _account(org: str, name: str, email: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": name,
        "owner_email": name,
        "contact_email": email,
        "password_hash": "$argon2id$x",
    }


def _ns(org: str, name: str, owner: str) -> dict[str, Any]:
    return {"org": org, "namespace": name, "owner_email": owner}


def _plan(
    rows: list[dict[str, Any]],
    *,
    subjects: set[str] | None = None,
    target: TargetOrg | None = None,
    rules: Any = None,
    signs_in: dict[str, list[str]] | None = None,
) -> Any:
    return plan(
        source=SOURCE,
        rules=parse_map(rules),
        namespace_rows=rows,
        selected={"acme": sorted(r["namespace"] for r in rows)},
        grant_subjects={"acme": subjects or set()},
        revoked=set(),
        targets={"acme": target or TargetOrg({}, frozenset(), frozenset())},
        signs_in=signs_in or {},
    )


def test_bundle_round_trip_and_tamper(tmp_path: Path) -> None:
    out = tmp_path / "b"
    w = BundleWriter(out)
    with w.section("memories") as sink:
        sink.write({"memory_id": "m1", "value": "ü"})
    digest = w.original(b"bytes")
    w.finish({"source": {"deployment_id": SOURCE}})
    b = Bundle.open(out)
    assert list(b.records("memories")) == [{"memory_id": "m1", "value": "ü"}]
    assert list(b.records("absent")) == []
    assert b.rows("memories") == 1 and b.original(digest) == b"bytes"
    with pytest.raises(BundleError, match="not empty"):
        BundleWriter(out)

    (out / "originals" / digest).write_bytes(b"other")
    with pytest.raises(BundleError, match="differs from its name"):
        b.original(digest)
    with gzip.open(out / "memories.jsonl.gz", "wb") as fh:
        fh.write(b'{"memory_id":"m2"}\n')
    with pytest.raises(BundleError, match="differs from the manifest"):
        Bundle.open(out)
    (out / "manifest.json").unlink()
    with pytest.raises(BundleError, match="did not finish"):
        Bundle.open(out)


def test_same_handle_two_people_lands_under_the_map_handle_only() -> None:
    """The target's alice is someone else: the source's alice and her grants land on the
    handle the map names, never on the target's alice."""
    rows = [_account("acme", "alice", "alice@x"), _ns("acme", "team", "alice")]
    target = TargetOrg({"alice": {"kind": "memory"}}, frozenset({"alice"}), frozenset())
    refused = _plan(rows, subjects={"alice"}, target=target)
    assert any("already has namespace 'alice'" in p for p in refused.problems)
    assert refused.proposals == {"subjects": {"acme/alice": {"claim": "alice-legacy"}}}

    ok = _plan(rows, subjects={"alice"}, target=target, rules=refused.proposals)
    assert ok.problems == []
    assert ok.subject_map()[("acme", "alice")] == "alice-legacy"
    assert {(d.source, d.target, d.account) for d in ok.namespaces} == {
        ("alice", "alice-legacy", "claim"),
        ("team", "team", ""),
    }


def test_collisions_and_unknown_subjects_refuse_the_plan() -> None:
    rows = [_ns("acme", "team", "ci-bot"), _ns("acme", "u-ann-ab12cd34", "x")]
    target = TargetOrg({"team": {"kind": "memory"}}, frozenset(), frozenset({"eng"}))
    p = _plan(rows, subjects={"ci-bot", "group:eng", "group:ops", "sa:ci", "bob@x"}, target=target)
    assert p.proposals["namespaces"]["acme/team"] == {"rename": "team-legacy"}
    assert "acme/u-ann-ab12cd34" in p.proposals["namespaces"]  # the form JIT gives a person
    assert p.proposals["subjects"] == {"acme/ci-bot": "drop", "acme/group:eng": "drop"}
    decided = {s.subject: s.action for s in p.subjects}
    assert decided == {"group:ops": "keep", "sa:ci": "drop", "bob@x": "keep"}


def test_an_email_another_account_signs_in_with_refuses_the_claim() -> None:
    rows = [_account("acme", "bob", "Bob@X")]
    p = _plan(rows, signs_in={"bob@x": ["other/bob"]})
    assert p.proposals == {"subjects": {"acme/bob": "drop"}}  # another org: never mapped
    p = _plan(rows, signs_in={"bob@x": ["acme/robert"]})
    assert p.proposals == {"subjects": {"acme/bob": "robert"}}


def test_a_resumed_run_plans_the_same_digest() -> None:
    rows = [_account("acme", "alice", "alice@x"), _ns("acme", "team", "alice")]
    first = _plan(rows, subjects={"alice"})
    landed = TargetOrg(
        {"alice": {"kind": "memory"}, "team": {"kind": "memory"}},
        frozenset({"alice"}),
        frozenset(),
        landed=frozenset({("alice", f"{SOURCE}/acme/alice"), ("team", f"{SOURCE}/acme/team")}),
    )
    again = _plan(rows, subjects={"alice"}, target=landed, signs_in={"alice@x": ["acme/alice"]})
    assert again.problems == [] and again.digest == first.digest
    other = _plan(
        rows,
        subjects={"alice"},
        target=TargetOrg(landed.namespaces, landed.subjects, frozenset()),
    )
    assert other.problems  # the same names, not landed by this source


def test_merge_needs_a_target_namespace_and_map_errors_name_the_entry() -> None:
    p = _plan(
        [_ns("acme", "team", "x")],
        subjects={"x"},
        rules={"namespaces": {"acme/team": {"merge": "t"}}},
    )
    assert any("no memory namespace 't'" in s for s in p.problems)
    with pytest.raises(MapError, match="namespaces.acme/team"):
        parse_map({"namespaces": {"acme/team": {"rename": "a", "merge": "b"}}})
    with pytest.raises(MapError, match="unknown map keys"):
        parse_map({"namespace": {}})


def test_one_namespace_brings_the_accounts_its_grants_name() -> None:
    rows = [
        _account("acme", "alice", "a@x"),
        _account("acme", "bob", "b@x"),
        _account("acme", "carol", "c@x"),
        _ns("acme", "team", "alice"),
        _ns("acme", "acl-mirror", "alice"),
    ]
    grants = [{"org": "acme", "namespace": "team", "subject": "bob"}]
    assert select_namespaces(rows, grants, ["team"]) == {"acme": ["alice", "bob", "team"]}
    assert select_namespaces(rows, grants, None) == {"acme": ["alice", "bob", "carol", "team"]}
